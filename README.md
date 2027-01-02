# Dev skills

Software engineering skills that take work from idea to reviewed code. One plugin, `dev`, works in Claude Code, Codex and Antigravity CLI.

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

**Antigravity CLI (`agy`)**

From the root of a local clone, run:

```sh
agy plugin install .
agy plugin list
```

Restart `agy` and run `/start` or `/tdd`. Antigravity uses [skill names directly](https://antigravity.google/docs/slash-commands/). If you previously copied `cross-review` and its setup helpers into `~/.gemini/antigravity-cli/skills/`, move those copies outside the skills directory to avoid loading stale instructions.

All 16 skills are included. For Neon and Codex to review each other's work, follow the [pairing instructions](skills/cross-review/SKILL.md#pairing-antigravity-and-codex). Use `/worktree` to create a worktree in the standard location.

The [reasoning effort policy](skills/reasoning.md) sets Medium for routine work and High for planning, risky changes and independent reviews.

`ralph` and `factory` can build with Gemini Neon through `agy` if you pass `--builder agy`. That needs no installation in Antigravity. See [what it needs](skills/ralph/SKILL.md#building-with-gemini-neon).

## Update

| | Command |
|---|---|
| Claude Code | `claude plugin marketplace update dev-skills && claude plugin update dev@dev-skills` |
| Codex | `codex plugin marketplace upgrade dev-skills && codex plugin add dev@dev-skills` |
| Antigravity CLI | Update your local clone and rerun `agy plugin install .` from its root |

Restart the CLI afterwards.

## Remove

| | Command |
|---|---|
| Claude Code | `claude plugin uninstall dev@dev-skills && claude plugin marketplace remove dev-skills` |
| Codex | `codex plugin remove dev@dev-skills && codex plugin marketplace remove dev-skills` |
| Antigravity CLI | `agy plugin uninstall dev` |

## Develop

Try local changes in Claude Code without installing: `claude --plugin-dir .`

Run the tests: `python3 tests/run.py`

Three evals call paid models: `evals/reviews/run.py` measures the reviewers, and `evals/ralph/run.py` and `evals/factory/run.py` run the whole Ralph loop and the factory on synthetic projects.

Bump `version` in all three `plugin.json` files when you release, or installed copies will not update.

## Licences

See [CREDITS.md](CREDITS.md).
