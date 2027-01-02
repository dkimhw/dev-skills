---
name: ideate
description: Settle an idea by interview, updating the project's glossary and decision records along the way.
disable-model-invocation: true
---

# Ideate

Use Medium by default under the [reasoning effort policy](../reasoning.md).

Interview the user until you both hold the same picture of what to build and why. The output is shared understanding, plus a sharper `CONTEXT.md` and any decision records worth keeping. Nothing gets built here.

Before the first question, read `CONTEXT.md`, `docs/adr/` and the code the idea touches.

## The interview

Treat the idea as a **design tree**: each decision opens others that depend on it. The **frontier** is every open decision whose prerequisites are settled, so it can be asked now without guessing at another answer.

Work in rounds:

1. Ask the whole frontier at once. Number the questions, and give a recommendation and the reason for it with each:

   ```
   **1. <Short title>**: <the question, with options if there are any>
   Recommended: <answer, and why>
   ```

2. Wait for the answers.
3. Record what was settled (see below), work out the new frontier, and go again.

A question that depends on another one still open belongs in a later round.

**Facts are yours to find; decisions are theirs to make.** If the code, the docs or a command can answer it, look it up, using a subagent when the search is wide. If it needs reading outside the repo, use `dev:research`. If it can only be settled by trying it, propose `dev:prototype`. While a lookup runs, ask the questions that don't depend on it.

**Push on the answers.** Test them with concrete awkward cases: what happens on the second click, with zero items, when two people do it at once. When what the user says disagrees with the code, say so and ask which is right. When a word is vague or already means something else in `CONTEXT.md`, propose one precise term.

## Recording as you go

**Terms.** When a term settles, update `CONTEXT.md` straight away in the format of [CONTEXT-FORMAT.md](CONTEXT-FORMAT.md). It is a glossary only: what things are, with no plans or implementation.

**Decisions.** Offer a decision record only when all three hold: it is hard to reverse, a future reader would be surprised by it, and there was a real alternative. Most decisions fail this test. Use [ADR-FORMAT.md](ADR-FORMAT.md).

Create either file only when there is something to put in it.

## Finishing

The interview is over when the frontier is empty. Go back over the tree for anything you assumed without asking, and ask it.

Then summarise the design in a few lines and ask the user to confirm it. Once they do, suggest one next step:

- fits in one sitting: `dev:implement`
- bigger than that: `dev:spec`, then `dev:tickets`, in this same session so the reasoning is still at hand

Start building only after they confirm.
