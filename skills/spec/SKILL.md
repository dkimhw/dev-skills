---
name: spec
description: Write up a settled idea as a spec and publish it to the project's tracker. Use after an idea has been discussed and agreed, and it is too big to build in one sitting.
---

# Spec

Turn what has been agreed in this conversation into a spec someone could build from without having been here.

Read `docs/agents/issue-tracker.md` to learn where to publish. If it is missing, ask the user to run `setup` first.

## 1. Check it is settled

List the decisions the build depends on. If one is still open, name it and suggest `ideate`; do not fill the gap with a guess. Small gaps can go in the spec as a stated assumption.

Explore the code the work touches, if you haven't. Use the words in `CONTEXT.md` and respect `docs/adr/`.

## 2. Agree where it will be tested

A **seam** is a public interface where behaviour can be observed. Choose the fewest seams that cover the feature, prefer existing ones, and go as high as you can; one is ideal. Tell the user which you chose and wait for them to confirm, because every ticket's tests will be written there.

## 3. Write it

Use [TEMPLATE.md](TEMPLATE.md). Then reread it as someone who never saw this conversation, and fix whatever they could not follow or would have to decide for themselves.

## 4. Publish

Show the user the spec, and publish it when they agree. Give them the link, and suggest `dev:tickets` next, in this same session.

`ready-for-agent` means a person has approved the work for building. Add it only if the user tells you to.
