# Dev skills: design

Status: agreed 2026-12-22. Steps 1 to 3 are built; step 4 is not. Terms are defined in [CONTEXT.md](../CONTEXT.md).

A self-contained plugin, `dev`, that takes work from idea to a reviewed draft pull request. Claude Code, Codex and Antigravity CLI can load the skills. Ralph and Factory can use Claude Code, Codex or Gemini Neon High through `agy` for unattended builds.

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
- If the other provider has reached its usage limit, the author's own provider reviews: cross-model, or a fresh agent of the same provider if `reviewers.md` names no other model. The report calls that a same-provider review, because it may be the same model, so it is weaker than a cross-review.
- `ralph` and `factory` move to the other CLI when the builder's plan is used up, only with the repo's consent to a second provider and never when `--builder` names one. `factory` does so only until the branch has work on it.
- At most 3 rounds. Settled findings stay closed. A reviewer that fails is retried once, then reported as **not run**, never as "no findings".

## Resuming

What a session remembers about passed gates is not evidence. `skills/ralph/scripts/gates.py` keeps the results of checks and reviews in the clone's git folder, in `dev-gates/<issue>.json`; the cross-review keeps its own in its ledger. Ralph and interactive sessions write the same records, so either can take up the other's work.

- **Tied to content.** A result names git's tree id of the files it was obtained on, so committing reviewed work keeps it and any edit ends it. A review also names the commit its diff began at, and several reviews can cover a branch together. A review of uncommitted work begins at the last commit unless it says otherwise, so it vouches for no earlier one. Another review of the same files adds its findings to those already there.
- **Tied to the repository.** Once `origin` is another repository, what was saved before proves nothing. The old file is set aside with the next write.
- **Tied to the checks that are asked for.** A pass counts only if it included every check that `factory.json` lists on the branch the work goes into, and was run for that branch. Of the same commands on the same files the last answer counts, also if that is `unavailable`.
- **Tied to the issue.** A review was held against the issue's text, so rewording the issue ends it, and a review for another issue does not count. After a ticket is added, an interactive review of only the latest work is not enough, because the rest was not held against that ticket. With `--issue`, the cross-review reads that text itself and gives it to the reviewer. Status, blockers and comments are not part of that text, also where a local file holds them. A review saved without that text is pending.
- **The base branch.** When it moves, the checks have to run again with it merged in; running them without it proves nothing about it, also if the merge changes no file. Uncommitted work is checked, reviewed and committed first. Reviews of the branch's own changes stay valid, also across a merge that git makes without conflicts.
- **Asked again each time.** Holds, approval, the pull request, CI and GitHub reviews are read from GitHub on every resume. That also goes for a spec in local files whose repo is on GitHub. If it does not answer they are `unavailable`, never passed. What it did answer still counts, so a hold stays a hold when the pull request cannot be read. Work that does not need it, up to a local commit, can go on. A request for changes belongs to the commit it was made on; after that, the reviewer has to look again.
- **Checks that change files** prove nothing about the files they began with, so that is saved as `unavailable`. Ralph puts the files back before the next check, so a later failure on what will be committed still goes to the builder. If all others pass it goes on, and lists the unproven checks for the user.
- **Ralph obeys the same record.** It stops before the next ticket, and before it pushes, once the spec is on hold or an approval that was seen is gone. What saved reviews still have against the finished branch is listed for the user, and keeps the run from counting as finished without problems.
- **A partial merge.** If Ralph's draft is merged while tickets are left, the work is not finished, and that pull request is not the one of the branch that continues it.
- **A lost record is not an approval.** Without the label, the user's own request counts only while nothing was ever saved about the issue. `dev-gates-known/` tells which issues had a record. If that record is missing or damaged, approval is pending and Ralph stops, until the issue is labelled again or the user's answer is saved with `gates.py authorize`.
- **Findings on committed code stay** until they are settled, also if a later review of the whole branch does not repeat them. One that was fixed before the commit ends with the next review.
- **A cross-review that nobody answered** is saved next to the rounds, and takes none of them back. So it can be told from one that was never asked for.
- **Five results:** passed, failed, pending, skipped (only the user can decide that, or the repo needs none) and unavailable. Everything but passed and skipped keeps the work from being merged.
- It is a record, not a lock. A session could save a review that never happened. It guards against forgetting, not against lying.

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

At the end it merges in the base branch if that has moved, runs `cross-review`, pushes, and opens or updates the draft PR. It never merges the PR. Tickets close when the PR merges.

**When the base branch moves.** It is merged in, never rebased, so nothing is force-pushed. The merge is first committed as git makes it, conflict markers included, and a builder works from there. That way its reviewers see only the resolution, not everything that came from the base branch. The commit is then replaced by the finished merge; an unfinished one is never pushed, and is undone if nobody can resolve it. A merge without conflicts only has to pass the checks. While waiting for CI this is repeated if GitHub reports a conflict, up to 3 times per run. Such a late merge is not cross-reviewed again, and the PR says so. A PR that starts to conflict after the run has ended is not noticed until the next run.

Fixes for cross-review and CI findings do not count towards the total. They have their own limits: 2 rounds each, with 3 attempts per round.

A disputed blocker marks the ticket `ready-for-human`; the loop moves to the next unblocked ticket.

| Limit | Default |
|---|---|
| Failed attempts per ticket | 3 |
| CI fix rounds | 2 |
| No output | 10 minutes |
| One iteration | 60 minutes |
| Total iterations | 2 x tickets, and at least 3 |

**Ending with ralph.** Each agent, check and review runs under `skills/setup/scripts/guard.py`, which stops it and everything it started when the program that asked for it is gone, however that ended. They also hold the run's lock, so after a `kill -9` a new run cannot start until the last of them is gone. What closed the lock file is still found, by a variable in its environment.

**Containment.** Agents run in the CLI's OS sandbox with no network, no GitHub credentials and no view of the home folder. The repo's checks and package installs run agent-written or third-party code, so the script contains those too, with `bwrap`. Only installs and the worktree setup get network access. Installs cannot see `.env` files; the setup can read the main checkout, because it may have to copy them. `ralph` refuses to start if a sandbox check fails. Bypassing needs an explicit flag intended for disposable machines.

**Gemini as the builder.** Antigravity's permission rules are not an OS sandbox with the limits above, so `--builder agy` gives the model no tools. Each turn is a new process in an empty folder that answers with one shell command or the final result, and the script runs the command with the same `bwrap` rules as the checks. In the factory's acceptance copy, which has no `.git`, one that appears later is neither followed nor mounted, because an agent made it. Read-only work, such as reviews and drafts, uses the cross-reviewer's file readers on a temporary copy. It is never chosen or switched to unless named, and does not start without its Codex cross-reviewer.

**Files only a person may change.** A ticket that touches `.github/`, `docs/agents/` or `.gitmodules` is handed over, because those could run code with the repo's secrets or change the rules of the run.

**What is not covered.** Agents can read ignored files in the worktree, such as a `.env` that the setup hook copied, and could copy their contents elsewhere, so put only development values there. Once the branch is pushed, CI runs its code with whatever secrets CI gives pull requests.

## factory

`factory run` makes one pass over the labelled issues, one at a time, on your machine. `factory watch` keeps polling for work. It handles one issue by default or two with `--workers 2`. One scheduler holds the repository lock and starts a separate process per issue. A worker checks eligibility again before acting. Each spec still has one branch, one ticket at a time and one draft pull request.

It is a dispatcher. It runs `ralph` in its own process, with a few parts replaced: where tickets are read from, what happens before a bug is fixed, and what is tried at the end.

| Label | Meaning | Applied by |
|---|---|---|
| `ready-for-spec` (new) | Draft a spec for this issue | You |
| `needs-approval` (new) | Spec and ticket breakdown are ready to read | Factory |
| `ready-for-agent` | Approved; build it | You |
| `ready-for-human` | Stopped; a comment says what was tried | Factory |

- **Gates:** you approve the spec together with its ticket breakdown, and you merge the PR.
- **An approved issue without tickets** gets a pre-flight by a fresh agent: build it as one ticket, draft a spec because it is too big, or send it back with a question.
- **Drafts** are posted as one comment, with the open decisions and a recommendation for each. Approving accepts the recommendations. The spec then replaces the issue's text, with the original below it. What is built is what the factory wrote, so an edited draft is not built; a comment gets a revised one.
- **Bugs** skip the spec but need a failing test that reproduces them: reproduce, confirm it is a bug, find the cause, fix. The script runs the test itself, twice, before a fix is started, and puts it back as it was confirmed before it checks the fix. If the fix touches tests, fixtures or test configuration, the script also takes the fix out again and checks that the test still fails.
- **Holdout scenarios** are written by a goldfish after approval, from the approved text and the base branch, and stored in `~/.local/state/dev-factory/`. A different goldfish runs them at the end in a throwaway copy, and once more if the cross-review changed something. The builder is told which behaviour failed, not the scenario, and gets 2 rounds to correct it. Bugs have none: their reproducing test does that job.
- **How well they are hidden.** The home folder is closed to the builder and to the checks, and the factory refuses to start if `sandbox.readable` opens that folder. But everything runs as one user on one machine: a hole in the sandbox, or `--dangerously-skip-sandbox`, would show them, and while they are tried the copy is in the temporary folder. The behaviour's name is also a hint. They discourage building for the test; they do not prove that it did not happen.
- **Trust:** acts only on issues you labelled, ignores comments from people without write access, and stops if the issue or one of its tickets was edited by someone else after you labelled it. "You" is the owner of the repo, who is also the only one who can run the factory there, or in an organization's repo whoever runs it. The text and its history are read in one request, each time they are used and again before anything is pushed. Text that GitHub does not show, such as an HTML comment, is removed before an agent reads it. Removing `ready-for-agent` stops the work.
- **Trouble outside the issue**, such as a usage limit, pauses it. The next pass continues, and hands it over if it ends the same way. In watch mode temporary network failures, service outages and provider limits get progressively longer waits between retries. Repeated permanent refusals still go to a person. A `daily` run also acts on review comments on the pull requests the factory opened, from people with write access only, under the same approval as building, without trying the acceptance scenarios or the cross-review again. A `daily` run ends on a temporary failure and the next one retries it; the same other failure on two issues in a row ends the run too.
- **One builder per build.** `factory builder` changes who `watch` has build new work, in a file that each worker reads when it starts something. A build records its builder and model and keeps them, because cross-review takes one author for the whole diff. If that builder is out of usage, the build pauses rather than moving to the other.
- **Temporary files** use the system default unless the operator sets `DEV_FACTORY_SCRATCH`. Each job then gets a separate directory. The watcher owns cleanup so it can remove files even if a worker dies. Each check mounts its own subdirectory at `/tmp`. Builder and acceptance agents also get individual writable directories. The setting does not hide files that the sandbox could already read. A standalone `ralph run` uses the same setting and code.
- **Test databases in interactive work** come from `skills/tdd/scripts/test_database.py`, which puts only the database in that folder and leaves `TMPDIR` alone. Moving `TMPDIR` as well would change what nested sandboxes can reach. The server listens on loopback with a random password, because sandboxes may refuse Unix sockets and their paths must be short. A process belongs to a server if its working directory is that server's data folder, so an old process number never stops something else. If that cannot be read for a PostgreSQL process of the same user, the files are kept. Startup and cleanup work on the folder the run opened, not on its path, and `remove` only takes a folder whose lock file names it, by file system and number, and whose path has no links in it. Each data folder also gets an extended attribute where the file system allows it. Together with the files that only the top of a cluster has, that shows a data folder of another run that was moved in, and then nothing is removed.
- **One machine.** A lock keeps two factories in one repo apart. An issue that a factory on another machine has commented on is left alone unless you say `--take-over`.
- **The factory never applies `ready-for-spec`, or `ready-for-agent` to a parent issue.** It shares your GitHub login, so its labels would look like your approval.

## Implementation choices

- One `skills/` folder with a manifest each for Claude Code, Codex and Antigravity CLI.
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
- **Codex's no-network Linux seccomp filter breaks Node child-process pipes.** With `permissions.dev.network.enabled=false`, Codex's Linux seccomp filter returns `EPERM` on `getsockopt`, `getsockname`, `send` and `shutdown` for `AF_UNIX` `socketpair`s, which Node/libuv uses for `child_process` piped stdio (silently dropping child output on `spawn` and failing `spawnSync` with `EPERM`). On Linux, `containment.py` instead enables Codex's `network_proxy` with an empty domain allowlist (`domains={}`) and `allow_local_binding=false`, keeping `bwrap`'s isolated network namespace and blocking external domains, host localhost and host Unix sockets while allowing connected `AF_UNIX` `socketpair`s. `sandbox_check.py` verifies both direct and proxy-routed network blocks before any run starts.
- **Claude Code's sandbox does not work with the profile that fixes Codex's.** It creates a second namespace inside the first, which Ubuntu's strict profile blocks. Claude Code's docs give a looser profile for `bwrap`. `ubuntu_sandbox.sh claude` installs that one, and the owner chose it for this machine on 2026-12-22. It lets any program get around Ubuntu's restriction through `bwrap`. `ralph` picks the first CLI whose sandbox passes.
- **Claude Code's sandbox leaves empty files behind when it is killed.** While a command runs, it puts an empty, read-only file at paths such as `.bashrc` and `.gitmodules`. `ralph` removes the ones that were not there before a Claude builder started, because it would otherwise blame the builder for them.
- **No network in the sandbox** means checks that need one, or a database outside the worktree, fail under `ralph`. New packages are installed by the script between iterations with the repo's own command, or the ticket goes to `ready-for-human`.
- **Built-in worktree commands**: Claude Code's are redirected to our location by a hook in the plugin. Codex's CLI has no documented setting for it, so start Codex inside a worktree made by our script.
- **Worktrees sit outside the session's folder**, so either CLI may refuse to edit them until given access. Unattended runs must start the agent inside the worktree.

## Not included

`triage`, `wayfinder`, `teach`, `wizard`, `handoff`, `retro`, the writing skills, parallel tickets within a spec, hosted runs, and automatic merging.
