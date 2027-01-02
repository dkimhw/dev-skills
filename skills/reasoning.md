# Reasoning effort

Use Medium for well-defined work. Use High when a decision spans several constraints, the cause of a failure is unclear, or a mistake could expose data or break compatibility. Choose per task. There is no target percentage.

| Default | Skills |
| --- | --- |
| Medium | start, setup, ideate, prototype, worktree |
| Medium with escalation | implement and tdd on routine changes, tickets when decomposing an existing spec |
| High | research, spec, code-design, diagnose, code-review, cross-review, tickets when defining scope from a vague request |
| Per phase | ralph, factory |

## Interactive sessions

Respect the user's setting. Apply these defaults when choosing effort for a fresh agent. If the host controls effort, recommend a change when warranted and continue without claiming the setting changed.

Before implementing **or writing tests**, check for any of the following. Choose High if any apply or the risk is unclear. Keep that effort through nested work.

- Authentication, authorization, tenant isolation, row-level security or other security boundaries
- Database schema design, migrations, transactions, concurrency or idempotency
- Architectural decisions or changes spanning modules or services
- Two failed debugging attempts

Reserve Neon XHigh for manual use when High has stalled after two or more debugging attempts, on a subtle concurrency or transaction bug, or on a high-stakes architecture or security decision. No skill selects XHigh automatically. For interactive sessions mixing planning and routine execution, the user can also choose Orchestrator (Neon) in Antigravity.

## Ralph and Factory

| Phase | Codex and Claude | Neon |
| --- | --- | --- |
| Pre-flight, comment triage, acceptance test execution | Medium | Medium |
| Drafting and revising specs with tickets, designing acceptance scenarios | High | High |
| Routine implementation, bug reproduction and test fixes | Medium | Medium |
| Risky implementation or third and later attempts | High | High |
| Independent reviews, including bug confirmation and cross-review | High | High |
| Cleaning up PR notes | Medium | Low |

Worktree setup, checks, Git and publishing run directly without a model. Codex and Claude receive `--effort`. Codex must confirm the effort in its settings. Antigravity receives a Neon model ID for each phase. When the [Astra and Neon reviewer pair](cross-review/SKILL.md) is configured and the repository consents, each reviews the other's work at High. Existing quota fallback settings still apply.

Ralph and Factory check the ticket title, body, labels and trusted comments for [risk terms](setup/scripts/reasoning.py) before implementation and bug reproduction. This keyword check can miss context or escalate a passing mention. Put risks in the affected ticket. Use the `high-risk` label when the risk is apparent only in code or the parent spec. Attempts count across resumes. Each new ticket starts fresh.

Use `ralph.py run --effort` or `factory.py queue --effort` to override the builder default. Independent reviews stay High. For Neon, Medium is a floor that still allows escalation and High keeps all builder calls at High. An explicit `gemini-4-neon-medium` or `gemini-4-neon-high` has the same effect. Omit both options to allow Low for PR notes.

## Measuring rework

Use `ralph.py status <spec>` for builds from either runner. Compare attempts and cross-review findings by author model. The saved run records include the attempt number, model and effort. A new process for the same attempt can reflect a CLI failure. Compare completed attempts, and count mixed-model branches separately when comparing findings. Factory also records spec review rounds under `draft_reviews` in its issue state. Exclude incomplete reviews from comparisons.
