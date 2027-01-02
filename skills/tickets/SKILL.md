---
name: tickets
description: Cut a spec or plan into tickets that can each be built and tested alone, with blocking links, and publish them to the project's tracker. Use after a spec is agreed, or when a ticket turns out to be too big.
---

# Tickets

Under the [reasoning effort policy](../reasoning.md), use Medium to decompose an existing spec. Use High when defining scope directly from a vague request.

Read `docs/agents/issue-tracker.md` to learn how to publish. If it is missing, ask the user to run `setup` first. If given a reference, fetch the full spec and its comments.

If the source is a spec that has had no `dev:cross-review`, recommend one before cutting it up, because a mistake found now is fixed once instead of in every ticket. Its `status` command, with `--subject spec-<id>`, shows `"round": 0` if there has been none on this machine. Carry on without it if the user prefers.

## 1. Draft

Name security, data integrity and cross-module risks in each affected ticket so builders can choose High. Cut **vertical slices**. Each ticket goes through every layer it needs, however thinly, and leaves something that works. "Add the table", "add the endpoint", "add the page" are layers; "a user can save one address" is a slice.

Each ticket must:

- be testable on its own, at a seam the spec names;
- fit in one fresh agent session, which usually means under about 1,000 changed lines (an estimate; `ralph.py status` shows what real runs used);
- stand alone: a builder who reads only the ticket and the spec has nothing left to decide.

Put any refactoring that makes the rest easier first. Link a ticket as blocked only by tickets it cannot start without.

**Wide mechanical changes**, such as renaming a column used everywhere, cannot be sliced this way. Sequence them:

1. **Add** the new form beside the old one.
2. **Migrate** callers in batches, one ticket per package or folder, each blocked by the first.
3. **Remove** the old form, blocked by every batch.

The checks pass after each ticket, because the old form still exists until the end.

## 2. Get approval

Check the draft against the spec: every numbered behaviour belongs to a ticket. Then show the list, with each ticket's title, what works once it is done, and what blocks it. Ask whether any should be merged, split or dropped.

Revise until the user approves. Publish only after that.

## 3. Publish

Follow `docs/agents/issue-tracker.md`, blockers first. On GitHub, make each ticket a sub-issue of the spec, with native blocking links. Locally, write one file per ticket, with a `# ` title and the `Status:` and `Blocked by:` lines above this text.

```markdown
## What to build

What works once this is done, from the user's side.

## Acceptance criteria

- [ ] A checkable result

## Tested at

The seam, from the spec.
```

As with the spec, leave out file paths and code.

Afterwards, read the tickets back from the tracker and confirm that the parents and blocking links are right. Leave the spec issue's text and state alone.

`ready-for-agent` means a person has approved the work for building. Ask whether to add it, and do so only on a yes.

## 4. Next

Name the tickets that can start now. Suggest building each with `dev:implement` in a fresh session: the tickets carry what is needed. If there are several, mention that the user can start `ralph` to build them all unattended.
