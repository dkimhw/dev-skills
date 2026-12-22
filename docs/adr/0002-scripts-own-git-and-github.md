# Scripts, not agents, own git and GitHub in unattended runs

In Ralph and factory runs, the outer script makes commits, pushes, changes labels and opens pull requests. The agent only edits files and runs checks inside a sandboxed worktree. Agents read issue text that others may have written, so they must not hold credentials. It also keeps limits and stop conditions in code, where a model cannot talk its way past them. The cost is that agents must report results in a fixed schema for the script to act on.
