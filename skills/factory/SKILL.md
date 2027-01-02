---
name: factory
description: Take labelled GitHub issues to draft pull requests unattended, stopping only for spec approval and merge. Started by the user only.
disable-model-invocation: true
---

# Factory

The script applies the [reasoning effort policy](../reasoning.md) per phase. Use `queue --effort high` to keep builder work at High. Independent reviews always use High.

A script that looks at the labels on GitHub issues and does the next step for each: draft a spec and tickets, or build what was approved with `ralph`. It never merges, and it never gives itself approval.

The script is `scripts/factory.py` in this skill's folder. It does the work, not you: leave the issues, the worktrees and the labels alone while it runs.

## Labels

| Label | Who adds it | What happens |
|---|---|---|
| `ready-for-spec` | The user | A spec and tickets are drafted, cross-reviewed and posted in one comment |
| `needs-approval` | Factory | The draft waits. A comment from someone with write access gets a revised draft |
| `ready-for-agent` | The user | The issue is approved, and gets built |
| `ready-for-human` | Factory | It stopped, and a comment says why. The user removes the label when that is settled |

**Never add `ready-for-spec` or `ready-for-agent` yourself**, unless the user has just told you to for that issue. They stand for the user's decision, and you share their GitHub login.

`docs/agents/triage-labels.md` may give them other names.

## Before the first run

- The repo has been set up (`setup`), the config is on the base branch, and `ralph` works there. Everything in the `ralph` skill's "Before starting" applies.
- Tell the user what will happen: which issues, that it uses their plan or API credit for each, that it comments on the issues, changes their descriptions once a draft is approved, adds sub-issues, pushes branches and opens draft pull requests. Starting `factory` is their go-ahead for that.

## Run

```sh
python3 <this skill's folder>/scripts/factory.py status
python3 <this skill's folder>/scripts/factory.py run [<issue> ...]
```

`status` shows what a pass would do with each issue and why, and changes nothing. `run` makes one pass, one issue after the other, and can take hours, so run it in the background, or give the user the command for a terminal of their own. From inside Codex, ask to run it outside the sandbox. For a first try, name one small issue.

`--builder`, `--model` and `--base` are the same as for `ralph`. With `--builder agy`, Neon uses Medium for pre-flight and acceptance, High for drafts and reviews, and escalates risky builds and reproductions to High. Codex cross-reviews at High. The `ralph` skill lists what that needs. `--take-over` is for an issue that a factory on another machine started and will not finish.

For one issue that was built, `python3 <plugin>/skills/ralph/scripts/gates.py resume <issue>` shows which checks, reviews and approvals hold for the code as it is now, and what comes next.

To stop it, interrupt it, or remove `ready-for-agent` from the issue. The next run continues where it was.

## Keep temporary files on disk

To move temporary checkouts and sandboxed tests off a memory-backed `/tmp`, set `DEV_FACTORY_SCRATCH` to an existing writable directory on disk. Use an absolute path outside Git repositories and `/run`. Under your home directory, Codex also needs to list each directory along the path to hide unrelated files. Factory checks the path before starting work. You choose the filesystem.

```sh
mkdir -p "$HOME/.cache/factory-scratch"
export DEV_FACTORY_SCRATCH="$HOME/.cache/factory-scratch"
python3 <this skill's folder>/scripts/factory.py run
```

`run`, `watch` and `daily run` read the setting, and so do a standalone `ralph` run and the test databases of interactive work (`databases.md` in the `tdd` skill). They can share the directory. Run `daily on` again to update an existing nightly schedule. Leave the variable unset to keep the default temporary storage.

Each job gets a private `factory-job-*` directory. Each sandboxed check sees its own subdirectory as `/tmp`. The issue’s worktree stays in its usual location.

Factory removes the job directory on success, failure and cancellation. The watcher also cleans up after a killed worker. If cleanup fails, a warning names the directory. A power loss or forced shutdown can leave files without a warning. Before deleting leftovers, verify that no running job uses them.

## When a worker can start

Before each start, Factory checks free space on the filesystem containing `DEV_FACTORY_SCRATCH` (or Python’s default temporary directory) and Linux `MemAvailable` from `/proc/meminfo`. Swap does not count. Set these positive whole numbers of MiB in the scheduler’s environment. Run `daily on` again after changing them.

| Per worker | Default | Setting |
|---|---:|---|
| Scratch space | 1536 MiB | `DEV_FACTORY_SCRATCH_MIB` |
| Available memory | 1024 MiB | `DEV_FACTORY_MEMORY_MIB` |

Choose enough for a temporary checkout, tests and their output. These are estimates for deciding when to start. They do not limit what a worker can use. Factory keeps a full allowance for each active worker until it finishes, even during review or CI and even if some of its use already shows in the readings. With one worker active, the defaults require 3072 MiB of free scratch space and 2048 MiB of available memory to start another.

If either reading is too low or unavailable, active jobs continue. Factory also waits if the scratch filesystem runs out of space to create a job directory, even when it reports enough free bytes. `status` shows the last reading, the required amount and elapsed wait. `watch` checks again on its next poll or when a worker finishes. During a delay, `run` and `daily run` check locally every two seconds and revisit the queue at least once a minute. Scheduled stop times still apply. Recovery goes through the usual approval, hold and ownership checks.

## Queue a job or retry

From another terminal in any linked worktree, submit a unique name and one issue number. Use the same command to retry an issue once you have resolved the cause of the stop.

```sh
python3 <this skill's folder>/scripts/factory.py queue retry-42 42 --builder claude --model opus --effort high
python3 <this skill's folder>/scripts/factory.py status
python3 <this skill's folder>/scripts/factory.py cancel retry-42
```

The local queue survives restarts. Submission starts no workers. The active `run` checks the queue between issues and before exiting. A `watch` with a free slot checks for new submissions even between GitHub polls. If neither is running, the next `run` or `watch` picks up the queue. Named jobs are additional to any issue numbers on that command. Scheduled daily passes do not drain the queue.

Factory takes eligible requests in submission order, skipping blocked ones. Status shows the name, issue, wait time and, while waiting, the position and last known reason. Cancel by name before dispatch. Cancellation withdraws that request only. An independently watched GitHub label can still trigger work. To hold the issue itself, use `ready-for-human`. Queueing never grants approval or clears a hold.

Explicit builder, model and effort settings travel with the job. A build that has started keeps its own builder and model. Choose an effort your builder supports. `--builder agy` selects a Neon tier per phase. An explicit Medium or High sets a floor. Omitted builder and model settings use the scheduler defaults at dispatch. Omit effort for automatic selection. Naming a builder clears the scheduler’s model override unless you specify a model too. The scheduler supplies the base branch and sandbox settings.

## Shared issue ownership

Factory checks the issue and its open tickets before dispatch and reserves them together while working. A reservation from Ralph or `dev:implement`, a separate matching worktree, or a linked pull request (including a draft) makes the spec wait. Use `status` to see why. Other independent issues can still run. Factory checks again before building each ticket and publishing. If a conflict appears during work, Factory reports a stop in the progress comment and returns 2 from `run`. It leaves the labels alone. In `watch`, a worker that stops for an ownership conflict waits at least one poll interval before retrying that issue. Resolve conflicts before resuming. `--take-over` does not bypass these checks.

Reservations cover all linked worktrees in this clone. Other clones see linked PRs but cannot see a local reservation. To hold a ticket manually, use `ready-for-human` before work starts. Removing `ready-for-agent` on a child alone leaves its parent approval in place.

## Keep watching

Start `watch` only when the user asks for an ongoing run. Explain that future labelled issues can spend plan or API credit and make the same GitHub changes as `run` until stopped. Use a terminal that can stay open.

```sh
python3 <this skill's folder>/scripts/factory.py watch --workers 2
```

By default one issue runs at a time. `--workers 2` allows two independent issues at once, each in a separate process. Drafting uses a slot too. Tickets within a spec still run one at a time. Spec approval and merging stay with the user.

With room to start work, Factory polls GitHub every 60 seconds (`--interval` sets the seconds). It checks again when a worker finishes. Name issue numbers to watch just those issues. One watcher owns the repository lock across linked worktrees, so a second `watch` or `run` exits. Use `status` from another terminal to see what is running, waiting or stopped.

### Change the builder for new work

From another terminal in any linked worktree, switch between Claude and Codex without restarting the watcher:

```sh
python3 <this skill's folder>/scripts/factory.py watch --workers 2 --builder claude
python3 <this skill's folder>/scripts/factory.py builder codex
python3 <this skill's folder>/scripts/factory.py status
python3 <this skill's folder>/scripts/factory.py builder claude --model opus
```

`builder` first checks the sandbox and the login of the one you name, which for Claude takes one short model call. If that fails it says why, and the earlier choice stands. Without `--model` an earlier model choice is dropped.

The choice applies to whatever starts next, as soon as one worker is free. A running draft finishes with its builder, and once approved it is built by the choice of that moment. A build starts once its worktree is set up and the checks pass. It keeps the builder and model it started with until it is done: through retries, handovers, restarts, review comments and whatever `--builder` a later command or queued job names. That way the cross-review knows who wrote the branch. An alias such as `opus` is settled by the builder's first answer: the build goes on with that exact model, also if the alias later stands for a newer one. A build that started without a named builder may still go to either until its builder has answered, handed over, or left commits or unfinished changes. To have another builder do it from the start, close its pull request and delete its branch and worktree.

The choice is saved in this clone. `watch --builder` replaces it, and `watch` without a builder uses it. `run` and `daily run` ignore it. `status` shows it, and the builder of each running or paused build. Switching approves nothing, clears no hold and merges nothing.

### When something stops working

When a provider reaches its usage limit before anything is built, a run goes on with the other one, under the same conditions as `ralph`. A build that has commits or unfinished changes pauses instead, until its own builder has usage again, and other issues go on. For temporary network or service failures, or when no provider has usage left, Factory waits longer between retries, up to 15 minutes or the configured interval if longer. A repeated refusal such as a rejected push needs a person. Ctrl-C or SIGTERM stops the watcher and its workers. Repeat the command to resume unfinished work. Removing approval from an issue leaves the watcher running for other issues.

## The daily run

To have it run every night, as a systemd user timer on this machine:

```sh
python3 <this skill's folder>/scripts/factory.py daily on
python3 <this skill's folder>/scripts/factory.py daily status
python3 <this skill's folder>/scripts/factory.py daily off
```

**Only the user turns it on**: run `daily on` only when they have just asked for it, having told them what a run does and that it spends plan or API credit each night. It starts at 00:15 unless set otherwise, and a machine that was asleep then starts when it wakes. `daily on` also takes `--builder`, `--model` and `--base`. Run it again after changing the start time, or after updating this plugin, since the timer keeps the path of this script. If a run uses Antigravity, turn it on from a session where `agy login --status` succeeds: the timer also keeps whether that session came in over SSH, which `agy` may need to find its login. See [Troubleshooting Antigravity login](antigravity-login.md) before replacing an existing schedule. `daily off` leaves a run that is going. If `status` says it runs only while logged in, pass that on. The next report names any nights that were missed.

To make one pass now:

```sh
python3 <this skill's folder>/scripts/factory.py daily run
```

With `--scheduled`, as the scheduler runs it, it keeps to the daily hours: no new issue or pull request is started from 05:00, everything stops at 06:00, and the next run takes that up first. Started from 06:00 it does nothing. Without it, a run has no time limit.

One unattended pass over the labelled issues, one at a time: bugs first, then those that block the most open issues, then the oldest. Start it only when the user asks, as with `run`.

It adds one comment to the repo's report issue, which it makes on the first run; closing that issue starts a new one. The first line says whether the run finished, stopped early or failed. **Review** lists the pull requests the factory itself opened, oldest first, with what to check by hand. **Answer** has the drafts and stopped issues waiting for the user. **Next** has what the next run would take if nothing is reviewed first. **Rest** has the other open issues and why they were left. A report that cannot be posted is saved and posted by the next run.

Comments on the factory's own pull requests come first, whatever the caps say. Top-level, review and inline comments from people with write access are each handled once and answered: with what changed, with why nothing did, or with a question, which **Answer** then lists. Bots and resolved threads are ignored. Changes pass the checks, the review of each commit and CI, but not the acceptance scenarios or the cross-review again, and the pull request says so. A pull request whose approval is gone, that is no longer a draft, or that has commits the factory did not make is left alone and listed.

After the comments, each of those pull requests that conflicts with its base gets the base merged in and the checks run again, under the same rules. Nothing is force-pushed.

New builds start only while the factory's open pull requests and unfinished builds are under the review cap, and new drafts only while few enough wait for approval. Publishing an approved draft is not held back. `docs/agents/factory.json` on the base branch can change the caps and the local times, shown here with their defaults:

```json
"daily": {"review_cap": 3, "draft_cap": 2, "start": "00:15", "stop_new": "05:00", "stop": "06:00"}
```

A pull request counts as the factory's only if it opened it since this was added. It takes the same `--builder`, `--model` and `--base` as `run`.

## What it does with an approved issue

- **With tickets**: all of them are built, into one pull request.
- **Without tickets**, a fresh agent first decides: build it as one ticket, draft a spec because it is too big, or send it back with a question.
- **A bug**, or a ticket labelled `bug`, needs a test that fails because of it, confirmed by another fresh agent, before anything is fixed. If that cannot be made, or the behaviour is intended, it goes back to the user.
- **Anything else** is tried at the end against acceptance scenarios, written before the build and kept from the builder. The builder hears only which behaviour failed.

It works only from text the user approved. If someone else edits the issue or one of its tickets after `ready-for-agent` was added, it stops. It ignores comments from people without write access.

## Report

- Each issue's result: the draft, or the pull request's link
- What needs the user, first: open decisions, stopped issues, failed scenarios, and everything under "Needs you" in the pull request
- What it left alone and why, from `status`
