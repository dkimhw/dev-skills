# Dev skills

Software engineering skills that take work from idea to reviewed code. One plugin, `dev`, works in both Claude Code and Codex.

## Skills

Start with `setup` once per repo. After that, `start` suggests what to use.

| Skill | Use it to | Started by |
|---|---|---|
| `start` | Find out what to do next | You |
| `setup` | Configure a repo and check your tools | You |
| `ideate` | Settle an idea by interview | You |
| `research` | Answer a question from primary sources | You or the agent |
| `prototype` | Settle a design question with throwaway code | You or the agent |
| `code-design` | Design a module, or compare several designs | You or the agent |
| `spec` | Write up a settled idea | You or the agent |
| `tickets` | Cut a spec into tickets | You or the agent |
| `implement` | Check a ticket, then build, review and commit it | You or the agent |
| `tdd` | Build test-first | You or the agent |
| `code-review` | Review a diff against standards and spec | You or the agent |
| `cross-review` | Have a different model review a spec or a branch | You or the agent |
| `ralph` | Build all of a spec's tickets unattended, up to a draft pull request | You |
| `factory` | Take labelled GitHub issues to draft pull requests, stopping for your approval | You |
| `diagnose` | Find the cause of a bug | You or the agent |
| `worktree` | Create, list and clean worktrees | You or the agent |

How it fits together is in the [design](docs/design.md).

## Install

The repo is private, so `git` needs access to it on your machine.

**Claude Code**

```sh
claude plugin marketplace add dkimhw/dev-skills
claude plugin install dev@dev-skills
```

Run a skill with `/dev:tdd`.

While the plugin is enabled, `claude --worktree` and isolated subagents create worktrees in `../<repo>-worktrees/` instead of `.claude/worktrees/`, in every repo.

**Codex**

```sh
codex plugin marketplace add dkimhw/dev-skills
codex plugin add dev@dev-skills
```

Run a skill with `$dev:tdd`.

If you also have mattpocock-skills installed, the two overlap: both offer `tdd`, `code-review`, `implement` and others. Use the `dev:` names, or remove the older set.

**Antigravity CLI**

`ralph` and `factory` can build with Gemini Neon High through `agy` if you pass `--builder agy`. That needs no installation in Antigravity. See [what it needs](skills/ralph/SKILL.md#building-with-gemini-neon-high).

To run cross-review from Antigravity, copy `skills/cross-review/` into `~/.gemini/antigravity-cli/skills/cross-review/`. Copy both `containment.py` and `guard.py` from `skills/setup/scripts/` into `~/.gemini/antigravity-cli/skills/setup/scripts/`. Copy all of them again when you update, because they depend on each other. Follow the [pairing instructions](skills/cross-review/SKILL.md#pairing-antigravity-and-codex) in each clone where you want Neon and Codex to review each other's work.

## Update

| | Command |
|---|---|
| Claude Code | `claude plugin marketplace update dev-skills && claude plugin update dev@dev-skills` |
| Codex | `codex plugin marketplace upgrade dev-skills && codex plugin add dev@dev-skills` |

Restart the CLI afterwards.

## Remove

| | Command |
|---|---|
| Claude Code | `claude plugin uninstall dev@dev-skills && claude plugin marketplace remove dev-skills` |
| Codex | `codex plugin remove dev@dev-skills && codex plugin marketplace remove dev-skills` |

## Develop

Try local changes in Claude Code without installing: `claude --plugin-dir .`

Run the tests: `python3 tests/run.py`

Three evals call paid models: `evals/reviews/run.py` measures the reviewers, and `evals/ralph/run.py` and `evals/factory/run.py` run the whole Ralph loop and the factory on synthetic projects.

Bump `version` in both `plugin.json` files when you release, or installed copies will not update.

## Licences

See [CREDITS.md](CREDITS.md).
