---
name: cross-review
description: Have a spec or a finished diff reviewed by a different model, from another provider where the repo allows it, then settle every finding. Use before cutting a spec into tickets, before a branch becomes a pull request, or when the user wants a second opinion from another model.
---

# Cross-review

A different model has different blind spots. It gets the spec or diff and the repo, and nothing about how the work came about.

`dev:code-review` runs on every ticket. This runs less often: on a spec before it becomes tickets, and on a whole branch before its PR.

The script is `scripts/cross_review.py` in this skill's folder. It picks the reviewer from `docs/agents/reviewers.md`, runs it read-only, and keeps count of rounds and findings. Other providers are used only with the consent recorded in that file; if the user wants to change that, they decide and the file is edited, for this repo only. It takes effect once it is on the base branch, so that a branch cannot grant itself permission.

### Pairing Antigravity and Codex

For Codex-authored specs and diffs, a user can choose Google Antigravity in place of Claude. Install the [Antigravity CLI](https://antigravity.google/docs/getting-started/?tab=cli), run `agy login`, and choose a Gemini ID from `agy models`. Set it in the target clone, for example with `git config --local dev.antigravityReviewModel gemini-4-neon-high`.

For Neon-authored work, choose a Codex model with `git config --local dev.neonReviewModel gpt-6.3-astra`. The reviewer runs with high reasoning effort. If Codex cannot confirm the selected model and effort, report the review as `not run`.

These settings apply across linked worktrees. Both the checkout and the base must still permit cross-provider review. Builders and per-ticket reviews keep their existing settings. To remove either preference, use `git config --local --unset` followed by its key.

The Antigravity reviewer gets a temporary file-reading profile with no shell or web tools. Its read rules exclude existing paths outside the copy when the review starts. New files created beside the workspace during a review can fall outside those rules. Keep sensitive data out of shared temporary folders.

## 1. Run it

Commit the work first; the reviewer works in a temporary copy that holds only files in git, and `notes` lists the ones left out. This keeps a stray `.env` out of its way; it is not a wall, because a Codex reviewer can read other files on the machine if it goes looking. Write the spec's text to a temporary file if it lives on a tracker.

```sh
# a branch
python3 <this skill's folder>/scripts/cross_review.py diff --base <default branch> --spec <file> --author <cli> --author-model <model>

# a spec; use the same --subject every time
python3 <this skill's folder>/scripts/cross_review.py spec --spec <file> --subject spec-<id> --author <cli> --author-model <model>
```

- Use the CLI and model that wrote the work. For Antigravity Neon, use `--author agy --author-model gemini-4-neon-high` with the actual Neon model ID. For Codex use `--author codex` and its model ID. For Claude use `--author claude` and a short model name such as `opus`.
- Leave out `--spec` for a diff only if there is none.
- If the diff is over the size limit, leave out generated files with `--exclude <path>`.
- It can take several minutes. Run it in the background if you can, or allow up to 30 minutes.
- It needs network access and the CLI's login. From inside Codex, ask for approval to run it outside the sandbox.

Pass on nothing else. The script has no option for explaining your work to the reviewer, on purpose.

If the other provider has reached its usage limit, the script uses the author's own provider and says so in `notes`. Neon-authored work requires the configured Codex reviewer even on quota failure. Report any missing reviews.

If a review comes back `not run`, it was already tried twice. Report the reason. It is not the same as a review with no findings, so do not replace it with your own opinion.

## 2. Settle every finding

Check each finding against the code or spec before you act on it. Reviewers are sometimes wrong, and so are authors. Then:

| Outcome | When | Record |
|---|---|---|
| **fixed** | It is right | Make the change and run the checks. `settle F1 fixed --note "<what changed>"` |
| **rejected** | You can show it is wrong | `settle F1 rejected --note "<the evidence: a line, a test, the spec>"` |
| **escalated** | It needs a decision, or it is a blocker you disagree with | `settle F1 escalated --note "<the question>"`, then ask the user |

"Unlikely" and "out of scope" are not evidence; escalate those if you don't want to fix them. When the user decides an escalated finding, record it with `--user-decided`.

For a different subject than the branch, add the same `--subject` to `settle` and `status`.

**For a spec**, first show the user the `comprehension` summary and ask whether that is what they meant. Differences there matter more than any single finding. Most `readiness` findings are decisions, so they are the user's: ask them together, with a recommendation for each.

## 3. Go again, up to three rounds

If you fixed a blocker or a `should-fix`, run it again. The reviewer checks whether the fixes work; settled findings stay closed. Stop when a round brings nothing above `minor`, or when the script says three rounds are done.

## 4. Report

- Which model reviewed, and whether it was cross-provider or cross-model, with the reason if it was cross-model
- Anything under `notes`, such as a reviewer that could not read the repo
- Findings fixed; findings rejected, with the evidence
- Everything under `waiting`: what needs the user, or is still open after three rounds
- Reviews that were not run
