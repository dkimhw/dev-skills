#!/usr/bin/env bash
# Let the Codex sandbox work on Ubuntu 24.04 and later.
#
#   sudo bash ubuntu_sandbox.sh          install
#   sudo bash ubuntu_sandbox.sh undo     remove the profile again
#
# Why it is needed: Ubuntu puts every program that creates an unprivileged user
# namespace into an AppArmor profile that denies all capabilities. bwrap, which the
# sandbox uses, then fails with "loopback: Failed RTM_NEWADDR".
#
# What it changes: installs bubblewrap and socat, and turns on the profile Ubuntu
# ships for /usr/bin/bwrap. That lets bwrap set a sandbox up, while programs started
# inside still get no capabilities. The restriction stays on for everything else.
#
# This is not enough for Claude Code. Its sandbox creates a second namespace inside the
# first, which this profile blocks ("apply-seccomp: ... nested userns is
# capability-restricted"). Claude Code's docs give a looser profile that allows it:
# https://code.claude.com/docs/en/sandbox-troubleshooting
set -euo pipefail

profile=/etc/apparmor.d/bwrap-userns-restrict
mark="# Installed by dev-skills ubuntu_sandbox.sh"

[ "$(id -u)" = 0 ] || { echo "Run this with sudo." >&2; exit 1; }

case "${1:-install}" in
install)
  if [ "$(sysctl -n kernel.apparmor_restrict_unprivileged_userns 2>/dev/null)" != 1 ]; then
    echo "This machine does not have the restriction this script works around. Nothing changed." >&2
    exit 1
  fi
  # Confirm that this is the cause, as the user whose sandbox fails.
  confined=$(runuser -u "${SUDO_USER:-nobody}" -- unshare --user cat /proc/self/attr/current || true)
  if [[ "$confined" != unprivileged_userns* ]]; then
    echo "Could not confirm that Ubuntu's restriction is the cause: a new namespace runs as '$confined'," >&2
    echo "not 'unprivileged_userns'. Nothing changed." >&2
    exit 1
  fi
  # Folders make grep return an error even when it finds something, hence "|| true".
  other=$(grep -lsE -d skip '^[[:space:]]*(profile .*)?/usr/bin/bwrap' /etc/apparmor.d/* || true)
  if [ -e "$profile" ] && ! grep -qxF "$mark" "$profile"; then
    echo "$profile already exists and is not from this script. Load it yourself if you trust it:" >&2
    echo "  sudo apparmor_parser -r $profile" >&2
    exit 1
  elif [ -e "$profile" ]; then
    echo "$profile is already installed; loading it again."
  elif [ -n "$other" ]; then
    echo "Another profile already covers bwrap: $other. Nothing changed." >&2
    exit 1
  fi
  # Without these, apt may open a dialog or restart unrelated services.
  DEBIAN_FRONTEND=noninteractive NEEDRESTART_SUSPEND=1 apt-get install -y bubblewrap socat
  if [ ! -e "$profile" ]; then
    # Take the one file from the package. Installing the package would add profiles for other programs.
    work=$(mktemp -d)
    trap 'rm -rf "$work"' EXIT
    chmod 755 "$work"
    (cd "$work" && apt-get download apparmor-profiles && dpkg-deb -x apparmor-profiles_*.deb files)
    install -m 0644 "$work/files/usr/share/apparmor/extra-profiles/bwrap-userns-restrict" "$profile"
    echo "$mark" >> "$profile"
  fi
  apparmor_parser -r "$profile"
  echo "Done. To undo: sudo bash $0 undo"
  ;;
undo)
  if [ -e "$profile" ] && ! grep -qxF "$mark" "$profile"; then
    echo "$profile was not installed by this script, so it is left alone." >&2
    exit 1
  fi
  if [ -e "$profile" ]; then
    loaded=$(cat /sys/kernel/security/apparmor/profiles)  # stops here if it cannot be read
    if grep -q '^bwrap ' <<< "$loaded"; then
      apparmor_parser -R "$profile"  # stops here if it fails, with the file still in place
    fi
    rm "$profile"
  fi
  echo "Profile removed. The bubblewrap and socat packages are still installed;"
  echo "to remove them too: sudo apt-get remove bubblewrap socat"
  ;;
*)
  sed -n '2,6p' "$0" >&2
  exit 2
  ;;
esac
