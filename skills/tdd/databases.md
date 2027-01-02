# Temporary test databases

Tests that need a throwaway PostgreSQL server get one from `scripts/test_database.py` in this skill's folder. Do not run `initdb` in `/tmp`: that is often in memory, and a cluster left there keeps taking it.

Choose a folder on disk once. It is the same setting, with the same rules, as for `ralph` and `factory`: an existing absolute path, outside Git repositories and `/run`.

```sh
mkdir -p "$HOME/.cache/factory-scratch"
export DEV_FACTORY_SCRATCH="$HOME/.cache/factory-scratch"
python3 <this skill's folder>/scripts/test_database.py run -- pnpm test path/to/file.test.ts
```

It needs Linux and PostgreSQL's server programs (`initdb`, `pg_ctl`). Without a usable folder it says why and the command does not run. A folder in memory gets a warning.

- Each run has its own server, in its own private `test-db-*` folder. Runs can share the chosen folder.
- The command finds the server through `DATABASE_URL`, `PGHOST`, `PGPORT`, `PGUSER`, `PGPASSWORD` and `PGDATABASE`. Any other `PG*` variables of yours are left out. The server is empty, so the command also runs the migrations.
- The server knows its folder by an open handle, so `SHOW data_directory` gives a `/proc/self/fd/` path. For the real one, use `readlink` on `/proc/<server's process number>/cwd`.
- Only the database goes there. `TMPDIR` and other temporary files stay as they are.

| How it ends | The database |
|---|---|
| The command succeeds | Stopped, checked to be stopped, and removed |
| The command fails, or you cancel it | Stopped and kept, with its `log` and the server's `password` in the folder |
| The server does not stop within 60 seconds (`--stop-timeout`) | Left running and kept, and the run fails |
| The system does not let the script look into a PostgreSQL process of yours | Kept, and the run fails: that process may be this server. The message names it |
| `postmaster.pid` in the data folder is not a regular file | Kept, and the run fails: the server may still run |
| The run's folder, or one that it is in, was moved or replaced | Stopped and kept where it is now, and the run fails |
| The run's folder has something in it that the run did not make, such as another run's folder or only its data folder | Stopped and kept, and the run fails. Move that elsewhere before you use `remove` |

Whenever something is kept, the last line is the command that removes it:

```sh
python3 <this skill's folder>/scripts/test_database.py remove <folder>
```

Run it when you have seen what you need, also after each expected red run. It refuses a folder that a run still uses or that this script did not make (a copy counts as such: `run.lock` says which folder it belongs to), and stops a server that was left running before it removes anything. If the `data` folder inside was moved, it removes nothing until you move it back. It follows no links, so give it the real path. `run.lock` names the file system too: one from an earlier version does not, and one whose disk got another device number, as can happen after a restart, no longer matches. Such a folder is left alone, and you have to check and delete it yourself. Use it instead of `rm` or `pkill`, which can hit another run's database.

After `kill -9` or a power loss nothing is printed. Look for `test-db-*` in the chosen folder and use `remove` on those you know to be yours.

Under `ralph` and `factory` this script is not needed, and not reachable: a database that a check makes in `$TMPDIR` is removed with the check's temporary files.
