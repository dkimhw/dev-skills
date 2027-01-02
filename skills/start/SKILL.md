---
name: start
description: Look at the request and the repo, and suggest which dev skill to use next.
disable-model-invocation: true
---

# Start

Use Medium by default under the [reasoning effort policy](../reasoning.md).

Suggest one next step. Look first, then recommend; do the work only if the user then asks for it.

## Look

- What the user said, and any issue they mention: its labels, blockers and parent
- `git status -sb`, the current branch, and commits not in the default branch
- Whether `docs/agents/issue-tracker.md` exists
- If there is already work on an issue: `python3 <plugin>/skills/ralph/scripts/gates.py resume <number>`, which says what is proven and what comes next. Do not go by what the conversation says has passed
- If the request is just "what next?": open tickets that are unblocked, and `worktree list` for work already in progress

## Suggest

Take the first row that fits.

| Situation | Suggest |
|---|---|
| Something is broken, flaky or slow | `diagnose` |
| Work on an issue that has gates open | what `gates.py resume` prints after `Next` |
| A branch or uncommitted work that has not been reviewed | `code-review` |
| No `docs/agents/`, and the work involves tickets | `setup` (user starts it) |
| An issue labelled `ready-for-agent`, or a clear ticket with no open blockers | `implement` |
| A spec with several clear tickets, and the user wants them built unattended | `ralph` (user starts it) |
| Labelled GitHub issues that the user wants handled unattended | `factory` (user starts it) |
| A ticket whose blockers are open | `implement` on the blocker |
| A finished, reviewed branch about to become a PR | `cross-review` |
| An agreed spec without tickets | `cross-review` on the spec, then `tickets` |
| An idea already settled in this conversation | `implement` if small, otherwise `spec` |
| A new or vague idea | `ideate` (user starts it) |
| "Which library / how does X work?" | `research` |
| "Would this feel right / what should it look like?" | `prototype` |
| Unsure how to shape a module | `code-design` |
| Leftover worktrees | `worktree` |

Answer in this form, then stop:

> **Next: `<skill>`** because <what you saw>.
> Type `<command>`.
> <One alternative, if it is a close call.>

Write the command as this CLI needs it: `/dev:ideate` in Claude Code, `$dev:ideate` in Codex, `/ideate` in Antigravity CLI.

`setup`, `ideate`, `ralph` and `factory` can only be started by the user, so give them the command to type. For the others, offer to run it.

## When to use a fresh session

- `ideate`, `spec` and `tickets` belong in one session, because each builds on the reasoning before it.
- Each `implement` gets a fresh one: the ticket carries what it needs.
