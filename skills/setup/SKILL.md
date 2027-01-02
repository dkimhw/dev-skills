---
name: setup
description: Configure this repo for the dev skills and report which tools work. Run once per repo.
disable-model-invocation: true
---

# Setup

Use Medium by default under the [reasoning effort policy](../reasoning.md).

Write the per-repo config that the other skills read. The script is `scripts/setup_repo.py` in this skill's folder.

## 1. Look

- Run `setup_repo.py check` for the state of `gh`, `claude`, `codex` and their sandboxes.
- Read `docs/agents/` if it exists. Those files are kept as they are, including ones written by mattpocock-skills.
- Find the tracker: a GitHub remote suggests `github`; a `.scratch/` folder or no remote suggests `local`.
- Find the check commands: CI workflows first, because they show what must pass, then `package.json` scripts, `Makefile`, `pyproject.toml` or similar.
- Find what a fresh checkout needs before the checks can run: the install command, and which ignored env files the main folder has. List their names only; leave their contents unread.

## 2. Confirm

Show the user, in one message, the tool report and your proposed answers. Ask only about what is not already configured:

1. **Tracker**: GitHub Issues or local files.
2. **Checks**: the exact commands, in order.
3. **Worktree setup**: the command that prepares a new worktree.
4. **Unattended building**, for `ralph` and `factory`: the command that adds a package, such as `npm install --ignore-scripts {packages}`, and which folders inside the home folder the checks need to read, such as `~/.nvm`. Agents and checks cannot see the rest of the home folder. Either may be left out.
5. **Second provider**: only if both `claude` and `codex` are logged in. Ask whether this repo's code and specs may be sent to the other provider for review. Without a clear yes, the answer is no.
6. **Which file to create**, `AGENTS.md` or `CLAUDE.md`, only if neither exists.

7. **Worktree access**: in Claude Code, offer to add `../<repo>-worktrees` to `permissions.additionalDirectories` in `.claude/settings.local.json`, so that sessions can work there without asking each time. This widens what sessions may edit, so do it only on a clear yes.

Wait for the answers.

## 3. Write

```sh
python3 <this skill's folder>/scripts/setup_repo.py write --tracker github --second-provider no \
  --check "pnpm lint" --check "pnpm test" --worktree-setup "pnpm install --frozen-lockfile" \
  --install "pnpm add --ignore-scripts {packages}"
```

It creates what is missing and keeps everything else, so running it again changes nothing. To change an existing setting, edit the file in `docs/agents/`.

If a kept `triage-labels.md` lacks some labels, offer to add those rows. If the tracker is GitHub and labels are missing there, offer to create them.

## 4. Report

Say what was created and what was kept. For each tool that does not work, say which skills it affects:

| Not working | Effect |
|---|---|
| `gh` | GitHub Issues cannot be read or written |
| The other provider's CLI | Reviews use another model from the same provider |
| The checks sandbox | `ralph` and `factory` cannot run. They need Linux and `bwrap` |
| A CLI's sandbox | That CLI cannot run unattended. In Codex, non-interactive runs cannot run any command, so a Codex reviewer sees only the diff |

If a sandbox fails with `RTM_NEWADDR` or needs `bwrap`, and `sysctl -n kernel.apparmor_restrict_unprivileged_userns` prints `1`, the cause is Ubuntu's limit on user namespaces. `scripts/ubuntu_sandbox.sh` in this skill's folder fixes it for Codex, and `ubuntu_sandbox.sh claude` for both CLIs with a looser profile. The script's header says what the looser one gives up; which to use is the user's decision. It needs `sudo` and changes the system, so give the user the full command to run themselves, and tell them it can be undone with `undo`. Afterwards, run `sandbox_check.py` to confirm.

If the user wants to build with Gemini Neon (`--builder agy`), also run `sandbox_check.py agy`. It makes one short model call, so it is not part of the other checks.

Leave the new files uncommitted for the user to read.
