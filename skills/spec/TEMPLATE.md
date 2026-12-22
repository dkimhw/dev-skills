# Spec template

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
