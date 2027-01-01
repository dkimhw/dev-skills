"""How every unattended agent and command is contained. Shared by ralph, cross-review and the sandbox check.

Inside: the work folder is writable (unless read-only is asked for), and the system and the repo's git
data are readable. The home folder and /run, where credentials and their sockets live, are hidden, and
there is no network.
"""
import contextlib
import errno
import fcntl
import json
import os
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

HIDDEN = ["/run"]
KEEP = {"PATH", "HOME", "USER", "LOGNAME", "SHELL", "LANG", "LANGUAGE", "TERM", "TZ", "TMPDIR"}
NETWORK = {"HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "ALL_PROXY", "SSL_CERT_FILE", "SSL_CERT_DIR", "NODE_EXTRA_CA_CERTS"}
LOGIN = {"claude": {"ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL", "CLAUDE_CODE_OAUTH_TOKEN",
                    "CLAUDE_CONFIG_DIR"},
         "codex": {"OPENAI_API_KEY", "CODEX_API_KEY", "CODEX_HOME"},
         # Not credentials, but what Antigravity may need to find its own: the way to a desktop's keyring, and whether the session
         # is remote. SSH_AUTH_SOCK is left out, because it gives the use of the user's keys.
         "agy": {"DBUS_SESSION_BUS_ADDRESS", "XDG_RUNTIME_DIR", "SSH_CONNECTION", "SSH_CLIENT", "SSH_TTY"}}


def clean_env(cli=None):
    """Only what programs need to run, plus the CLI's own login: no GitHub, cloud or registry tokens."""
    wanted = KEEP | (NETWORK | LOGIN[cli] if cli else set())
    env = {k: v for k, v in os.environ.items() if k in wanted or k.upper() in wanted & NETWORK or k.startswith("LC_")}
    if cli == "agy" and os.environ.get("DEV_FACTORY_SSH") == "1":
        env["SSH_CONNECTION"] = "1"
    return env


MARK = "DEV_RUN_LOCK"


def marked(lock):
    """The processes that were started while holding this lock file, found by what is in their environment. This also finds
    one that closed the file and lost its guard."""
    entry, found = f"{MARK}={lock}".encode(), []
    for folder in Path("/proc").glob("[0-9]*"):
        with contextlib.suppress(OSError):  # it ended, or belongs to someone else
            if entry in (folder / "environ").read_bytes().split(b"\0"):
                found.append(int(folder.name))
    return found


def end_marked(lock, seconds=10):
    end = time.monotonic() + seconds
    while (left := marked(lock)) and time.monotonic() < end:
        for pid in left:
            with contextlib.suppress(OSError):
                process = os.pidfd_open(pid)
                try:
                    if pid in marked(lock):  # the id still belongs to it, and from here on cannot change hands
                        signal.pidfd_send_signal(process, signal.SIGKILL)
                finally:
                    os.close(process)
        time.sleep(0.02)


class Guarded(subprocess.Popen):
    """A command that is stopped with everything it started when this process ends, however it ends. Its group holds only
    that. It ends once nothing it started is left. `hold` are open files it keeps open as well, such as a lock."""

    def __init__(self, command, hold=(), **options):
        env = dict(os.environ if options.get("env") is None else options["env"])
        if not shutil.which(command[0], path=env.get("PATH")):
            raise FileNotFoundError(errno.ENOENT, os.strerror(errno.ENOENT), command[0])
        self.lock = os.readlink(f"/proc/self/fd/{hold[0]}") if hold and sys.platform == "linux" else None
        if self.lock:
            env[MARK] = self.lock
        theirs, ours = os.pipe()
        self.pipe = [ours]
        guard_bin = os.environ.get("DEV_GUARD_BIN")
        launcher = [guard_bin] if guard_bin else [sys.executable, "-I", "-S", str(Path(__file__).with_name("guard.py"))]
        try:
            super().__init__([*launcher, str(theirs), ",".join(map(str, hold)),
                              *command], pass_fds=(theirs, *hold), start_new_session=True, **{**options, "env": env})
        except BaseException:
            self.let_go()
            raise
        finally:
            os.close(theirs)

    def let_go(self):
        """Have it stopped, without waiting for that."""
        with contextlib.suppress(IndexError):
            os.close(self.pipe.pop())

    def stop(self):
        self.let_go()
        try:
            self.wait(10)
        except subprocess.TimeoutExpired:
            os.killpg(self.pid, signal.SIGKILL)  # not after it was waited for, when the id may belong to something else
            self.wait()
        if self.returncode < 0 and self.lock:  # the guard was killed, so it stopped nothing
            end_marked(self.lock)


def run_guarded(command, cwd, hold=()):
    process = Guarded(command, hold, cwd=cwd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        out, err = process.communicate()
    finally:
        process.stop()
    return subprocess.CompletedProcess(command, process.returncode, out, err)


@contextlib.contextmanager
def only_one(path, seconds=None):
    """Take the lock in `path` and give its open file, or None if something still has it after `seconds`. Commands that
    were given the file count as having it too, so after a `kill -9` it is free only when they are gone."""
    if seconds is None:
        seconds = float(os.environ.get("DEV_LOCK_SECONDS", "5"))
    file = os.open(path, os.O_RDONLY | os.O_CREAT, 0o600)
    try:
        end = time.monotonic() + seconds
        while True:
            with contextlib.suppress(BlockingIOError):
                fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
                if not marked(os.path.realpath(path)):
                    break
            if time.monotonic() > end:
                yield None
                return
            time.sleep(0.05)
        yield file
    finally:
        os.close(file)


def git_dir(root):
    """The per-worktree .git directory for `root`, or None if uncertain/not in git."""
    if not any(name in os.environ for name in ("GIT_DIR", "GIT_WORK_TREE", "GIT_CEILING_DIRECTORIES")):
        try:
            cur = Path(root).resolve()
            for folder in (cur, *cur.parents):
                dot = folder / ".git"
                if dot.is_dir() and (dot / "HEAD").is_file():
                    return dot.resolve()
                if dot.is_file():
                    lines = dot.read_text(errors="replace").splitlines()
                    if lines and lines[0].startswith("gitdir: "):
                        return (folder / lines[0][8:].strip()).resolve()
                    break
                if (folder / "HEAD").is_file() and (folder / "objects").is_dir():
                    return folder.resolve()
            return None
        except OSError:
            pass
    return None


def git_folder(root):
    """The repo's shared git data, which a worktree needs to read, or None outside git."""
    if not shutil.which("git"):
        return None
    if not any(name in os.environ for name in ("GIT_DIR", "GIT_WORK_TREE", "GIT_CEILING_DIRECTORIES")):
        gd = git_dir(root)
        if gd is None:
            return None
        try:
            common = gd / "commondir"
            if common.is_file():
                return (gd / common.read_text().strip()).resolve()
            return gd
        except OSError:
            pass
    result = subprocess.run(["git", "rev-parse", "--path-format=absolute", "--git-common-dir"], cwd=root,
                            capture_output=True, text=True)
    return Path(result.stdout.strip()).resolve() if result.returncode == 0 else None


def git_ref(root, ref):
    """Fast-path loose ref resolution for HEAD, refs/*, or origin/*; returns None to fall back to git."""
    gd = git_dir(root)
    if gd is None:
        return None
    try:
        common = gd / "commondir"
        common = (gd / common.read_text().strip()).resolve() if common.is_file() else gd

        def read_ref(name, depth=0):
            if depth > 5:
                return None
            path = (gd / name) if name == "HEAD" else (common / name)
            if not path.is_file():
                return None
            val = path.read_text().strip()
            if val.startswith("ref: "):
                return read_ref(val[5:].strip(), depth + 1)
            if len(val) in (40, 64) and all(c in "0123456789abcdefABCDEF" for c in val):
                return val.lower()
            return None

        if ref == "HEAD" or ref.startswith("refs/"):
            return read_ref(ref)
        if ref.startswith("origin/") and not (common / "refs/heads" / ref).exists():
            return read_ref(f"refs/remotes/{ref}")
    except OSError:
        return None
    return None


class ScratchDirectory(tempfile.TemporaryDirectory):
    """Test output can be deeper than Python's recursive shutil.rmtree can walk."""

    def cleanup(self):
        try:
            super().cleanup()
        except (RecursionError, OSError) as error:
            if isinstance(error, OSError) and error.errno != errno.EMFILE:
                raise
            # Like rmtree, rm does not follow symlinks. Only use the directory
            # allocated by TemporaryDirectory, never the configured parent.
            if subprocess.run(["/bin/rm", "-rf", "--", self.name], capture_output=True).returncode:
                raise OSError(errno.EIO, "could not remove deeply nested test output")


def others(keep, home):
    """Everything in the home folder except `keep` and the folders leading to it."""
    found = []

    def walk(folder):
        for entry in folder.iterdir():
            if entry in keep:
                continue
            if entry.is_symlink():
                try:
                    if home in entry.resolve(strict=True).parents:
                        continue  # the target itself is hidden
                except (OSError, RuntimeError):
                    # An unresolvable link has no accessible target to hide.
                    continue
            walk(entry) if any(entry in k.parents for k in keep) else found.append(str(entry))
    walk(home)
    return sorted(found)


def codex_config(root, write=True, readable=(), tmp=None):
    """Options for `codex exec` and `codex sandbox`. `tmp` is a temporary folder it may write to as well.

    Codex cannot reopen a folder read-only inside a hidden one, so each neighbour is hidden instead.
    Something created in the home folder while a command runs is therefore visible to that command.
    """
    root, home = Path(root).resolve(), Path.home().resolve()
    keep = {root, *(Path(p).expanduser().resolve() for p in (*readable, *([tmp] if tmp else [])))} | ({git_folder(root)} - {None})
    rules = {path: "deny" for path in HIDDEN + others(keep, home) if os.path.exists(path)}
    if tmp:
        rules[str(tmp)] = "write"
    table = ",".join(f"{json.dumps(path)}={json.dumps(rule)}" for path, rule in rules.items())
    options = ['default_permissions="dev"', f'permissions.dev.extends="{":workspace" if write else ":read-only"}"',
               f"permissions.dev.filesystem={{{table}}}"]
    if sys.platform == "linux":
        # Codex's no-network Linux seccomp filter rejects getsockopt/getsockname/send/shutdown on AF_UNIX
        # socketpairs with EPERM, breaking Node child_process stdio pipes. Its managed network proxy keeps
        # bwrap's isolated netns and blocks every domain, localhost and host Unix sockets while allowing
        # connected AF_UNIX socketpairs.
        prefix = ["--enable", "network_proxy"]
        options += ["permissions.dev.network.enabled=true", "permissions.dev.network.domains={}",
                    "permissions.dev.network.allow_local_binding=false"]
    else:
        prefix = []
        options.append("permissions.dev.network.enabled=false")
    return [*prefix, *(part for option in options for part in ("-c", option))]


def codex_exec(root, write=True, readable=(), tmp=None):
    """A `codex exec` command without the user's own config, whose MCP servers and hooks run outside the sandbox."""
    command = ["codex", "exec", *codex_config(root, write, readable, tmp), "-c", 'approval_policy="never"',
               "-c", 'web_search="disabled"', "-c", "shell_environment_policy.ignore_default_excludes=false",
               "--ignore-user-config", "--ephemeral", "--skip-git-repo-check", "--color", "never"]
    for feature in ("apps", "plugins", "hooks", "browser_use", "computer_use"):
        command += ["--disable", feature]
    return command


def claude_settings(root, readable=(), tmp=None):
    own = [str(tmp)] if tmp else []
    allowed = [str(Path(root).resolve()), *(str(Path(p).expanduser()) for p in readable), *own]
    git = git_folder(root)
    return {
        "permissions": {"blockReadsOutsideWorkingDirectories": True, "blockWritesOutsideWorkingDirectories": True},
        "sandbox": {
            "enabled": True, "failIfUnavailable": True, "allowUnsandboxedCommands": False,
            "autoAllowBashIfSandboxed": True,
            "filesystem": {"denyRead": ["~/", *HIDDEN], "allowRead": allowed + ([str(git)] if git else []),
                           "denyWrite": [str(git)] if git else [], **({"allowWrite": own} if own else {})},
            "network": {"allowedDomains": [], "strictAllowlist": True},
            "credentials": {"envVars": [{"name": name, "mode": "deny"} for name in sorted(LOGIN["claude"])]},
        },
    }


def claude_run(root, readable=(), tmp=None):
    return ["claude", "-p", "--safe-mode", "--strict-mcp-config", "--permission-mode", "acceptEdits",
            "--permission-prompts", "none", "--no-session-persistence",
            "--settings", json.dumps(claude_settings(root, readable, tmp))]


AGY_MODEL = "gemini-4-neon-high"  # the only one that builds; its effort is part of the name
AGY_DENY = ["command(*)", "write_file(*)", "mcp(*)", "read_url(*)", "execute_url(*)", "download_url(*)"]
AGY_STEP = {"type": "object", "additionalProperties": False, "required": ["action", "content"],
            "properties": {"action": {"type": "string", "enum": ["run", "finish"]}, "content": {"type": "string"}}}


class NoAnswer(Exception):
    """agy gave nothing usable."""


def agy_workspace(folder):
    """A workspace in the empty `folder` with nothing to read, for an agent that can only answer. Returns (workspace, settings).

    Antigravity has no sandbox that fits `bwrap`'s rules, so a builder gets no tools: it proposes a command, and the script runs it.
    """
    workspace, settings = Path(folder).resolve() / "empty", Path(folder).resolve() / "permissions.json"
    agents = workspace / ".agents/agents"
    agents.mkdir(parents=True)
    # `finish` only hands in the answer.
    (agents / "dev-build.md").write_text("""---
name: dev-build
description: Proposes one step at a time
mainAgent: true
subagent: false
excludeDefaultComponents: true
tools: ["finish"]
---
Answer with one step in the required format. You have no other tools.
""")
    settings.write_text(json.dumps({"agentMode": "", "toolPermission": "request-review",
                                    "permissions": {"allow": [], "deny": [*AGY_DENY, "read_file(*)"]}}))
    return workspace, settings


def agy_run(agent, settings, model, schema):
    """One turn, with the prompt on stdin: see `agy_message`. It can exceed the OS limit for a single argument."""
    return ["agy", "--no-server", "--agent", agent, "--sandbox", "--disable-slash-commands", "--settings", str(settings),
            "--model", model, "--json-schema", json.dumps(schema), "--input-format", "stream-json", "--output-format", "stream-json"]


def agy_message(prompt):
    return json.dumps({"event": "user", "message": {"content": prompt}}) + "\n"


def agy_answer(code, out, err):
    """The structured answer at the end of agy's event stream."""
    lines, reason = err.strip().splitlines(), None
    try:
        event = json.loads(out.strip().splitlines()[-1])
        if event["event"] == "result" and isinstance(event["result"], dict):
            result = event["result"]
            if result.get("error"):
                reason = str(result["error"])
            elif not code and result.get("status") == "SUCCESS":
                return result["structured_output"]
    except (ValueError, KeyError, TypeError, IndexError):
        pass
    raise NoAnswer((reason or (lines[-1] if lines else "no complete structured result"))[:300])


def bwrap(command, root, readable=(), network=False, masked=(), tmp=None, include_git=True):
    """Contain a shell command that an agent may have had a hand in, such as the repo's own tests. Linux only. Its /tmp is
    in memory, or the folder `tmp`, which it sees only as /tmp. Without `include_git`, a `.git` in `root` is not trusted: it is
    neither followed nor mounted. That is for copies, where only an agent can have made one."""
    root, home = Path(root).resolve(), Path.home().resolve()
    git = git_folder(root) if include_git else None
    args = ["bwrap", "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc"]
    args += ["--bind", str(tmp), "/tmp"] if tmp else ["--tmpfs", "/tmp"]
    for folder in [*HIDDEN, str(home)]:
        args += ["--tmpfs", folder]
    if network:  # name lookup goes through here on systemd machines
        args += ["--ro-bind-try", "/run/systemd/resolve", "/run/systemd/resolve"]
    for path in [*(Path(p).expanduser() for p in readable), *([git] if git else [])]:
        args += ["--ro-bind", str(path), str(path)]
    args += ["--bind", str(root), str(root)]
    if include_git and (root / ".git").exists():
        args += ["--ro-bind", str(root / ".git"), str(root / ".git")]
    for path in masked:
        args += ["--ro-bind", "/dev/null", str(path)]
    args += ["--unshare-all", *(["--share-net"] if network else []), "--die-with-parent", "--new-session",
             "--setenv", "TMPDIR", "/tmp", "--chdir", str(root), "--", "bash", "-c", command]
    return args


def missing_for_bwrap():
    return None if shutil.which("bwrap") else "needs bwrap (Linux only)"


def quoted(words):
    return " ".join(shlex.quote(word) for word in words)
