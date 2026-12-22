# Dev skills

Software engineering skills that take work from idea to reviewed code. One plugin, `dev`, works in both Claude Code and Codex.

The [design](docs/design.md) describes the full plan. The skills in `skills/` are the ones that exist so far.

## Install

The repo is private, so `git` needs access to it on your machine.

**Claude Code**

```sh
claude plugin marketplace add dkimhw/dev-skills
claude plugin install dev@dev-skills
```

Run a skill with `/dev:tdd`.

**Codex**

```sh
codex plugin marketplace add dkimhw/dev-skills
codex plugin add dev@dev-skills
```

Run a skill with `$dev:tdd`.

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

Run the tests: `python3 -m unittest discover tests`

Bump `version` in both `plugin.json` files when you release, or installed copies will not update.

## Licences

See [CREDITS.md](CREDITS.md).
