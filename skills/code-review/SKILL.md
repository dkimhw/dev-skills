---
name: code-review
description: Review a diff twice with fresh eyes, once against the repo's coding standards and once against the spec, and report the two separately. Use to review a branch, a PR, uncommitted work, or changes since a commit.
---

# Code review

Use High by default under the [reasoning effort policy](../reasoning.md).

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

Start two subagents at the same time, each with a fresh context and High reasoning effort where supported. Each gets its prompt from [Reviewer prompts](#reviewer-prompts) below, the diff command and base commit, and its sources:

- **Standards**: the paths of files that say how code is written here, such as `AGENTS.md`, `CLAUDE.md`, `CONTRIBUTING.md` and `docs/adr/`.
- **Spec**: the full text of the ticket and spec.

Give them nothing else. No summary of the change, no explanation of why it was done that way, no hint of what you expect them to find. If you wrote the code, your reasoning is exactly what they must not inherit.

If this CLI cannot start subagents, run each review as a separate non-interactive process, such as `claude -p --effort high` or `codex exec --sandbox read-only --effort high`. If that is not possible either, report the reviews as not run.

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

## Reviewer prompts

Fill in the angle brackets. Send only the matching prompt to each reviewer.

### Both prompts start with

> You are reviewing a code change you did not write. Read the diff with `<diff command>` and read these untracked files in full: `<list>`. Read as much of the surrounding code as you need. Change nothing.
>
> For each finding give: severity (**blocker**: must not merge; **should fix**; **minor**), `file:line`, what is wrong, and what goes wrong because of it. Quote the rule or requirement it breaks. Report only what you have confirmed in the code. If you find nothing, say "no findings". Stay under 400 words.

### Standards

> The repo's own rules are in: `<paths>`. Report every place where the diff breaks one of them, quoting the rule.
>
> Also look for the problems below. These are judgement calls: never blockers, and a rule in the repo overrides them.
>
> - **Unclear name**: it does not say what the thing is or does
> - **Duplication**: the same logic more than once in this change
> - **Misplaced logic**: a function that mostly works on another module's data
> - **Clumped values**: the same few values always passed together
> - **Bare primitives**: a string or number standing in for a real concept
> - **Repeated branching**: the same switch on the same type in several places
> - **Scattered change**: one idea needing small edits in many files
> - **Mixed purpose**: one module changed for unrelated reasons
> - **Unneeded generality**: options or hooks nobody asked for
> - **Pass-through**: a layer that only forwards calls
> - **Weak tests**: tests that would still pass if the behaviour broke, or that break when only the internals change
>
> Skip anything a linter, formatter or type checker already enforces.

### Spec

> This is what was asked for:
>
> `<full text of the ticket and spec>`
>
> Go through it one requirement at a time. Report:
>
> - requirements that are missing or only partly done
> - requirements that look done but behave wrongly, including on empty, failing and repeated input
> - behaviour in the diff that nobody asked for
> - acceptance criteria with no test that would catch them breaking
>
> Work belonging to other tickets of the same spec is not missing from this one.
