---
name: factory
description: Take labelled GitHub issues to draft pull requests unattended, stopping only for spec approval and merge. Started by the user only.
disable-model-invocation: true
---

# Factory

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

`--builder`, `--model` and `--base` are the same as for `ralph`. `--take-over` is for an issue that a factory on another machine started and will not finish.

To stop it, interrupt it, or remove `ready-for-agent` from the issue. The next run continues where it was.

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

When a provider reaches its usage limit, a run goes on with the other one, as `ralph` does. For temporary network or service failures, or when no provider has usage left, Factory waits longer between retries, up to 15 minutes or the configured interval if longer. A repeated refusal such as a rejected push needs a person. Ctrl-C or SIGTERM stops the watcher and its workers. Repeat the command to resume unfinished work. Removing approval from an issue leaves the watcher running for other issues.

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
