---
name: implement
description: Check that a ticket is ready and the right size, then build it test-first in its own worktree, review it and commit it. Use when asked to build, implement or work on a ticket, spec or agreed change.
---

# Implement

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

## 2. Workspace

1. Get the worktree with `dev:worktree`, and work there for the rest of this skill. If this session is not allowed to, stop and pass on what `dev:worktree` says to do; the main checkout stays as it is.
2. Run every command in `checks` from `factory.json` before changing anything.

If a check fails, the problem was there before you. Stop, show the failure and ask. Continue only if the ticket is about that failure, or the user says to go ahead; then record what was already failing so it isn't mistaken for yours.

If the worktree was reused and holds commits or changes, read them before adding to them.

## 3. Build

Use `dev:tdd` at the seams the spec names: one failing test, the code to pass it, repeat. If it is a bug, use `dev:diagnose` instead.

Run the nearest tests as you go. Stay inside the ticket: note other problems you find for the report.

If the work turns out much bigger than estimated, or a missing decision appears, stop and go back to the routes in step 1. Tell the user what is already done.

## 4. Check, review, commit

1. Run every check. All pass, apart from failures recorded in step 2.
2. Run `dev:code-review` on the uncommitted work, giving it the ticket.
3. Settle each finding: **fix** it; **reject** it with evidence from the code or spec; or **ask** the user, when it is a blocker you disagree with or it needs a decision. Run the checks again after fixing. If you fixed a blocker, review once more.
4. Commit once, with the ticket number in the message: `Let users save an address (#42)`. For a local tracker, use the ticket's id.

If a review was not run, commit only if the user agrees, and say so in the report.

## 5. Report

- What now works, and how each acceptance criterion was checked
- Findings fixed, rejected and why
- Anything you decided, noticed or could not do
- The worktree path and branch, and changed lines if above 1,000

If this finishes the branch, suggest `dev:cross-review` before the PR. Otherwise offer to push and open a draft PR. The ticket stays open until that merges.
