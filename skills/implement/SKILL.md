---
name: implement
description: Check that a ticket is ready and the right size, then build it test-first in its own worktree, review it and commit it. Use when asked to build, implement or work on a ticket, spec or agreed change.
---

# Implement

Use Medium by default under the [reasoning effort policy](../reasoning.md). Apply the shared risk checklist at pre-flight. Use High for risky or uncertain work and carry that choice through testing.

Build one ticket. Check first, because a ticket that is vague or too big is cheaper to stop now than after the code exists.

Read `docs/agents/issue-tracker.md` and `docs/agents/factory.json`. If they are missing, find the check commands yourself, say that `setup` would record them, and carry on.

## 1. Pre-flight

Fetch the ticket, its comments and its parent spec. Read the code it touches, enough to know what will change. Then answer:

1. **Unblocked?** Every ticket it lists as a blocker is done. If one isn't, stop and name it.
2. **Clear?** Could you write the tests now, without making up a decision that the user would care about?
3. **Right size?** Is it one behaviour that fits in this session? Estimate the changed lines, leaving out lockfiles and generated code.

Choose a route and tell the user which, and why, in a sentence or two:

| Route | When | Do |
|---|---|---|
| **Build now** | Clear, and one behaviour | Continue to step 2 |
| **Split** | Several behaviours that could be tested separately, or a migration plus the UI for it | Propose tickets with `dev:tickets`, wait for approval, then stop |
| **Send back** | A decision is missing | Name the decision, the options you see and your recommendation. Suggest `ideate` or `dev:spec`. Stop |

If the estimate is above about 1,000 lines, say so: a diff that size is hard to review. Recommend splitting, and build it whole only if the user prefers that.

If given a spec instead of a ticket, use **split** unless the whole spec is one behaviour.

Small unknowns, such as a message's wording, are not a reason to send back. Choose, and mention it in the report.

### Coming back to earlier work

After a restart, a handoff or a compacted conversation, or when a worktree or pull request already exists, ask what is proven before doing anything else:

```sh
python3 <plugin>/skills/ralph/scripts/gates.py resume <number>
```

It compares the saved results with the files here, git and GitHub as they are now, and changes nothing there. Start at what it prints after `Next`, and do nothing it lists after `Not yet`. What the conversation or its summary says about tests, reviews or approval does not count: a gate has passed only if this says so. `pending` and `unavailable` are not passes. If the step is to ask the user, stop and ask. Run `gates.py authorize` only after the user has answered that they still want the work; never on your own judgement.

## 2. Workspace

For a GitHub ticket, reserve its number **before creating or reusing a worktree**. Use the script in the plugin's sibling Ralph skill. Skip this for local Markdown tickets and changes without an issue number.

```sh
python3 <plugin>/skills/ralph/scripts/issue_claim.py claim <number>
```

A parent claim also covers its open child tickets. Renew the parent before each ticket. If its open tickets change, stop and reassess the scope. Keep the returned token in this session. Never put it in a commit, issue, or report. If the claim fails, stop and give the reason. A claimed ticket, a linked PR, and another session's worktree all need checking before work starts. Use `claim <number> --resume` only to resume a known idle worktree. That does not override a reservation or another session’s linked PR.

- Use `status <number>` to inspect a claim. Use `renew <number> <token>` before returning to work after a break and at least once every 24 hours. If it fails, stop.
- Immediately after publishing a linked draft, run `renew <number> <token> --draft <url>` from the bound checkout before releasing the claim. Use only the URL returned for the draft you just opened. The script verifies its repository, branch and commit. Later renewals and `claim <number> --resume` in the same checkout recognise that draft while it stays a draft on the same branches. Other linked PRs still block work.
- A claim older than 24 hours without renewal is marked stale. Only after confirming the old session is gone, use `claim <number> --take-over`. If a closed or changed parent prevents takeover, use `release-stale <parent>` after the same checks to free all its children. Neither Factory nor Ralph steals stale claims.
- On completion, cancellation or handoff, run `release <number> <token>`, even if setup or checks failed. Once bound by renewal, the worktree protects the issue and its children until the checkout is removed. If setup failed before binding, the checkout only protects the issue itself.
- These reservations cover linked worktrees in this clone. For separate clones, make the work visible on GitHub with a linked draft PR or coordinate explicitly.

After a new claim, pass `--fresh` to `dev:worktree` (`worktree.py create <number> <slug> --fresh`). If another checkout appeared, stop and release the claim. Only omit `--fresh` for a claimed issue when you explicitly used `--resume`. Verify the resumed path before editing. Run `renew <number> <token>` from the worktree as soon as it is created to bind the claim to that checkout.

1. Get the worktree with `dev:worktree`, and work there for the rest of this skill. If this session is not allowed to, stop and pass on what `dev:worktree` says to do; the main checkout stays as it is.
2. Run every command in `checks` from `factory.json` before changing anything.

If a check fails, the problem was there before you. Stop, show the failure and ask. Continue only if the ticket is about that failure, or the user says to go ahead; then record what was already failing so it isn't mistaken for yours.

If the worktree was reused and holds commits or changes, read them before adding to them.

## 3. Build

Use `dev:tdd` at the seams the spec names: one failing test, the code to pass it, repeat. If it is a bug, use `dev:diagnose` instead.

Run the nearest tests as you go. If they need a temporary PostgreSQL server, use `dev:tdd`'s `databases.md`, and remove any database a failed run kept before you report. Stay inside the ticket: note other problems you find for the report.

If the work turns out much bigger than estimated, or a missing decision appears, stop and go back to the routes in step 1. Tell the user what is already done.

## 4. Check, review, commit

Save each result as you get it, so that it outlives this session. `gates.py` is the script from "Coming back to earlier work". Run it in the worktree. Each result counts only for the exact files it was obtained on.

1. Run every check with `gates.py checks <number>`, which takes them from `factory.json` and saves the result. Without that file, name each with `--run "<command>"`. All pass, apart from failures recorded in step 2.
2. Run `dev:code-review` on the uncommitted work, giving it the ticket. Save the outcome before you change anything:
   - `gates.py record <number> code-review passed`
   - `gates.py record <number> code-review failed --finding "should-fix: <file:line> <what is wrong>"`, with `--finding` for each
   - `gates.py record <number> code-review unavailable --note "<reason>"` if a reviewer was not run

   While there is uncommitted work, the saved result covers only that. If the branch already had commits that no saved review covers, `gates.py resume` keeps `code-review` at `pending` and names the commit to review from. Review from there, and add `--since <commit>` to `record`. Never name a commit from before the reviewed diff.
3. Settle each finding: **fix** it; **reject** it with evidence from the code or spec, using `gates.py settle <number> <finding> rejected --note "<evidence>"`; or **ask** the user, when it is a blocker you disagree with or it needs a decision. After fixing, run the checks and the review again and save both, because the earlier results do not cover the new code. If the finding was in code that is already committed, also save its fix with `gates.py settle <number> <finding> fixed --note "<what was done>"`.
4. For a claimed ticket, run `renew <number> <token>` immediately before committing and again before publishing. This checks ownership and looks for closure or a linked PR. Stop if the check fails.
5. Commit once, with the ticket number in the message: `Let users save an address (#42)`. For a local tracker, use the ticket's id.

If a review was not run, commit only if the user agrees, save that with `gates.py record <number> code-review skipped --user-decided --note "<why>"`, and say so in the report.

## 5. Report

- What now works, and how each acceptance criterion was checked
- Findings fixed, rejected and why
- Anything you decided, noticed or could not do
- The worktree path and branch, and changed lines if above 1,000

Before pushing or opening a pull request, run `gates.py resume <number>` once more. It shows a pull request that already exists, so that you do not open a second one. Never mark a pull request ready or merge it yourself.

If this finishes the branch, suggest `dev:cross-review`, with `--issue <number>`, before the PR. Otherwise offer to push and open a draft PR. The ticket stays open until that merges.
