# Issue tracker: Local Markdown

Specs and tickets for this repo are Markdown files in `.scratch/` in the main checkout, which is the first path `git worktree list` shows. Use that folder from every worktree too, because `ralph` reads only that one.

- One folder per feature: `.scratch/<feature>/`
- The spec is `.scratch/<feature>/spec.md`
- Tickets are `.scratch/<feature>/issues/<NN>-<slug>.md`, one file each, numbered from `01` with blockers first
- Both start with a `# ` title, which names the commits and the pull request
- Below the title of each ticket: `Status:` with a label from `triage-labels.md`, `done`, or `none` until a label applies; and `Blocked by:` with ticket numbers, or `none`
- Comments go at the bottom under `## Comments`

The spec, `.scratch/addresses/spec.md`, starts like this:

```markdown
# Saved addresses

## Problem

Customers type their address again for every order.
```

One of its tickets, `.scratch/addresses/issues/02-list.md`:

```markdown
# List saved addresses

Status: none
Blocked by: 01

## What to build

A customer sees the addresses they have saved.
```

## Reading

- **Fetch a ticket**: read the file. The user gives a path, or a number within the current feature.
- **Is it blocked?** It is blocked while any ticket it lists is not `done`.
- **Ticket id for worktrees**: `<feature>-<NN>`, because numbers repeat between features.

## Writing

- **Publish**: create the file, and the folder if needed.
- **Close**: set `Status: done`.
