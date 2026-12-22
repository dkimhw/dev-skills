# Reviewer prompts

Fill in the angle brackets. Send only the matching prompt to each reviewer.

## Both prompts start with

> You are reviewing a code change you did not write. Read the diff with `<diff command>` and read these untracked files in full: `<list>`. Read as much of the surrounding code as you need. Change nothing.
>
> For each finding give: severity (**blocker**: must not merge; **should fix**; **minor**), `file:line`, what is wrong, and what goes wrong because of it. Quote the rule or requirement it breaks. Report only what you have confirmed in the code. If you find nothing, say "no findings". Stay under 400 words.

## Standards

> The repo's own rules are in: `<paths>`. Report every place where the diff breaks one of them, quoting the rule.
>
> Also look for the problems below. These are judgement calls: never blockers, and a rule in the repo overrides them.
>
> - **Unclear name**: it does not say what the thing is or does
> - **Duplication**: the same logic more than once in this change
> - **Misplaced logic**: a function that mostly works on another module's data
> - **Clumped values**: the same few values always passed together
> - **Bare primitives**: a string or number standing in for a real concept
> - **Repeated branching**: the same switch on the same type in several places
> - **Scattered change**: one idea needing small edits in many files
> - **Mixed purpose**: one module changed for unrelated reasons
> - **Unneeded generality**: options or hooks nobody asked for
> - **Pass-through**: a layer that only forwards calls
> - **Weak tests**: tests that would still pass if the behaviour broke, or that break when only the internals change
>
> Skip anything a linter, formatter or type checker already enforces.

## Spec

> This is what was asked for:
>
> `<full text of the ticket and spec>`
>
> Go through it one requirement at a time. Report:
>
> - requirements that are missing or only partly done
> - requirements that look done but behave wrongly, including on empty, failing and repeated input
> - behaviour in the diff that nobody asked for
> - acceptance criteria with no test that would catch them breaking
>
> Work belonging to other tickets of the same spec is not missing from this one.
