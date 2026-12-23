# Review evals

Do the reviewers find problems we know are there, and stay quiet when there are none?

```sh
python3 evals/reviews/run.py --save
```

This calls paid models through your `claude` and `codex` logins, so it is not part of the normal tests.

Each case has the code `before` a change, the code `after` it (for diffs), the `spec.md`, and `case.json` with the planted problems and a pattern that recognises each one in a finding. The `clean` cases have none. All of it is made up for this purpose.
