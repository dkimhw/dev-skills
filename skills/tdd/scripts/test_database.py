#!/usr/bin/env python3
"""Run a command with a PostgreSQL server of its own, in a private folder inside DEV_FACTORY_SCRATCH.

  run -- <command>   start a server, run the command with DATABASE_URL and the PG* variables set, stop the server.
                     If all went well its files are removed. Otherwise they are kept, and where is printed
  remove <folder>    remove a database that was kept, after stopping its server if that still runs

Only the database goes in that folder: TMPDIR stays as it is. Linux only. Exits with the command's own code, 1 if the
database could not be started, stopped or removed, or 128 plus the signal's number if it was cancelled.
"""
import argparse
import contextlib
import fcntl
import os
import secrets
import shlex
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "ralph/scripts"))
import ralph  # noqa: E402,F401  (first: scratch needs it)
import scratch  # noqa: E402
from ralph import Stop  # noqa: E402

PREFIX, LOCK = "test-db-", "run.lock"  # the lock is held while a run uses the folder
GRACE = 10  # seconds a cancelled command gets to end by itself


def say(text):
    with contextlib.suppress(OSError):  # the terminal may be gone, and the server still has to be stopped
        print(f"test database: {text}", file=sys.stderr, flush=True)


def programs():
    """The folder with PostgreSQL's server programs, which Debian and Red Hat leave out of PATH. None if there is none."""
    def version(path):
        return [int(n) for n in path.parent.name.removeprefix("pgsql-").split(".") if n.isdigit()]
    installed = [*Path("/usr/lib/postgresql").glob("*/bin"), *Path("/usr").glob("pgsql-*/bin")]
    for folder in (*map(Path, os.get_exec_path()), *sorted(installed, key=version, reverse=True)):
        if all(os.access(folder / name, os.X_OK) for name in ("initdb", "pg_ctl")):
            return folder
    return None


def identity(path):
    """What stays with a folder whatever its name. A link is never followed."""
    info = os.lstat(path)
    return info.st_dev, info.st_ino


def using(data):
    """The processes that work in this data folder: PostgreSQL's all do, and no other server's."""
    found = []
    for process in Path("/proc").glob("[0-9]*"):
        try:
            info = (process / "cwd").stat()
        except OSError:
            continue  # it ended, or belongs to someone else
        if (info.st_dev, info.st_ino) == data:
            found.append(int(process.name))
    return found


def stop_server(folder, data, seconds):
    """Stop the server that uses this folder, if one does. Returns the processes that are left, so none if it worked."""
    try:
        pid = int((folder / "data/postmaster.pid").read_text().split("\n")[0])
        process = os.pidfd_open(pid)
    except (OSError, ValueError):
        pass  # it is not running
    else:
        try:
            # The file may be old, and its number may belong to something else by now.
            if pid in using(data):
                signal.pidfd_send_signal(process, signal.SIGINT)  # "fast": ends connections, then shuts down cleanly
        except ProcessLookupError:
            pass
        finally:
            os.close(process)
    end = time.monotonic() + seconds
    while (left := using(data)) and time.monotonic() < end:
        time.sleep(0.05)
    return left


def delete(folder):
    """Returns why it could not be removed, or None. Links in it are removed, not followed."""
    data = folder / "data"
    try:
        if data.is_dir() and not data.is_symlink():
            shutil.rmtree(data)  # first, so that `remove` still knows the folder if this fails
        shutil.rmtree(folder)
    except OSError as error:
        return error.strerror or str(error)


def report(folder, left, why=None):
    if left:
        say(f"could not be stopped. These processes still use it: {', '.join(map(str, left))}")
    elif why:
        say(f"stopped, but could not be removed: {why}")
    say(f"{'kept' if left or why else 'stopped and kept'} in {folder}")
    say("to remove it: " + shlex.join([sys.executable, str(Path(__file__).resolve()), "remove", str(folder)]))


class Cancelled:
    """Notes the first signal that asks for an end, and passes each on to the command."""

    def __init__(self):
        self.by, self.since, self.command = None, None, None
        for number in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            if signal.getsignal(number) is not signal.SIG_IGN:  # as `nohup` leaves it
                signal.signal(number, self.note)

    def note(self, number, _):
        if self.by is None:
            self.by, self.since = number, time.monotonic()
        self.pass_on(number)

    def pass_on(self, number):
        if self.command:
            try:
                os.killpg(self.command, number)
            except ProcessLookupError:
                pass


def own_folder():
    chosen = os.environ.get(scratch.NAME)
    if not chosen:
        raise Stop(f"set {scratch.NAME} to an existing folder on disk, such as ~/.cache/factory-scratch, for its files")
    folder = Path(scratch.make_folder(chosen, PREFIX, tempfile.mkdtemp))
    try:
        lock = os.open(folder / LOCK, os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o600)
        fcntl.flock(lock, fcntl.LOCK_EX)
        (folder / "data").mkdir(mode=0o700)
    except OSError as error:
        delete(folder)
        raise scratch.Invalid(chosen, error.strerror)
    kind = subprocess.run(["stat", "-f", "-c", "%T", str(folder)], capture_output=True, text=True).stdout.strip()
    if kind in ("tmpfs", "ramfs"):
        say(f"warning: {scratch.NAME}={chosen} is in memory ({kind}), not on disk")
    return folder, lock


def clean_env():
    """Without the user's own database settings, which could lead to another server."""
    return {name: value for name, value in os.environ.items() if not name.startswith("PG")}


def start_server(folder, data, lock):
    """Returns the environment to reach it with."""
    def call(name, *args, **options):
        # In a session of its own, so that Ctrl-C does not reach it.
        return subprocess.run([str(where / name), "-D", str(folder / "data"), *args], env=clean_env(), stdin=subprocess.DEVNULL,
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, errors="replace", start_new_session=True, **options)
    where = programs()
    if not where:
        raise Stop("PostgreSQL's initdb and pg_ctl are not installed or not in PATH")
    password, secret, log = secrets.token_hex(16), folder / "password", folder / "log"
    with open(secret, "x", opener=lambda path, flags: os.open(path, flags, 0o600)) as file:
        file.write(password)
    made = call("initdb", "-U", "postgres", "-E", "UTF8", "-A", "scram-sha-256", f"--pwfile={secret}", "--no-sync", pass_fds=(lock,))
    if made.returncode:
        raise Stop(f"initdb failed:\n{made.stdout.strip()[-2000:]}")
    for _ in range(3):  # another program may take the port first
        with socket.socket() as free:
            free.bind(("127.0.0.1", 0))
            port = free.getsockname()[1]
        # Other users can reach the port, hence the password. Some sandboxes refuse Unix sockets, and their paths must be short.
        with open(folder / "data/postgresql.auto.conf", "w") as file:
            file.write(f"port = {port}\nlisten_addresses = '127.0.0.1'\nunix_socket_directories = ''\n")
        if not call("pg_ctl", "-l", str(log), "-w", "-s", "start").returncode:
            return {"PGHOST": "127.0.0.1", "PGPORT": str(port), "PGUSER": "postgres", "PGPASSWORD": password, "PGDATABASE": "postgres",
                    "DATABASE_URL": f"postgresql://postgres:{password}@127.0.0.1:{port}/postgres"}
        if using(data):
            break
    raise Stop(f"the server did not start:\n{log.read_text(errors='replace').strip()[-2000:] if log.exists() else ''}")


def run_command(command, env, lock, cancelled):
    """Run it in a session of its own and return its exit code. Nothing of that session is left afterwards."""
    process = subprocess.Popen(command, env={**clean_env(), **env}, pass_fds=(lock,), start_new_session=True)
    cancelled.command = process.pid
    if cancelled.by:  # it came just before there was something to pass it on to
        cancelled.pass_on(cancelled.by)
    # While it has not been waited for, its number stays taken, so the signals below cannot reach anything else.
    while not os.waitid(os.P_PID, process.pid, os.WEXITED | os.WNOWAIT | os.WNOHANG):
        if cancelled.by and time.monotonic() - cancelled.since > GRACE:
            cancelled.pass_on(signal.SIGKILL)
        time.sleep(0.05)
    cancelled.pass_on(signal.SIGKILL)
    cancelled.command = None
    code = process.wait()
    return 128 - code if code < 0 else code


def run(command, seconds):
    cancelled = Cancelled()
    folder, lock = own_folder()
    data, used, code = identity(folder / "data"), False, 1
    try:
        env = start_server(folder, data, lock)
        if not cancelled.by:
            code = run_command(command, env, lock, cancelled)
            used = True
    except FileNotFoundError as error:
        say(error)
        code = 127
    except (Stop, OSError) as error:
        say(error)
    left = stop_server(folder, data, seconds)
    worked = not code and not cancelled.by
    if left or used and not worked:
        report(folder, left)
    elif why := delete(folder):  # it was of use, or nothing ran that could have left something to look at
        report(folder, left, why)
        left = True
    if cancelled.by:
        return 128 + cancelled.by
    return code or int(bool(left))


def remove(given, seconds):
    folder = Path(os.path.abspath(given))
    try:
        info = os.lstat(folder)
        if not folder.name.startswith(PREFIX) or not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
            raise Stop(f"{folder} was not made by this script for you. It was left alone")
        lock = os.open(folder / LOCK, os.O_RDWR | os.O_NOFOLLOW)
    except OSError as error:
        raise Stop(f"{folder} has no test database: {error.strerror}. It was left alone")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        raise Stop(f"{folder} is still in use by a run. It was left alone")
    left = stop_server(folder, identity(folder / "data"), seconds) if os.path.lexists(folder / "data") else []
    why = None if left else delete(folder)
    if left or why:
        report(folder, left, why)
        return 1
    say(f"removed {folder}")
    return 0


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="action", required=True)
    for name in ("run", "remove"):
        p = commands.add_parser(name)
        p.add_argument("--stop-timeout", type=float, default=60, help="seconds the server gets to shut down (default: 60)")
        p.add_argument("command" if name == "run" else "folder", nargs="+" if name == "run" else None)
    args = parser.parse_args()
    if sys.platform != "linux":
        parser.error("this needs Linux")
    try:
        sys.exit(run(args.command, args.stop_timeout) if args.action == "run" else remove(args.folder, args.stop_timeout))
    except Stop as error:
        say(error)
        sys.exit(1)


if __name__ == "__main__":
    main()
