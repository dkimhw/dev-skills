---
name: worktree
description: Create, reuse, list or clean git worktrees in one standard place. Use before building a ticket in isolation, when the user mentions worktrees, or when another skill needs a workspace for an issue.
---

# Worktree

Use Medium by default under the [reasoning effort policy](../reasoning.md).

Every worktree lives at `../<repo>-worktrees/<issue>-<slug>`, on a branch of the same name. Always go through the script, `scripts/worktree.py` in this skill's folder, so that nothing ends up elsewhere.

## Create or reuse

```sh
python3 <this skill's folder>/scripts/worktree.py create <issue> <slug>
```

It prints the path. Work there from then on: use that path as the working directory for every command and file edit.

- `<issue>` is the issue number, or the ticket's id for local trackers. An existing worktree for that issue is reused, whatever its slug.
- After a new interactive issue claim, pass `--fresh` to refuse reuse if another worktree appeared. Stop on a conflict.
- `<slug>` is two to four words from the title, such as `login-timeout`.
- It starts from the remote's default branch. Pass `--base <ref>` to build on something else, such as a spec's branch.
- If setup fails, the worktree is kept and the command exits with an error. Show the error, fix the cause, and run `create` again. Do not start building in a worktree whose setup failed.

### If you cannot work there

The worktree is outside the folder this session started in, so the CLI may refuse to read or edit it. Stop and tell the user; do not build in the main checkout instead, because that switches the branch under whatever they have open. Offer these:

- **Claude Code**: `/add-dir <path>` for this session, or start with `claude --add-dir ../<repo>-worktrees`. To allow it every time, add `../<repo>-worktrees` to `permissions.additionalDirectories` in the settings.
- **Codex**: start with `codex -C <path>`, or `--add-dir <path>`.
- **Antigravity CLI**: start with `agy --add-dir <path>` or run `agy` inside the worktree.

## List

`list` shows every worktree of the repo, including ones made by other tools. `merged` is one of:

| Value | Meaning |
|---|---|
| `yes` | The work is in the default branch, by a normal merge or by a squash-merged PR of this exact commit |
| `no` | It is not |
| `unstarted` | The branch has no commits yet; someone may be about to use it |
| `unknown` | It cannot be told, for example because GitHub was unreachable. Treat as not merged |

## Clean

1. Run `clean`. It only lists worktrees that are clean and merged; it removes nothing.
2. Show the user that list, including any ignored files it names, such as `.env`, because those are deleted too. Ask which to remove.
3. Run `clean --remove <path>...` with only the paths they chose. Branches are kept.

Leave every other worktree alone. If the user wants one removed that the script refuses, tell them what is in it and let them decide.

## Setup command

To install dependencies or copy env files into new worktrees, set `worktree.setup` in `docs/agents/factory.json`. See [SETUP-COMMAND.md](SETUP-COMMAND.md).

## Worktrees made by the CLIs themselves

- **Claude Code**: `claude --worktree <name>` and subagents that ask for an isolated worktree use the standard location, because this plugin ships a hook for it. Name it `<issue>-<slug>` so it can be found again.
- **Codex**: worktrees made by Codex go in `$CODEX_HOME/worktrees`. The CLI has no documented setting to change that. Create the worktree with this script and start Codex inside it instead: `codex -C <path>`.
