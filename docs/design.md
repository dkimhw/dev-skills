# Dev skills: design

Status: agreed 2026-12-22. Steps 1 to 3 are built; step 4 is not. Terms are defined in [CONTEXT.md](../CONTEXT.md).

A self-contained plugin, `dev`, that takes work from idea to a reviewed draft pull request. Claude Code or Codex can drive, and each can call the other as a reviewer.

## Flow

```
ideate -> spec -> [cross-review] -> tickets -> implement or ralph -> [cross-review] -> draft PR -> you merge
                                                    ^
             factory runs everything from "spec" on, for a labelled issue
```

## Skills

| Skill | Does | Based on | Started by |
|---|---|---|---|
| `start` | Suggests the next step | ask-matt, egm | You |
| `setup` | Writes per-repo config, checks tools and sandbox | setup-matt-pocock-skills | You |
| `ideate` | Interview; updates glossary and ADRs | grill-with-docs, grilling, domain-modeling | You |
| `research` | Answers a question from primary sources | research | Either |
| `prototype` | Throwaway code to settle a design question | prototype | Either |
| `code-design` | Deep-module design; compares several designs | codebase-design | Either |
| `spec` | Turns the conversation into a spec | to-spec | Either |
| `tickets` | Cuts a spec into tickets with blocking links | to-tickets | Either |
| `implement` | Pre-flight, then builds one ticket | implement | Either |
| `tdd` | Red-green reference | tdd | Either |
| `code-review` | Standards and Spec review of a diff | code-review | Either |
| `cross-review` | Review of a spec or diff by another model | egm-review, new | Either |
| `diagnose` | Reproduce-first debugging loop | diagnosing-bugs | Either |
| `worktree` | Create, reuse, list and clean worktrees | new | Either |
| `ralph` | Unattended loop over a spec's tickets | new | You |
| `factory` | Labelled issue to draft PR | new | You |

"You" means no agent can start it. `ralph` and `factory` launch unattended agents, so an agent may only suggest the command.

## Per-repo config

Reuses `docs/agents/issue-tracker.md`, `triage-labels.md` and `domain.md` from mattpocock-skills. GitHub is the primary tracker; local Markdown files are supported. Adds:

- `docs/agents/reviewers.md`: available providers, cross-model pairs, and consent to send code to a second provider.
- `docs/agents/factory.json`: check commands, limits, the worktree setup hook, the command that adds a package, and folders in the home folder that checks may read. `ralph` reads it from the base branch, so a run cannot change its own rules.

## implement and pre-flight

1. Check the ticket is clear, unblocked, and that the repo's checks pass before any change.
2. Choose a route:
   - **Build now**: one behaviour that fits in one fresh context.
   - **Split**: several independently testable behaviours, or a migration plus UI. Propose tickets for approval, then suggest `ralph`.
   - **Send back**: a design decision is missing. Name it and suggest `ideate` or `spec`.
3. Warn when the diff is likely to exceed about 1,000 lines.
4. Build with `tdd`, then run `code-review`, then commit.

## Reviews

- `code-review` runs on every ticket. `cross-review` runs on the spec before tickets are cut, and on the full diff before the PR is marked reviewed.
- Reviewers are goldfish. They get the spec or diff and the repo, never the conversation or the author's reasoning.
- A spec gets three in parallel: **comprehension** (paraphrases it), **codebase fit** (checks claims against code), **readiness** (could someone build it without deciding anything?).
- Cross-provider if a second provider is installed, logged in and consented to; otherwise cross-model. The report always names the model used.
- Cross-provider uses the other CLI's default model. Cross-model uses the pair in `reviewers.md`.
- Each finding ends as **fixed**, **rejected** with evidence, or **escalated**. You settle disputed blockers.
- At most 3 rounds. Settled findings stay closed. A reviewer that fails is retried once, then reported as **not run**, never as "no findings".

## worktree

- Location: `../<repo>-worktrees/<issue>-<slug>`. Every skill goes through this script.
- An existing worktree for the same issue is reused.
- A per-repo hook installs dependencies and copies env files.
- `clean` lists worktrees that are clean and merged, and asks before removing them. It never touches others.

## ralph

One spec, one branch, one draft PR, one commit per ticket, one ticket at a time.

Each iteration, the script:
1. picks the next unblocked ticket;
2. starts a fresh sandboxed agent in the worktree;
3. runs the repo's checks itself;
4. starts a fresh agent for `code-review`, and returns findings to a builder;
5. commits and records progress.

At the end it runs `cross-review`, pushes, and opens or updates the draft PR. It never merges. Tickets close when the PR merges.

Fixes for cross-review and CI findings do not count towards the total. They have their own limits: 2 rounds each, with 3 attempts per round.

A disputed blocker marks the ticket `ready-for-human`; the loop moves to the next unblocked ticket.

| Limit | Default |
|---|---|
| Failed attempts per ticket | 3 |
| CI fix rounds | 2 |
| No output | 10 minutes |
| One iteration | 60 minutes |
| Total iterations | 2 x tickets, and at least 3 |

**Containment.** Agents run in the CLI's OS sandbox with no network, no GitHub credentials and no view of the home folder. The repo's checks and package installs run agent-written or third-party code, so the script contains those too, with `bwrap`. Only installs and the worktree setup get network access. Installs cannot see `.env` files; the setup can read the main checkout, because it may have to copy them. `ralph` refuses to start if a sandbox check fails. Bypassing needs an explicit flag intended for disposable machines.

**Files only a person may change.** A ticket that touches `.github/`, `docs/agents/` or `.gitmodules` is handed over, because those could run code with the repo's secrets or change the rules of the run.

**What is not covered.** Agents can read ignored files in the worktree, such as a `.env` that the setup hook copied, and could copy their contents elsewhere, so put only development values there. Once the branch is pushed, CI runs its code with whatever secrets CI gives pull requests.

## factory

`factory run` makes one pass; `factory watch` keeps polling. Runs on your machine, one issue at a time by default, two at most.

| Label | Meaning | Applied by |
|---|---|---|
| `ready-for-spec` (new) | Draft a spec for this issue | You |
| `needs-approval` (new) | Spec and ticket breakdown are ready to read | Factory |
| `ready-for-agent` | Approved; build it | You |
| `ready-for-human` | Stopped; a comment says what was tried | Factory |

- **Gates:** you approve the spec together with its ticket breakdown, and you merge the PR.
- **Bugs** skip the spec but need a failing test that reproduces them: reproduce, diagnose, confirm it is a bug, test, fix.
- **Holdout scenarios** are written by a goldfish after approval and stored outside the worktree. A different goldfish runs them at the end. The builder is told which behaviour failed, not the scenario. This discourages gaming but is not airtight on one machine.
- **Trust:** acts only on issues you labelled, ignores comments from people without write access, and stops if the issue was edited by someone else after you labelled it.
- **The factory never applies `ready-for-spec`, or `ready-for-agent` to a parent issue.** It shares your GitHub login, so its labels would look like your approval.

## Implementation choices

- One `skills/` folder with a manifest each for Claude Code and Codex.
- Scripts in Python 3, standard library only.
- Each skill stays short; detail goes in files read only when needed.

## Testing

- Scripts: automated tests using fake `claude`, `codex` and `gh` commands.
- Review skills: specs and diffs with planted problems, scored on how many are caught and how many false alarms are raised.
- The loop: `evals/ralph/run.py` runs `ralph` for real on a synthetic project whose tickets include a missing decision, a new package and a protected folder, interrupts it once, and scores the branch with tests the agents never saw. With `--github <owner>/<name>` it creates a private repository and also scores the pull request, the labels and CI.
- End to end: one real `rumbo` ticket before `factory watch` is used.

## Build order

1. Core skills and `worktree`
2. `cross-review`
3. `ralph`
4. `factory`: first for approved issues, then drafting specs

## Known problems and things to verify

- **Codex's sandbox fails on a fresh Ubuntu 24.04**, and every shell command in a non-interactive run fails with it (`bwrap: loopback: Failed RTM_NEWADDR`). Ubuntu denies all capabilities inside unprivileged user namespaces. Fixed here on 2026-12-22 with `skills/setup/scripts/ubuntu_sandbox.sh`. Where it is not fixed, a Codex reviewer sees only the diff, and the report says so. By default both CLIs let commands read the home folder; `containment.py` closes that for unattended agents, Codex reviewers and the sandbox check.
- **Claude Code's sandbox does not work with the profile that fixes Codex's.** It creates a second namespace inside the first, which Ubuntu's strict profile blocks. Claude Code's docs give a looser profile for `bwrap`. `ubuntu_sandbox.sh claude` installs that one, and the owner chose it for this machine on 2026-12-22. It lets any program get around Ubuntu's restriction through `bwrap`. `ralph` picks the first CLI whose sandbox passes.
- **No network in the sandbox** means checks that need one, or a database outside the worktree, fail under `ralph`. New packages are installed by the script between iterations with the repo's own command, or the ticket goes to `ready-for-human`.
- **Built-in worktree commands**: Claude Code's are redirected to our location by a hook in the plugin. Codex's CLI has no documented setting for it, so start Codex inside a worktree made by our script.
- **Worktrees sit outside the session's folder**, so either CLI may refuse to edit them until given access. Unattended runs must start the agent inside the worktree.

## Not included

`triage`, `wayfinder`, `teach`, `wizard`, `handoff`, `retro`, the writing skills, parallel tickets within a spec, hosted runs, and automatic merging.
