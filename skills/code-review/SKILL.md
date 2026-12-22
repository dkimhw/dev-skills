---
name: code-review
description: Review a diff twice with fresh eyes, once against the repo's coding standards and once against the spec, and report the two separately. Use to review a branch, a PR, uncommitted work, or changes since a commit.
---

# Code review

Two reviewers read the same diff, each with a fresh context: **Standards** (does it follow this repo's rules?) and **Spec** (does it do what was asked?). They stay separate because code can pass one and fail the other, and a merged list hides that.

## 1. Fix the diff

The starting point is whatever the user named; for a PR, its base branch. If they named nothing, use the remote's default branch and say so.

```sh
base=$(git merge-base <starting point> HEAD) && git diff --stat "$base" && git ls-files --others --exclude-standard
```

This covers commits since the starting point plus uncommitted and untracked files. For a PR that is not checked out, use `gh pr diff <n>` instead.

Stop here, and say why, if the reference does not resolve or there is nothing to review.

## 2. Find the spec

In order: a ticket or spec the user named; an issue number in the branch name or commit messages; a file in `.scratch/` that matches the branch. Fetch it as `docs/agents/issue-tracker.md` describes, with its parent spec if it has one.

If there is none, run only the Standards review and report the Spec review as "no spec available".

## 3. Start both reviewers

Start two subagents at the same time, each with a fresh context. Each gets its prompt from [REVIEWERS.md](REVIEWERS.md), the diff command and base commit, and its sources:

- **Standards**: the paths of files that say how code is written here, such as `AGENTS.md`, `CLAUDE.md`, `CONTRIBUTING.md` and `docs/adr/`.
- **Spec**: the full text of the ticket and spec.

Give them nothing else. No summary of the change, no explanation of why it was done that way, no hint of what you expect them to find. If you wrote the code, your reasoning is exactly what they must not inherit.

If this CLI cannot start subagents, run each review as a separate non-interactive process, such as `claude -p` or `codex exec --sandbox read-only`. If that is not possible either, report the reviews as not run.

A reviewer that errors, times out or returns nothing usable is started once more. If it fails again, report that review as **not run**, with the reason. "Not run" and "no findings" are different results; never swap them.

## 4. Report

Check each finding against the code before passing it on. Drop one only if you can show it is wrong, and say how many you dropped and why.

```markdown
## Standards
<findings, "no findings", or "not run: reason">

## Spec
<findings, "no findings", "no spec available", or "not run: reason">
```

Keep the two lists apart and in each reviewer's own order. End with one line: how many in each, and the most serious in each.

Report only. Fix things if the user, or the skill that called this one, asks for it.
