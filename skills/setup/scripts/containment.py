"""How every unattended agent and command is contained. Shared by ralph, cross-review and the sandbox check.

Inside: the work folder is writable (unless read-only is asked for), and the system and the repo's git
data are readable. The home folder and /run, where credentials and their sockets live, are hidden, and
there is no network.
"""
import json
import os
import shlex
import shutil
import subprocess
from pathlib import Path

HIDDEN = ["/run"]
KEEP = {"PATH", "HOME", "USER", "LOGNAME", "SHELL", "LANG", "LANGUAGE", "TERM", "TZ", "TMPDIR"}
NETWORK = {"HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "ALL_PROXY", "SSL_CERT_FILE", "SSL_CERT_DIR", "NODE_EXTRA_CA_CERTS"}
LOGIN = {"claude": {"ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL", "CLAUDE_CODE_OAUTH_TOKEN",
                    "CLAUDE_CONFIG_DIR"},
         "codex": {"OPENAI_API_KEY", "CODEX_API_KEY", "CODEX_HOME"}}


def clean_env(cli=None):
    """Only what programs need to run, plus the CLI's own login: no GitHub, cloud or registry tokens."""
    wanted = KEEP | (NETWORK | LOGIN[cli] if cli else set())
    return {k: v for k, v in os.environ.items() if k in wanted or k.upper() in wanted & NETWORK or k.startswith("LC_")}


def git_folder(root):
    """The repo's shared git data, which a worktree needs to read, or None outside git."""
    if not shutil.which("git"):
        return None
    result = subprocess.run(["git", "rev-parse", "--path-format=absolute", "--git-common-dir"], cwd=root,
                            capture_output=True, text=True)
    return Path(result.stdout.strip()).resolve() if result.returncode == 0 else None


def others(keep, home):
    """Everything in the home folder except `keep` and the folders leading to it."""
    found = []

    def walk(folder):
        for entry in folder.iterdir():
            if entry in keep or (entry.is_symlink() and home in entry.resolve().parents):
                continue  # what such a link points to is hidden itself
            walk(entry) if any(entry in k.parents for k in keep) else found.append(str(entry))
    walk(home)
    return sorted(found)


def codex_config(root, write=True, readable=()):
    """Options for `codex exec` and `codex sandbox`.

    Codex cannot reopen a folder read-only inside a hidden one, so each neighbour is hidden instead.
    Something created in the home folder while a command runs is therefore visible to that command.
    """
    root, home = Path(root).resolve(), Path.home().resolve()
    keep = {root, *(Path(p).expanduser().resolve() for p in readable)} | ({git_folder(root)} - {None})
    hidden = {path: "deny" for path in HIDDEN + others(keep, home) if os.path.exists(path)}
    table = ",".join(f"{json.dumps(path)}={json.dumps(rule)}" for path, rule in hidden.items())
    options = ['default_permissions="dev"', f'permissions.dev.extends="{":workspace" if write else ":read-only"}"',
               "permissions.dev.network.enabled=false", f"permissions.dev.filesystem={{{table}}}"]
    return [part for option in options for part in ("-c", option)]


def codex_exec(root, write=True, readable=()):
    """A `codex exec` command without the user's own config, whose MCP servers and hooks run outside the sandbox."""
    command = ["codex", "exec", *codex_config(root, write, readable), "-c", 'approval_policy="never"',
               "-c", 'web_search="disabled"', "-c", "shell_environment_policy.ignore_default_excludes=false",
               "--ignore-user-config", "--ephemeral", "--skip-git-repo-check", "--color", "never"]
    for feature in ("apps", "plugins", "hooks", "browser_use", "computer_use"):
        command += ["--disable", feature]
    return command


def claude_settings(root, readable=()):
    allowed = [str(Path(root).resolve()), *(str(Path(p).expanduser()) for p in readable)]
    git = git_folder(root)
    return {
        "permissions": {"blockReadsOutsideWorkingDirectories": True, "blockWritesOutsideWorkingDirectories": True},
        "sandbox": {
            "enabled": True, "failIfUnavailable": True, "allowUnsandboxedCommands": False,
            "autoAllowBashIfSandboxed": True,
            "filesystem": {"denyRead": ["~/", *HIDDEN], "allowRead": allowed + ([str(git)] if git else []),
                           "denyWrite": [str(git)] if git else []},
            "network": {"allowedDomains": [], "strictAllowlist": True},
            "credentials": {"envVars": [{"name": name, "mode": "deny"} for name in sorted(LOGIN["claude"])]},
        },
    }


def claude_run(root, readable=()):
    return ["claude", "-p", "--safe-mode", "--strict-mcp-config", "--permission-mode", "acceptEdits",
            "--permission-prompts", "none", "--no-session-persistence",
            "--settings", json.dumps(claude_settings(root, readable))]


def bwrap(command, root, readable=(), network=False, masked=()):
    """Contain a shell command that an agent may have had a hand in, such as the repo's own tests. Linux only."""
    root, home, git = Path(root).resolve(), Path.home().resolve(), git_folder(root)
    args = ["bwrap", "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc"]
    for folder in ["/tmp", *HIDDEN, str(home)]:
        args += ["--tmpfs", folder]
    if network:  # name lookup goes through here on systemd machines
        args += ["--ro-bind-try", "/run/systemd/resolve", "/run/systemd/resolve"]
    for path in [*(Path(p).expanduser() for p in readable), *([git] if git else [])]:
        args += ["--ro-bind", str(path), str(path)]
    args += ["--bind", str(root), str(root)]
    if (root / ".git").exists():
        args += ["--ro-bind", str(root / ".git"), str(root / ".git")]
    for path in masked:
        args += ["--ro-bind", "/dev/null", str(path)]
    args += ["--unshare-all", *(["--share-net"] if network else []), "--die-with-parent", "--new-session",
             "--setenv", "TMPDIR", "/tmp", "--chdir", str(root), "--", "bash", "-c", command]
    return args


def missing_for_bwrap():
    return None if shutil.which("bwrap") else "needs bwrap (Linux only)"


def quoted(words):
    return " ".join(shlex.quote(word) for word in words)
