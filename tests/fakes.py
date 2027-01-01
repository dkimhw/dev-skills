"""Fast Unix-socket dispatcher for fake CLIs used by the test suite.

Each fake binary is a tiny `#!` script pointing to a compiled C client binary.
When invoked, the client connects to a per-process Unix socket server inside
the test runner and delegates the fake's logic to a Python handler function,
avoiding the ~30-60ms Python interpreter startup on every fake CLI call while
preserving full argv/cmdline visibility (for `pgrep -f`/`pkill -f`), on-demand
stdin, detached child spawning, and `execvp`.

If no C compiler is available, `install()` transparently falls back to writing
the standalone Python script.
"""
import atexit
import hashlib
import os
import pickle
import secrets
import select
import shutil
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import traceback
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

_CLIENT_C = r"""
#define _POSIX_C_SOURCE 200809L
#include <arpa/inet.h>
#include <errno.h>
#include <fcntl.h>
#include <signal.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <sys/un.h>
#include <unistd.h>

extern char **environ;

static int write_all(int fd, const void *buf, size_t len) {
    const unsigned char *p = (const unsigned char *)buf;
    while (len > 0) {
        ssize_t n = write(fd, p, len);
        if (n < 0) {
            if (errno == EINTR) continue;
            return -1;
        }
        p += (size_t)n;
        len -= (size_t)n;
    }
    return 0;
}

static int read_all(int fd, void *buf, size_t len) {
    unsigned char *p = (unsigned char *)buf;
    while (len > 0) {
        ssize_t n = read(fd, p, len);
        if (n < 0) {
            if (errno == EINTR) continue;
            return -1;
        }
        if (n == 0) return -1;
        p += (size_t)n;
        len -= (size_t)n;
    }
    return 0;
}

typedef struct {
    unsigned char *data;
    size_t len;
    size_t cap;
} Buf;

static void buf_grow(Buf *b, size_t need) {
    if (b->len + need <= b->cap) return;
    size_t cap = b->cap ? b->cap * 2 : 4096;
    while (cap < b->len + need) cap *= 2;
    b->data = (unsigned char *)realloc(b->data, cap);
    if (!b->data) _exit(1);
    b->cap = cap;
}

static void buf_u32(Buf *b, uint32_t v) {
    uint32_t n = htonl(v);
    buf_grow(b, 4);
    memcpy(b->data + b->len, &n, 4);
    b->len += 4;
}

static void buf_str(Buf *b, const char *s) {
    uint32_t len = (uint32_t)strlen(s);
    buf_u32(b, len);
    buf_grow(b, len);
    memcpy(b->data + b->len, s, len);
    b->len += len;
}

static int send_u32(int fd, uint32_t v) {
    uint32_t n = htonl(v);
    return write_all(fd, &n, 4);
}

static int send_bytes(int fd, const void *buf, uint32_t len) {
    if (send_u32(fd, len) < 0) return -1;
    return len ? write_all(fd, buf, len) : 0;
}

int main(int argc, char **argv) {
    signal(SIGPIPE, SIG_IGN);
    if (argc < 2) _exit(2);
    const char *script = argv[1];
    FILE *f = fopen(script, "r");
    if (!f) _exit(127);
    char line1[512], sock_path[256];
    if (!fgets(line1, sizeof(line1), f) || !fgets(sock_path, sizeof(sock_path), f)) {
        fclose(f);
        _exit(127);
    }
    fclose(f);
    size_t slen = strlen(sock_path);
    while (slen > 0 && (sock_path[slen - 1] == '\n' || sock_path[slen - 1] == '\r'))
        sock_path[--slen] = '\0';

    int fd = socket(AF_UNIX, SOCK_STREAM, 0);
    if (fd < 0) _exit(1);
    fcntl(fd, F_SETFD, FD_CLOEXEC);
    struct sockaddr_un addr;
    memset(&addr, 0, sizeof(addr));
    addr.sun_family = AF_UNIX;
    if (slen >= sizeof(addr.sun_path)) _exit(1);
    memcpy(addr.sun_path, sock_path, slen + 1);
    if (connect(fd, (struct sockaddr *)&addr, sizeof(addr)) < 0) _exit(1);

    char cwd[4096];
    if (!getcwd(cwd, sizeof(cwd))) strcpy(cwd, ".");
    Buf req = {0};
    buf_u32(&req, 0); /* placeholder for total payload length */
    buf_u32(&req, (uint32_t)getpid());
    buf_u32(&req, (uint32_t)getppid());
    buf_str(&req, script);
    buf_str(&req, cwd);
    buf_u32(&req, (uint32_t)(argc - 2));
    for (int i = 2; i < argc; i++) buf_str(&req, argv[i]);
    uint32_t envc = 0;
    if (environ) while (environ[envc]) envc++;
    buf_u32(&req, envc);
    for (uint32_t i = 0; i < envc; i++) buf_str(&req, environ[i]);
    uint32_t total = htonl((uint32_t)(req.len - 4));
    memcpy(req.data, &total, 4);
    if (write_all(fd, req.data, req.len) < 0) _exit(1);
    free(req.data);

    for (;;) {
        unsigned char hdr[5];
        if (read_all(fd, hdr, 5) < 0) _exit(1);
        unsigned char op = hdr[0];
        uint32_t n;
        memcpy(&n, hdr + 1, 4);
        n = ntohl(n);
        char *buf = NULL;
        if (n > 0) {
            buf = (char *)malloc(n + 1);
            if (!buf) _exit(1);
            if (read_all(fd, buf, n) < 0) _exit(1);
            buf[n] = '\0';
        }
        if (op == 'O') {
            if (n > 0) write_all(1, buf, n);
        } else if (op == 'E') {
            if (n > 0) write_all(2, buf, n);
        } else if (op == 'I') {
            size_t cap = 4096, total = 0;
            char *in = (char *)malloc(cap);
            if (!in) _exit(1);
            for (;;) {
                if (total == cap) {
                    cap *= 2;
                    in = (char *)realloc(in, cap);
                    if (!in) _exit(1);
                }
                ssize_t r = read(0, in + total, cap - total);
                if (r < 0) {
                    if (errno == EINTR) continue;
                    break;
                }
                if (r == 0) break;
                total += (size_t)r;
            }
            if (send_bytes(fd, in, (uint32_t)total) < 0) _exit(1);
            free(in);
        } else if (op == 'L') {
            pid_t c = fork();
            if (c == 0) {
                setsid();
                int dn = open("/dev/null", O_RDWR);
                if (dn >= 0) {
                    dup2(dn, 0);
                    dup2(dn, 1);
                    dup2(dn, 2);
                    if (dn > 2) close(dn);
                }
                execlp("sleep", "sleep", "60", (char *)NULL);
                _exit(127);
            }
            if (buf && c > 0) {
                FILE *pf = fopen(buf, "w");
                if (pf) {
                    fprintf(pf, "%d %d %d", (int)getppid(), (int)getpid(), (int)c);
                    fclose(pf);
                }
            }
            unsigned char ok = 'K';
            if (write_all(fd, &ok, 1) < 0) _exit(1);
        } else if (op == 'R') {
            if (!buf) _exit(127);
            const char *dir = buf;
            size_t pos = strlen(dir) + 1;
            size_t count = 0;
            for (size_t p = pos; p < n; p += strlen(buf + p) + 1) count++;
            char **cmd = (char **)malloc((count + 1) * sizeof(char *));
            size_t idx = 0;
            for (size_t p = pos; p < n; p += strlen(buf + p) + 1) cmd[idx++] = buf + p;
            cmd[idx] = NULL;
            if (chdir(dir) < 0) _exit(127);
            close(fd);
            execvp(cmd[0], cmd);
            _exit(127);
        } else if (op == 'X') {
            uint32_t code = 0;
            if (buf && n == 4) {
                memcpy(&code, buf, 4);
                code = ntohl(code);
            }
            close(fd);
            _exit((int)code);
        }
        free(buf);
    }
}
"""

_GUARD_C = r"""
#define _GNU_SOURCE
#include <ctype.h>
#include <dirent.h>
#include <errno.h>
#include <fcntl.h>
#include <poll.h>
#include <signal.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/wait.h>
#include <unistd.h>
#ifdef __linux__
#include <sys/prctl.h>
#include <sys/syscall.h>
#endif

static int sig_w = -1;

static void on_chld(int s) {
    (void)s;
    int saved = errno;
    char b = 1;
    if (sig_w >= 0) {
        ssize_t _r = write(sig_w, &b, 1);
        (void)_r;
    }
    errno = saved;
}

#ifdef __linux__
static pid_t parent_of(pid_t pid) {
    char path[64], buf[1024];
    snprintf(path, sizeof(path), "/proc/%d/stat", (int)pid);
    int fd = open(path, O_RDONLY);
    if (fd < 0) return -1;
    ssize_t n = read(fd, buf, sizeof(buf) - 1);
    close(fd);
    if (n <= 0) return -1;
    buf[n] = '\0';
    char *rp = strrchr(buf, ')');
    if (!rp) return -1;
    char state;
    int ppid = -1;
    if (sscanf(rp + 2, "%c %d", &state, &ppid) == 2) return (pid_t)ppid;
    return -1;
}

static void kill_descendants(pid_t self) {
    DIR *d = opendir("/proc");
    if (!d) return;
    pid_t *pids = NULL, *ppids = NULL;
    size_t count = 0, cap = 0;
    struct dirent *de;
    while ((de = readdir(d))) {
        if (!isdigit((unsigned char)de->d_name[0])) continue;
        pid_t p = (pid_t)atoi(de->d_name);
        pid_t pp = parent_of(p);
        if (pp < 0) continue;
        if (count == cap) {
            cap = cap ? cap * 2 : 256;
            pids = (pid_t *)realloc(pids, cap * sizeof(pid_t));
            ppids = (pid_t *)realloc(ppids, cap * sizeof(pid_t));
        }
        pids[count] = p;
        ppids[count] = pp;
        count++;
    }
    closedir(d);
    unsigned char *mark = (unsigned char *)calloc(count, 1);
    int changed = 1;
    while (changed) {
        changed = 0;
        for (size_t i = 0; i < count; i++) {
            if (mark[i] || pids[i] == self) continue;
            if (ppids[i] == self) {
                mark[i] = 1;
                changed = 1;
                continue;
            }
            for (size_t j = 0; j < count; j++) {
                if (mark[j] && ppids[i] == pids[j]) {
                    mark[i] = 1;
                    changed = 1;
                    break;
                }
            }
        }
    }
    for (size_t i = 0; i < count; i++) {
        if (!mark[i]) continue;
#ifdef SYS_pidfd_open
        int pfd = (int)syscall(SYS_pidfd_open, pids[i], 0);
        if (pfd >= 0) {
            if (parent_of(pids[i]) == ppids[i]) {
                syscall(SYS_pidfd_send_signal, pfd, SIGKILL, NULL, 0);
            }
            close(pfd);
            continue;
        }
#endif
        if (parent_of(pids[i]) == ppids[i]) kill(pids[i], SIGKILL);
    }
    free(mark);
    free(pids);
    free(ppids);
}
#endif

int main(int argc, char **argv) {
    if (argc < 4) return 127;
    int pipe_fd = atoi(argv[1]);
    fcntl(pipe_fd, F_SETFD, FD_CLOEXEC);
    pid_t guard_pid = getpid();
#ifdef __linux__
    prctl(PR_SET_CHILD_SUBREAPER, 1, 0, 0, 0);
#endif
    int sp[2];
    if (pipe(sp) < 0) return 1;
    fcntl(sp[0], F_SETFD, FD_CLOEXEC);
    fcntl(sp[1], F_SETFD, FD_CLOEXEC);
    fcntl(sp[0], F_SETFL, O_NONBLOCK);
    fcntl(sp[1], F_SETFL, O_NONBLOCK);
    sig_w = sp[1];
    struct sigaction sa;
    memset(&sa, 0, sizeof(sa));
    sa.sa_handler = on_chld;
    sa.sa_flags = SA_RESTART;
    sigaction(SIGCHLD, &sa, NULL);

    pid_t child = fork();
    if (child < 0) return 127;
    if (child == 0) {
        signal(SIGCHLD, SIG_DFL);
#ifdef __linux__
        prctl(PR_SET_PDEATHSIG, SIGKILL, 0, 0, 0);
        if (getppid() != guard_pid) _exit(1);
#endif
        execvp(argv[3], argv + 3);
        fprintf(stderr, "%s: %s\n", argv[3], strerror(errno));
        _exit(127);
    }

    int has_code = 0, code = 1, gone = 0;
    for (;;) {
        int status;
        pid_t ended;
        while ((ended = waitpid(-1, &status, WNOHANG)) > 0) {
            if (ended == child) {
                has_code = 1;
                if (WIFEXITED(status)) code = WEXITSTATUS(status);
                else if (WIFSIGNALED(status)) code = 128 + WTERMSIG(status);
                else code = 1;
            }
        }
        if (ended < 0 && errno == ECHILD) break;
        if (!gone) {
            struct pollfd p = { pipe_fd, POLLIN, 0 };
            if (poll(&p, 1, 0) > 0 && (p.revents & (POLLIN | POLLHUP | POLLERR | POLLNVAL))) gone = 1;
        }
        if (gone || has_code) {
#ifdef __linux__
            kill_descendants(guard_pid);
#else
            if (gone) killpg(0, SIGKILL);
#endif
        }
        struct pollfd pfds[2];
        int nfds = 0;
        pfds[nfds].fd = sp[0]; pfds[nfds].events = POLLIN; pfds[nfds].revents = 0; nfds++;
        if (!gone) {
            pfds[nfds].fd = pipe_fd; pfds[nfds].events = POLLIN; pfds[nfds].revents = 0; nfds++;
        }
        int r = poll(pfds, nfds, gone ? 20 : 50);
        if (r > 0) {
            if (pfds[0].revents & POLLIN) {
                char drain[256];
                while (read(sp[0], drain, sizeof(drain)) > 0) {}
            }
            if (!gone && (pfds[1].revents & (POLLIN | POLLHUP | POLLERR | POLLNVAL))) gone = 1;
        }
    }
#ifndef __linux__
    signal(SIGTERM, SIG_IGN);
    killpg(0, SIGTERM);
#endif
    return has_code ? code : 1;
}
"""

_BIN_LOCK = threading.Lock()
_BIN_CACHE = {}


def _compile_cached(prefix, source):
    with _BIN_LOCK:
        if prefix in _BIN_CACHE:
            return _BIN_CACHE[prefix]
        digest = hashlib.sha256(source.encode()).hexdigest()[:12]
        target = Path(tempfile.gettempdir()) / f"{prefix}-{os.getuid()}-{digest}"
        if target.exists() and os.access(target, os.X_OK):
            _BIN_CACHE[prefix] = str(target)
            return str(target)
        cc = shutil.which("cc") or shutil.which("gcc")
        if not cc:
            _BIN_CACHE[prefix] = None
            return None
        tmp_c = target.with_suffix(f".{os.getpid()}.{secrets.token_hex(4)}.c")
        tmp_bin = target.with_suffix(f".{os.getpid()}.{secrets.token_hex(4)}.bin")
        result = None
        try:
            tmp_c.write_text(source)
            res = subprocess.run([cc, "-O2", "-s", "-o", str(tmp_bin), str(tmp_c)], capture_output=True)
            if res.returncode != 0:
                res = subprocess.run([cc, "-O2", "-o", str(tmp_bin), str(tmp_c)], capture_output=True)
            if res.returncode == 0:
                os.replace(tmp_bin, target)
                result = str(target)
        except OSError:
            pass
        finally:
            tmp_c.unlink(missing_ok=True)
            tmp_bin.unlink(missing_ok=True)
        _BIN_CACHE[prefix] = result
        return result


def client_binary():
    """Compile and cache the tiny C shim once per user+source hash, or None if cc is unavailable."""
    return _compile_cached("dev-skills-fake-cli", _CLIENT_C)


def guard_binary():
    """Compile and cache the fast C guard binary once per user+source hash, or None if cc is unavailable."""
    return _compile_cached("dev-skills-fake-guard", _GUARD_C)


def _recv_exact(conn, n):
    buf = bytearray()
    while len(buf) < n:
        chunk = conn.recv(n - len(buf))
        if not chunk:
            raise EOFError("client disconnected")
        buf.extend(chunk)
    return bytes(buf)


def _recv_u32(conn):
    return struct.unpack("!I", _recv_exact(conn, 4))[0]


def _recv_bytes(conn):
    n = _recv_u32(conn)
    return _recv_exact(conn, n) if n else b""


def _recv_str(conn):
    return _recv_bytes(conn).decode("utf-8", errors="surrogateescape")


class ExitCall(Exception):
    def __init__(self, code=0):
        self.code = code


class Call:
    """One invocation of a fake CLI handled inside the test process."""

    def __init__(self, conn, pid, ppid, script, cwd, args, env):
        self._conn = conn
        self.pid = pid
        self.ppid = ppid
        self.script = Path(script)
        self.cli = self.script.name
        self.cwd = cwd
        self.args = args
        self.env = env
        self._stdin = None
        self._execed = False

    def _send(self, op, data=b""):
        self._conn.sendall(op.encode("ascii") + struct.pack("!I", len(data)) + data)

    def stdin(self):
        if self._stdin is None:
            self._send("I")
            self._stdin = _recv_bytes(self._conn).decode("utf-8", errors="replace")
        return self._stdin

    def stdout(self, text):
        if text:
            self._send("O", text.encode("utf-8", errors="replace"))

    def stderr(self, text):
        if text:
            self._send("E", text.encode("utf-8", errors="replace"))

    def leave(self, pids_path):
        self._send("L", str(pids_path).encode("utf-8"))
        _recv_exact(self._conn, 1)

    def exec(self, chdir, command):
        parts = [str(chdir), *(str(c) for c in command)]
        payload = b"\0".join(p.encode("utf-8", errors="surrogateescape") for p in parts) + b"\0"
        self._send("R", payload)
        self._execed = True

    def sleep(self, seconds):
        """Sleep up to `seconds`, waking immediately if the client process is killed."""
        try:
            select.select([self._conn], [], [], seconds)
        except OSError:
            pass

    def exit(self, message=0):
        if isinstance(message, str):
            self.stderr(message + "\n")
            raise ExitCall(1)
        raise ExitCall(int(message))


class _Server:
    def __init__(self):
        self.sock_path = str(Path(tempfile.gettempdir()) / f"dev-skills-fake-{os.getpid()}-{secrets.token_hex(6)}.sock")
        try:
            os.unlink(self.sock_path)
        except FileNotFoundError:
            pass
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.bind(self.sock_path)
        self.sock.listen(128)
        self.lock = threading.Lock()
        self.routes = {}  # (bin_dir_resolved, cli_name) -> handler
        self.pool = ThreadPoolExecutor(max_workers=32)
        self.thread = threading.Thread(target=self._accept_loop, daemon=True)
        self.thread.start()
        atexit.register(self.close)

    def _accept_loop(self):
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            self.pool.submit(self._handle, conn)

    def _handle(self, conn):
        try:
            payload = _recv_bytes(conn)
            pos = 0

            def take_u32():
                nonlocal pos
                v = struct.unpack_from("!I", payload, pos)[0]
                pos += 4
                return v

            def take_str():
                nonlocal pos
                n = take_u32()
                s = payload[pos:pos + n].decode("utf-8", errors="surrogateescape")
                pos += n
                return s

            pid = take_u32()
            ppid = take_u32()
            script = take_str()
            cwd = take_str()
            argc = take_u32()
            args = [take_str() for _ in range(argc)]
            envc = take_u32()
            env = {}
            for _ in range(envc):
                entry = take_str()
                if "=" in entry:
                    k, v = entry.split("=", 1)
                    env[k] = v
            call = Call(conn, pid, ppid, script, cwd, args, env)
            key = (os.path.realpath(os.path.dirname(script)), os.path.basename(script))
            with self.lock:
                handler = self.routes.get(key)
            if handler is None:
                call.stderr(f"no fake handler for {script}\n")
                call._send("X", struct.pack("!I", 127))
                return
            code = 0
            try:
                result = handler(call)
                if isinstance(result, int):
                    code = result
            except ExitCall as exc:
                code = exc.code
            except SystemExit as exc:
                if isinstance(exc.code, str):
                    call.stderr(exc.code + "\n")
                    code = 1
                else:
                    code = int(exc.code or 0)
            except Exception as exc:
                call.stderr(f"fake {call.cli} error: {exc}\n")
                code = 1
            if not call._execed:
                call._send("X", struct.pack("!I", code & 0xFF))
        except (EOFError, OSError):
            pass
        finally:
            try:
                conn.close()
            except OSError:
                pass

    def register(self, bin_dir, name, handler):
        key = (os.path.realpath(str(bin_dir)), name)
        with self.lock:
            self.routes[key] = handler
        return key

    def unregister(self, key):
        with self.lock:
            self.routes.pop(key, None)

    def close(self):
        try:
            self.sock.close()
        except OSError:
            pass
        try:
            os.unlink(self.sock_path)
        except OSError:
            pass


_SERVER_LOCK = threading.Lock()
_SERVER = None


def _server():
    global _SERVER
    with _SERVER_LOCK:
        if _SERVER is None:
            _SERVER = _Server()
        return _SERVER


_TEMPLATES_LOCK = threading.Lock()
_TEMPLATES = {}


def template(key, builder):
    """Build a reusable fixture directory once per process and return its Path."""
    with _TEMPLATES_LOCK:
        path = _TEMPLATES.get(key)
        if path is not None:
            return path
        td = tempfile.TemporaryDirectory(prefix=f"dev-skills-tpl-{key}-")
        atexit.register(td.cleanup)
        root = Path(td.name).resolve()
        builder(root)
        _TEMPLATES[key] = root
        return root


def install(test_case, bin_dir, name, handler, fallback_script):
    """Install a fast fake CLI in `bin_dir / name`, falling back to `fallback_script` if cc is absent."""
    start_zygote()
    path = Path(bin_dir) / name
    binary = client_binary()
    if binary:
        srv = _server()
        key = srv.register(bin_dir, name, handler)
        test_case.addCleanup(srv.unregister, key)
        path.write_text(f"#!{binary}\n{srv.sock_path}\n")
        path.chmod(0o755)
        return True
    path.write_text(fallback_script)
    path.chmod(0o755)
    return False


# --- pre-warmed single-threaded zygote for fast synchronous script execution ---

_ROOT = Path(__file__).resolve().parent.parent
_SCRIPTS = {
    str((_ROOT / "skills/worktree/scripts/worktree.py").resolve()): "worktree",
    str((_ROOT / "skills/cross-review/scripts/cross_review.py").resolve()): "cross_review",
    str((_ROOT / "skills/ralph/scripts/ralph.py").resolve()): "ralph",
    str((_ROOT / "skills/ralph/scripts/issue_claim.py").resolve()): "issue_claim",
    str((_ROOT / "skills/factory/scripts/factory.py").resolve()): "factory",
    str((_ROOT / "skills/setup/scripts/setup_repo.py").resolve()): "setup_repo",
    str((_ROOT / "skills/setup/scripts/sandbox_check.py").resolve()): "sandbox_check",
}

_ZYGOTE_LOCK = threading.Lock()
_ZYGOTE_SOCK = None
_ZYGOTE_PID = None


def _zygote_main(sock):
    # Pre-import all scripts once in this single-threaded child process.
    for folder in ("skills/setup/scripts", "skills/worktree/scripts", "skills/cross-review/scripts",
                   "skills/ralph/scripts", "skills/factory/scripts"):
        p = str(_ROOT / folder)
        if p not in sys.path:
            sys.path.insert(0, p)
    import cross_review
    import daily
    import factory
    import issue_claim
    import ralph
    import sandbox_check
    import setup_repo
    import worktree

    modules = {
        "worktree": worktree,
        "cross_review": cross_review,
        "ralph": ralph,
        "issue_claim": issue_claim,
        "factory": factory,
        "setup_repo": setup_repo,
        "sandbox_check": sandbox_check,
    }
    # Signal ready.
    sock.sendall(b"R")

    while True:
        try:
            data = _recv_bytes(sock)
        except (EOFError, OSError):
            os._exit(0)
        mod_name, script, args, cwd, env, stdin_text = pickle.loads(data)
        in_r, in_w = os.pipe()
        out_r, out_w = os.pipe()
        err_r, err_w = os.pipe()
        pid = os.fork()
        if pid == 0:
            try:
                sock.close()
                os.close(in_w)
                os.close(out_r)
                os.close(err_r)
                os.dup2(in_r, 0)
                os.dup2(out_w, 1)
                os.dup2(err_w, 2)
                for fd in (in_r, out_w, err_w):
                    if fd > 2:
                        os.close(fd)
                sys.stdin = os.fdopen(0, "r", closefd=False)
                sys.stdout = os.fdopen(1, "w", closefd=False)
                sys.stderr = os.fdopen(2, "w", closefd=False)
                os.chdir(cwd)
                os.environ.clear()
                os.environ.update(env)
                tempfile.tempdir = None
                cross_review.TIMEOUT = float(os.environ.get("DEV_REVIEW_TIMEOUT", 900))
                cross_review.stopped = False
                cross_review.RUNNING.clear()
                ralph.POLL = float(os.environ.get("DEV_RALPH_POLL", 20))
                ralph.REVIEW_SECONDS = cross_review.TIMEOUT
                daily.POLL = ralph.POLL
                factory.WATCH_SCALE = float(os.environ.get("DEV_FACTORY_WATCH_SCALE", "1"))
                sys.argv = [script, *args]
                code = 0
                try:
                    modules[mod_name].main()
                except SystemExit as exc:
                    if exc.code is None:
                        code = 0
                    elif isinstance(exc.code, int):
                        code = exc.code
                    else:
                        print(exc.code, file=sys.stderr)
                        code = 1
                except BaseException:
                    traceback.print_exc(file=sys.stderr)
                    code = 1
                sys.stdout.flush()
                sys.stderr.flush()
                os._exit(code & 0xFF)
            except BaseException:
                os._exit(1)

        os.close(in_r)
        os.close(out_w)
        os.close(err_w)
        in_bytes = stdin_text.encode("utf-8") if stdin_text else b""
        in_pos = 0
        if not in_bytes:
            os.close(in_w)
            in_w = -1
        else:
            os.set_blocking(in_w, False)
        os.set_blocking(out_r, False)
        os.set_blocking(err_r, False)
        out_buf, err_buf = bytearray(), bytearray()
        open_r = [out_r, err_r]
        while open_r or in_w != -1:
            wlist = [in_w] if in_w != -1 else []
            rdy_r, rdy_w, _ = select.select(open_r, wlist, [])
            if in_w in rdy_w:
                try:
                    written = os.write(in_w, in_bytes[in_pos:in_pos + 65536])
                    in_pos += written
                    if in_pos >= len(in_bytes):
                        os.close(in_w)
                        in_w = -1
                except BrokenPipeError:
                    os.close(in_w)
                    in_w = -1
            for fd in list(rdy_r):
                try:
                    chunk = os.read(fd, 65536)
                except BlockingIOError:
                    continue
                if not chunk:
                    open_r.remove(fd)
                    os.close(fd)
                elif fd == out_r:
                    out_buf.extend(chunk)
                else:
                    err_buf.extend(chunk)
        _, status = os.waitpid(pid, 0)
        rc = os.waitstatus_to_exitcode(status)
        reply = pickle.dumps((rc, out_buf.decode("utf-8", errors="replace"), err_buf.decode("utf-8", errors="replace")))
        sock.sendall(struct.pack("!I", len(reply)) + reply)


def start_zygote():
    """Start the single-threaded fork zygote before any background threads exist."""
    global _ZYGOTE_SOCK, _ZYGOTE_PID
    if _ZYGOTE_SOCK is not None or not hasattr(os, "fork"):
        return
    if threading.active_count() > 1:
        return
    parent_s, child_s = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
    pid = os.fork()
    if pid == 0:
        parent_s.close()
        _zygote_main(child_s)
        os._exit(0)
    child_s.close()
    try:
        if _recv_exact(parent_s, 1) != b"R":
            raise EOFError
    except OSError:
        parent_s.close()
        os.waitpid(pid, 0)
        return
    _ZYGOTE_SOCK = parent_s
    _ZYGOTE_PID = pid

    def _stop():
        try:
            parent_s.close()
        except OSError:
            pass
        try:
            os.waitpid(pid, 0)
        except OSError:
            pass

    atexit.register(_stop)


def run_script(script, args, cwd, env, stdin=""):
    """Run one of the skill scripts via the pre-warmed fork zygote, or fall back to subprocess.run."""
    script_str = str(Path(script).resolve())
    mod_name = _SCRIPTS.get(script_str)
    if _ZYGOTE_SOCK is not None and mod_name and "PYTHONPATH" not in env:
        payload = pickle.dumps((mod_name, script_str, list(args), str(cwd), dict(env), stdin))
        with _ZYGOTE_LOCK:
            _ZYGOTE_SOCK.sendall(struct.pack("!I", len(payload)) + payload)
            rc, out, err = pickle.loads(_recv_bytes(_ZYGOTE_SOCK))
        return subprocess.CompletedProcess([sys.executable, script_str, *args], rc, out, err)
    return subprocess.run([sys.executable, str(script), *args], cwd=cwd, env=env,
                          input=stdin, capture_output=True, text=True)
