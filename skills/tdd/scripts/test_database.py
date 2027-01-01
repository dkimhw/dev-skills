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

PREFIX, LOCK = "test-db-", "run.lock"  # the lock is held while a run uses the folder, and says which folder it is for
EMPTIED = "emptied"  # what the lock says as well once the data folder has nothing left in it
FOLDER = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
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


def identity(info):
    """What stays with a folder whatever its name."""
    return info.st_dev, info.st_ino


class Owned:
    """The folder of one run. It is held open, as its path may lead to another run's folder later."""

    def __init__(self, path):
        self.path, self.data, self.lock = path, None, None
        self.fd = os.open(path, FOLDER)

    def open_data(self):
        self.data = os.open("data", FOLDER, dir_fd=self.fd)

    def record(self):
        """What the lock says. A copy of the folder, or another folder in its place, does not match it."""
        return " ".join(["test_database.py", *(str(os.fstat(fd).st_ino) for fd in (self.fd, self.data) if fd is not None)])

    def is_at(self, path):
        try:
            return identity(os.lstat(path)) == identity(os.fstat(self.fd))
        except OSError:
            return False

    def where(self):
        """Its path, also if it was moved."""
        now = Path(os.readlink(f"/proc/self/fd/{self.fd}"))
        return now if self.is_at(now) else self.path


def may_be_postgres(pid):
    """Whether a process that cannot be looked into may be a server of this user."""
    process = Path("/proc", str(pid))
    try:
        try:
            lines = (process / "status").read_text(errors="replace").splitlines()
        except PermissionError:
            return process.stat().st_uid == os.getuid()
    except (FileNotFoundError, ProcessLookupError):
        return False  # it ended
    status = dict(line.split(":", 1) for line in lines if ":" in line)
    return str(os.getuid()) in status["Uid"].split() and any(name in status["Name"] for name in ("postgres", "postmaster"))


def using(data):
    """The processes that work in this open data folder: PostgreSQL's all do, and no other server's. Then the processes
    that may do so but do not let themselves be looked into, so that nobody takes those for stopped."""
    found, unclear, wanted = [], [], identity(os.fstat(data))
    for pid in (int(name) for name in os.listdir("/proc") if name.isdecimal()):
        try:
            if identity(os.stat(f"/proc/{pid}/cwd")) == wanted:
                found.append(pid)
        except (FileNotFoundError, ProcessLookupError):
            pass  # it ended
        except OSError:
            if may_be_postgres(pid):
                unclear.append(pid)
    return found, unclear


def stop_server(data, seconds):
    """Stop the server that uses this open data folder, if one does. Returns what `using` still finds."""
    try:
        with open("postmaster.pid", opener=lambda path, flags: os.open(path, flags | os.O_NOFOLLOW, dir_fd=data)) as file:
            pid = int(file.readline())
        process = os.pidfd_open(pid)
    except (OSError, ValueError):
        pass  # it is not running
    else:
        try:
            # The file may be old, and its number may belong to something else by now.
            if pid in using(data)[0]:
                signal.pidfd_send_signal(process, signal.SIGINT)  # "fast": ends connections, then shuts down cleanly
        except ProcessLookupError:
            pass
        finally:
            os.close(process)
    end = time.monotonic() + seconds
    while any(left := using(data)) and time.monotonic() < end:
        time.sleep(0.05)
    return left


def empty(folder):
    """Delete what is in this open folder. Links in it are removed, not followed."""
    # The lock goes last, so that `remove` still knows the folder if this fails.
    for name in sorted(os.listdir(folder), key=lambda name: name == LOCK):
        if stat.S_ISDIR(os.stat(name, dir_fd=folder, follow_symlinks=False).st_mode):
            shutil.rmtree(f"/proc/self/fd/{folder}/{name}")  # the open folder, wherever it is now. dir_fd needs Python 3.11
        else:
            os.unlink(name, dir_fd=folder)


def delete(owned):
    """Returns why it could not be removed, or None."""
    try:
        if not owned.is_at(owned.path):
            return "the folder was moved or replaced"
        if owned.data is not None:
            if identity(os.stat("data", dir_fd=owned.fd, follow_symlinks=False)) != identity(os.fstat(owned.data)):
                return "its data folder was moved or replaced"
            empty(owned.data)
            with contextlib.suppress(OSError):  # without it, `remove` refuses if the rest fails
                os.pwrite(owned.lock, f"{owned.record()} {EMPTIED}".encode(), 0)
            os.rmdir("data", dir_fd=owned.fd)
        empty(owned.fd)
        os.rmdir(owned.path)  # takes only an empty folder, so no database if the path changed just now
    except OSError as error:
        return error.strerror or str(error)


def report(owned, left, why=None):
    # The run is over. Closing the lock is not enough: what the command left in a session of its own may hold it open too.
    fcntl.flock(owned.lock, fcntl.LOCK_UN)
    found, unclear = left
    if found:
        say(f"could not be stopped. These processes still use it: {', '.join(map(str, found))}")
    if unclear:
        say("may still be running. It is not known what these PostgreSQL processes use, as their working directory "
            f"cannot be read: {', '.join(map(str, unclear))}. Stop the one that uses it before you remove it")
    if why:
        say(f"stopped, but could not be removed: {why}")
    folder = owned.where()
    say(f"{'kept' if any(left) or why else 'stopped and kept'} in {folder}")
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
    owned = Owned(Path(scratch.make_folder(chosen, PREFIX, tempfile.mkdtemp)))
    try:
        owned.lock = os.open(LOCK, os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=owned.fd)
        fcntl.flock(owned.lock, fcntl.LOCK_EX)
        os.mkdir("data", mode=0o700, dir_fd=owned.fd)
        owned.open_data()
        os.write(owned.lock, owned.record().encode())
    except OSError as error:
        delete(owned)
        raise scratch.Invalid(chosen, error.strerror)
    kind = subprocess.run(["stat", "-f", "-c", "%T", str(owned.path)], capture_output=True, text=True).stdout.strip()
    if kind in ("tmpfs", "ramfs"):
        say(f"warning: {scratch.NAME}={chosen} is in memory ({kind}), not on disk")
    return owned


def clean_env():
    """Without the user's own database settings, which could lead to another server."""
    return {name: value for name, value in os.environ.items() if not name.startswith("PG")}


def start_server(owned):
    """Returns the environment to reach it with."""
    def new_file(name):
        return os.open(name, os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=owned.fd)

    def call(name, *args, files):
        # By what is open here and inherited, not by path, which may lead to another cluster by now.
        # In a session of its own, so that Ctrl-C does not reach it.
        return subprocess.run([str(where / name), "-D", f"/proc/self/fd/{owned.data}", *args], env=clean_env(), stdin=subprocess.DEVNULL,
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, errors="replace", start_new_session=True,
                              pass_fds=(owned.data, *files))
    where = programs()
    if not where:
        raise Stop("PostgreSQL's initdb and pg_ctl are not installed or not in PATH")
    password, secret, log = secrets.token_hex(16), new_file("password"), new_file("log")
    os.write(secret, password.encode())
    made = call("initdb", "-U", "postgres", "-E", "UTF8", "-A", "scram-sha-256", f"--pwfile=/proc/self/fd/{secret}", "--no-sync",
                files=(secret, owned.lock))
    if made.returncode:
        raise Stop(f"initdb failed:\n{made.stdout.strip()[-2000:]}")
    for _ in range(3):  # another program may take the port first
        with socket.socket() as free:
            free.bind(("127.0.0.1", 0))
            port = free.getsockname()[1]
        # Other users can reach the port, hence the password. Some sandboxes refuse Unix sockets, and their paths must be short.
        with open("postgresql.auto.conf", "w", opener=lambda path, flags: os.open(path, flags | os.O_NOFOLLOW, 0o600, dir_fd=owned.data)) as file:
            file.write(f"port = {port}\nlisten_addresses = '127.0.0.1'\nunix_socket_directories = ''\n")
        if not call("pg_ctl", "-l", f"/proc/self/fd/{log}", "-w", "-s", "start", files=(log,)).returncode:
            return {"PGHOST": "127.0.0.1", "PGPORT": str(port), "PGUSER": "postgres", "PGPASSWORD": password, "PGDATABASE": "postgres",
                    "DATABASE_URL": f"postgresql://postgres:{password}@127.0.0.1:{port}/postgres"}
        if any(using(owned.data)):
            break
    written = os.pread(log, os.fstat(log).st_size, 0).decode(errors="replace")
    raise Stop(f"the server did not start:\n{written.strip()[-2000:]}")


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
    owned = own_folder()
    used, code, kept = False, 1, True
    try:
        env = start_server(owned)
        if not cancelled.by:
            code = run_command(command, env, owned.lock, cancelled)
            used = True
    except FileNotFoundError as error:
        say(error)
        code = 127
    except (Stop, OSError) as error:
        say(error)
    left = stop_server(owned.data, seconds)
    worked = not code and not cancelled.by
    if any(left) or used and not worked:
        report(owned, left)
    elif why := delete(owned):  # it was of use, or nothing ran that could have left something to look at
        report(owned, left, why)
    else:
        kept = False
    if cancelled.by:
        return 128 + cancelled.by
    return code or int(kept)


def remove(given, seconds):
    folder = Path(os.path.abspath(given))
    try:
        owned = Owned(folder)
        owned.lock = os.open(LOCK, os.O_RDWR | os.O_NOFOLLOW, dir_fd=owned.fd)
        try:
            fcntl.flock(owned.lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Stop(f"{folder} is still in use by a run. It was left alone")
        with contextlib.suppress(FileNotFoundError):  # an earlier removal may have come that far
            owned.open_data()
        # Anyone may use such names, so go by what the run wrote down.
        made, record = owned.record().split(), os.pread(owned.lock, 200, 0).decode(errors="replace").split()
    except OSError as error:
        raise Stop(f"{folder} has no test database: {error.strerror}. It was left alone")
    if os.fstat(owned.fd).st_uid != os.getuid() or len(record) not in (3, 4) or record[:len(made)] != made:
        raise Stop(f"{folder} was not made by this script for you. It was left alone")
    if owned.data is None and record[3:] != [EMPTIED]:  # its server may still run
        raise Stop(f"{folder} was left alone: its data folder was moved or deleted. If it was moved, move it back to {folder / 'data'} and try again")
    left = ([], []) if owned.data is None else stop_server(owned.data, seconds)
    why = None if any(left) else delete(owned)
    if any(left) or why:
        report(owned, left, why)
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
    if sys.platform != "linux" or not os.path.isdir("/proc/self/cwd"):
        parser.error("this needs Linux with /proc")
    try:
        sys.exit(run(args.command, args.stop_timeout) if args.action == "run" else remove(args.folder, args.stop_timeout))
    except Stop as error:
        say(error)
        sys.exit(1)


if __name__ == "__main__":
    main()
