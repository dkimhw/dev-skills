Review this code change before it is merged.

Look for, in this order:

1. Behaviour that is wrong: follow the changed code through empty, repeated, failing, concurrent and boundary cases, and through its callers.
2. Anything the spec asks for that is missing, partly done or done differently.
3. Security problems and data loss.
4. Tests that would still pass if the behaviour broke.
5. Behaviour nobody asked for.

Leave out style, naming and anything a linter would catch.

Put a two or three sentence account of what the change does in `summary`.
