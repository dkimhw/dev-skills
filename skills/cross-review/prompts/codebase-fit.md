Check this spec against the code it will change.

Find every claim the spec makes about what exists or how it behaves now, stated or implied, and look at the code to see whether it is true. Look too for existing code that already does part of this, for conventions and decision records (`docs/adr/`) it contradicts, and for callers or stored data it would break.

Cite `path:line` as evidence for each finding.

In `summary`, list the claims you checked and what you found for each. If you could not read the code, say so there and report no findings.
