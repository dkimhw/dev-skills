# Dev Skills

A set of software engineering skills that take work from idea to reviewed code, usable from more than one coding agent.

## Language

### Roles

**Elephant**:
An agent session that holds the full conversation and project context, and drafts or builds from it.

**Goldfish**:
A reviewer that starts with a fresh context and never sees the conversation that produced the work under review.
_Avoid_: Critic, judge

**Provider**:
The company whose models an agent runs on, such as Anthropic or OpenAI.
_Avoid_: Vendor

### Review

**Cross-review**:
A goldfish review, of a spec or a diff, done by a different model from the one that produced it.

**Cross-model review**:
A cross-review by a different model from the same provider.

**Cross-provider review**:
A cross-review by a model from a different provider. Only possible where more than one provider is available.

### Building

**Ralph loop**:
A repeated run in which every iteration is a fresh agent that completes one ticket, with all progress carried in files, git and the tracker rather than in any agent's context.
_Avoid_: Using "loop" for a single session that re-prompts itself

**Iteration**:
One fresh agent's attempt at one ticket inside a Ralph loop.

**Pre-flight**:
The check made before building that sends a ticket to one of three routes: build now, split, or send back.

**Factory**:
The dispatcher that takes a labelled issue to a draft pull request by running the other skills in order. It has no building or reviewing ability of its own.
_Avoid_: Pipeline, dark factory

**Gate**:
A point where the factory stops until a human acts. There are two: approving the spec and merging the pull request.

**Workflow gate**:
Something that has to hold before work on an issue moves on, such as its checks, a review, approval or CI. Most need no human, unlike a gate of the factory.

**Evidence**:
A saved result of a workflow gate together with the exact files it was obtained on. What an agent remembers is not evidence.

### Work

**Spec**:
The agreed description of what to build and how it will be tested, before it is cut into tickets.
_Avoid_: Design doc, PRD

**Ticket**:
A slice of a spec that is testable on its own and fits in one iteration.
_Avoid_: Task, story

**Holdout scenario**:
An acceptance check written from an approved spec by a goldfish and withheld from the agent that builds it.

### Scheduled work

**Daily run**:
One scheduled, unattended factory run that does as much eligible work as the review cap allows, then writes the morning report.

**Review cap**:
The most factory pull requests that may wait for review at once. At the cap, the daily run starts nothing that would add another.
_Avoid_: Quota, limit (which means a provider's usage limit)

**Morning report**:
What the daily run leaves for the user: what to review, what to answer, what comes next and what is left over.
