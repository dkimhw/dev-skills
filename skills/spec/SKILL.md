---
name: spec
description: Write up a settled idea as a spec and publish it to the project's tracker. Use after an idea has been discussed and agreed, and it is too big to build in one sitting.
---

# Spec

Use High by default under the [reasoning effort policy](../reasoning.md).

Turn what has been agreed in this conversation into a spec someone could build from without having been here.

Read `docs/agents/issue-tracker.md` to learn where to publish. If it is missing, ask the user to run `setup` first.

## 1. Check it is settled

List the decisions the build depends on. If one is still open, name it and suggest `ideate`; do not fill the gap with a guess. Small gaps can go in the spec as a stated assumption.

Explore the code the work touches, if you haven't. Use the words in `CONTEXT.md` and respect `docs/adr/`.

## 2. Agree where it will be tested

A **seam** is a public interface where behaviour can be observed. Choose the fewest seams that cover the feature, prefer existing ones, and go as high as you can; one is ideal. Tell the user which you chose and wait for them to confirm, because every ticket's tests will be written there.

## 3. Write it

Use the [template](#template) below. Then reread it as someone who never saw this conversation, and fix whatever they could not follow or would have to decide for themselves.

## 4. Publish

Show the user the spec, and publish it when they agree, as `docs/agents/issue-tracker.md` describes. Give it a short title: the issue's title on GitHub, a `# ` first line in a local file. Give them the link, or the path of the file. Suggest `dev:cross-review` on the spec next, then `dev:tickets`, in this same session.

`ready-for-agent` means a person has approved the work for building. Add it only if the user tells you to.

## Template

Leave out a section that has nothing in it.

```markdown
## Problem

What is wrong or missing now, for whom.

## Solution

What will be different, from the user's side.

## Behaviour

A numbered list of what the finished feature does, each one checkable. Cover the awkward cases as well as the main path: empty, failing, repeated, not allowed.

1. When <situation>, <what happens>.

## Decisions

What was decided and why, including options that were rejected and might be raised again. Cover modules and their interfaces, data and schema changes, and contracts with other systems.

## Testing

The agreed seams, and existing tests to model new ones on.

## Out of scope

What this deliberately does not do.

## Assumptions

Small things taken as true without being confirmed.
```

Describe modules and interfaces by name instead of file path or code, which go stale. The exception is a snippet from a prototype that states a decision better than prose, such as a state machine or a schema. Trim it to the part that carries the decision.
