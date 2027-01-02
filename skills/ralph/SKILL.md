---
name: ralph
description: Build all of a spec's tickets unattended, one fresh sandboxed agent per attempt, ending in one cross-reviewed draft pull request. Started by the user only.
disable-model-invocation: true
---

# Ralph

The script applies the [reasoning effort policy](../reasoning.md) per phase. Use `run --effort high` to keep builder work at High. Independent reviews always use High.

A script works through a spec's tickets. For each one it starts a fresh agent in a sandbox, runs the repo's checks itself, has two other fresh agents review the change, and commits. When no more tickets can be built, a different model reviews the whole branch, and the script opens a draft pull request. It never merges.

The script is `scripts/ralph.py` in this skill's folder. It does the work, not you: leave the tickets, the worktree and the tracker alone while it runs.

## 1. Before starting

- The spec is cut into tickets with blocking links (`dev:tickets`), and the user has read them. Nobody answers questions during a run, so vague tickets come back unbuilt. If the spec had no `dev:cross-review`, say so.
- `docs/agents/factory.json` is on the base branch, with `checks`. If tickets may add packages, `dependencies.install` says how. If the checks need tools from the home folder, such as `~/.nvm`, list those folders in `sandbox.readable`: the home folder is hidden from agents and checks. There is no network, so checks that need one fail. `worktree.setup` does get the network and can read the main checkout, but not the home folder. It runs again when a merge of the base branch changes the packages, so it must be safe to repeat.
- Tell the user what will happen: which spec, how many tickets, which CLI builds, that it uses their plan or API credit for up to twice as many builder runs as there are tickets (at least 3), two reviews of each, and a few more runs to fix what cross-review and CI find, and that it pushes a branch and opens a draft pull request. Starting `ralph` is their go-ahead for that.

## Test execution and memory

Builders run only targeted tests, one foreground command at a time. Ralph runs the configured checks in order before building and after changes. Keep the full test suite in `checks`. A check should only look: use `eslint`, not `eslint --fix`, and have git ignore what it writes. If one changes the files, Ralph puts them back and lists the checks as unproven under "Needs you". Each command must also run its own packages and workers serially on memory-constrained hosts.

Two optional settings stay local to the clone. Set them once on Linux hosts that need them.

- `git config --local dev.ralphSerialVitest true` loads a guard in builder Node processes. Use `vitest run path/to/file.test.ts --maxWorkers=1` with an explicit `.test` or `.spec` file. The guard uses `flock` to reject overlapping Vitest CLI runs in the same worktree and rejects shards and unfiltered suites. It requires inherited `NODE_OPTIONS`. Ralph's own checks run outside this guard.
- `git config --local dev.ralphMemoryMax 7G` caps a standalone `ralph.py run` and its children together using a systemd user scope. Choose a positive integer in M or G that fits the host. This requires a working user manager and memory controller. Keep the same limit on any background service that launches Ralph. If the limit is reached, inspect the journal before resuming.

Use `git config --local --unset` with the setting name to remove an override.

## Keep temporary files and test databases on disk

Checks see a `/tmp` of their own, in memory by default. Builders use the system's temporary folder, where a test database they leave behind stays. To put both on disk, set `DEV_FACTORY_SCRATCH`, the setting that Factory uses, before the run. The `factory` skill lists what the folder has to be. A folder that cannot be used stops the run with the reason.

```sh
mkdir -p "$HOME/.cache/factory-scratch"
export DEV_FACTORY_SCRATCH="$HOME/.cache/factory-scratch"
```

Each run gets a private `ralph-job-*` directory in it, and each builder and check its own subdirectory. Checks still see theirs as `/tmp`. When a builder or check ends, the processes it started are stopped, databases included, and its subdirectory is removed. The run's directory goes on success, failure and interruption. If that fails, a warning names it. After `kill -9` or a power loss it stays without a warning. Before deleting it, verify that no run uses it. Never clear the shared folder or `/tmp` as a whole.

## Shared issue ownership

Ralph reserves a GitHub spec and its open tickets in the clone's common Git directory. With `--ticket` it reserves the spec and only the selected ticket. Factory and `dev:implement` use the same reservations. Automatic claims release when the run and its guarded commands exit. Use `python3 <this skill's folder>/scripts/issue_claim.py status <number>` to check a reservation. Interactive reservations and stale recovery are described in `dev:implement`.

A separate matching worktree or an existing linked PR, including a draft, means another session may own the work. Ralph leaves it alone. Its own recorded worktree and draft can be resumed. If the checkout was removed, keep its local branch and spec title unchanged so Ralph can recreate it. If GitHub lost the reply to a draft creation, Ralph checks the PR against the recorded branch, base, commit and draft marker before resuming. A merged PR stops work unless the issue was reopened after the merge. If creation was interrupted before the checkout was recorded, treat it as an independent worktree. Check its branch, edits, and active sessions before deciding whether to remove it and retry. When GitHub returns an incomplete list of linked PRs (including more than 100), the issue waits for manual review. Other clones can see linked PRs only. Local Markdown runs keep their existing per-spec lock.

If a partial draft was squash-merged or rebased, Ralph can continue the remaining tickets on a new branch from the updated base. It checks that its recorded PR merged the exact checkout commit and accounts for all the tickets on that branch. The previous branch is kept. Uncommitted work or uncertain ownership stops the run for review.

For an older Ralph checkout interrupted or handed over **before its first commit**, check that no session is using it and that its edits belong to that run. From the checkout root, run `python3 <this skill's folder>/scripts/issue_claim.py resume-legacy <spec>` with the original `--base` if needed. This records ownership without editing the work or starting a builder. Then retry the original Factory or Ralph command.

## 2. Run

```sh
python3 <this skill's folder>/scripts/ralph.py run <spec>
```

`<spec>` is the issue number, or the folder in `.scratch/`. It can take hours, so run it in the background, or give the user the command for a terminal of their own. It needs the network, `gh` and the CLI's login, so from inside Codex ask to run it outside the sandbox.

| Option | For |
|---|---|
| `--ticket <id>` | One ticket, without the pull request. A good first try in a repo |
| `--builder claude` or `codex` | Which CLI builds. Default: the first whose sandbox works |
| `--builder agy` | Build with Gemini Neon. See below |
| `--model <name>` | The builder's model |
| `--effort <level>` | Override the builder default for this run |
| `--base <branch>` | Building on something other than the default branch |

It refuses to start without a working sandbox. `--dangerously-skip-sandbox` exists for disposable machines; never suggest it as a way past a failing check, and use it only if the user asks for it by name. `setup` explains how to fix a sandbox.

### Building with Gemini Neon

`--builder agy` uses Neon Medium for routine work, High for risky changes and per-ticket reviews, and Low for PR note cleanup. It is used only when named and never switches builders. Use `--effort high` to keep every phase at High. `gpt-6.3-astra` does the cross-review through Codex. Before starting it needs all of these, and stops if one is missing:

- `agy` and `codex` installed and logged in, and `bwrap` and Codex's sandbox working. `python3 <setup skill's folder>/scripts/sandbox_check.py agy` checks the login, model and containment with one short model call.
- This repo's agreement to a second provider, on the base branch. The run stops if a newer base it fetches has withdrawn it.
- The reviewer, set in the clone with `git config --local dev.neonReviewModel gpt-6.3-astra`. Any other model is refused here, and again when the review starts. It runs with high effort. `dev:cross-review` describes the optional quota fallback.

The builder has no tools. It runs in an empty temporary folder and proposes one shell command at a time. Ralph runs each in the same container as the checks, without network, credentials or the home folder, and sends back a shortened result. Each step is a new model call that carries the recent steps with it, so a ticket can take many calls. At most 200 steps count as one attempt.

## 3. While it runs

It prints one line per step. `ralph.py status <spec>` shows where it stands and where the agents' full output is. For each builder run it also shows the time, the largest context the agent reached and the changed lines so far, which tells whether tickets are cut to the right size. The context is known for Claude only.

Each builder keeps a progress note, so that the next one can go on after an attempt that was cut off. The note is never committed or shown to reviewers. If the ticket is handed over, `status` shows it.

`status` also shows each gate: the hold and approval on the issue, the tickets, the base branch, the checks, the reviews, the pull request and CI, with what has to happen next. It asks git and GitHub each time. A saved result counts only for the code it was obtained on, so after a new commit or a moved base branch it says what has to be checked again. `python3 <this skill's folder>/scripts/gates.py resume <spec>` prints only that part. Trust it over what a conversation remembers.

To stop it, interrupt it; running the same command again continues without repeating finished tickets, names what an earlier review left open, including one from an interactive session or for a ticket that was reworded since, and merges the base branch in if it has moved. It does not open another pull request if you closed its draft. However it ends, `kill -9` included, its agents and everything they started stop with it, and a new run waits until they have.

| It stops or skips when | What happens |
|---|---|
| The spec gets `ready-for-human`, or loses `ready-for-agent` after it was seen with it | The run stops before the next ticket or push, and keeps the work. It goes on once the user has removed or restored the label |
| A ticket fails 3 attempts, needs a decision, or has a disputed blocker | The ticket gets `ready-for-human` and a comment, its unfinished work goes to a local `ralph-unfinished/` branch, and the next unblocked ticket starts |
| An agent is silent for 10 minutes, or an attempt with its checks and reviews takes 60 | The attempt ends and counts |
| It has used twice as many builder runs as there were tickets, or 3 if that is more | The run stops. Running it again continues |
| The builder's plan reaches its usage limit | It goes on with the other CLI, if the repo agreed to a second provider and `--builder` was not given. Cross-review by the exhausted provider is replaced by one from the provider that is left |
| The CLI or a reviewer does not work | The run stops with the work kept, because the tickets are not to blame |
| CI fails | Up to 2 rounds of fixes, then it is the user's |
| The base branch has moved | It is merged in before the cross-review, and again if the pull request conflicts while waiting for CI. A builder resolves conflicts and checks that fail with it. If that does not work, the branch stays as it was, and the pull request says that it conflicts |

The limits are in `factory.json`.

## 4. Report

- The pull request's link, and which tickets are in it
- Everything under "Needs you" in its description, first: handed-over tickets, open findings, reviews that were not run or have no saved result for this code, failing CI, a conflict with the base branch
- For a handed-over ticket: once the user has answered on the ticket, they remove `ready-for-human` and run the command again. The same pull request is updated

The tickets close when the user merges.
