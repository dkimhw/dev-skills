# Issue tracker: Local Markdown

Specs and tickets for this repo are Markdown files in `.scratch/`.

- One folder per feature: `.scratch/<feature>/`
- The spec is `.scratch/<feature>/spec.md`
- Tickets are `.scratch/<feature>/issues/<NN>-<slug>.md`, one file each, numbered from `01` with blockers first
- Near the top of each ticket: `Status:` with a label from `triage-labels.md`, or `done`; and `Blocked by:` with ticket numbers, or `none`
- Comments go at the bottom under `## Comments`

## Reading

- **Fetch a ticket**: read the file. The user gives a path, or a number within the current feature.
- **Is it blocked?** It is blocked while any ticket it lists is not `done`.
- **Ticket id for worktrees**: `<feature>-<NN>`, because numbers repeat between features.

## Writing

- **Publish**: create the file, and the folder if needed.
- **Close**: set `Status: done`.
