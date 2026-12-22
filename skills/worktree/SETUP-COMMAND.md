# The worktree setup command

A new worktree has only the files in git: no installed dependencies, no `.env`. The setup command fills that gap.

```json
{
  "worktree": {
    "setup": "cp \"$DEV_MAIN_WORKTREE/.env\" .env && pnpm install --frozen-lockfile"
  }
}
```

- It runs in a shell, in the new worktree.
- `DEV_MAIN_WORKTREE` is the repo's main folder, and `DEV_WORKTREE` is the new one.
- It runs once per worktree. If it fails, it runs again on the next `create`.
- The version committed on the worktree's branch is used first, then the one in the main folder.
- For several steps, put them in a script in the repo and call that.

In Claude Code, this hook replaces the built-in worktree behaviour, so `.worktreeinclude` and the `worktree.*` settings such as `baseRef` have no effect while the plugin is enabled. Copy files here instead.
