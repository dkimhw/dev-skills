# Troubleshooting Antigravity login

The login check and the review run `agy` with the same cleaned environment. They keep the session’s D-Bus and SSH connection variables so that `agy` can find its login. If the review says Antigravity is unavailable, run `agy login --status` in the session that started it. For Factory’s nightly run, check the session where you enabled the schedule. The schedule records only whether that session used SSH. The user service manager supplies the desktop environment.

If the interactive status succeeds, reproduce the cleaned login check from the dev-skills root before changing the schedule.

```sh
PYTHONPATH=skills/cross-review/scripts python3 -c 'import cross_review; print(cross_review.logged_in("agy"))'
```

If this prints `False`, check whether the session has access to its desktop keyring or runs over SSH. Once the cleaned status succeeds, the nightly schedule may need turning on again to pick up that session. **Only the user turns it on**: a successful login check is not a request. Tell them what a run does and that it spends plan or API credit each night, and run `daily on` only when they then ask for it.

`daily on` rewrites the schedule and keeps no options from the old one. Before running it, read the `dev-factory-*.service` file in `~/.config/systemd/user` (or `$XDG_CONFIG_HOME/systemd/user`) whose `WorkingDirectory` is this clone. Pass the `--builder`, `--model` and `--base` values from its `ExecStart` again, leaving out any it does not have. Set the same variables as its `Environment` lines, except `PATH` and `DEV_FACTORY_SSH`, which come from the current session. For that command only, unset any of the following missing from the old unit so the new schedule does not inherit them by accident.

- `CLAUDE_CONFIG_DIR`, `CODEX_HOME`, `GH_CONFIG_DIR`, `XDG_CONFIG_HOME`
- `DEV_FACTORY_SCRATCH`, `DEV_FACTORY_SCRATCH_MIB`, `DEV_FACTORY_MEMORY_MIB`

Leave old SSH connection details out. Change an option only if the user asks.
