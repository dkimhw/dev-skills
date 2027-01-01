"""Where a job's temporary checkouts and test files go, if the operator chose a folder for them."""
import contextlib
import errno
import os
import signal
import tempfile
import time
from pathlib import Path

from basics import Stop, git, say  # first: it adds the folder the next one is in
import containment

NAME = "DEV_FACTORY_SCRATCH"


class Invalid(Stop):
    def __init__(self, chosen, reason):
        super().__init__(f"{NAME}={chosen} cannot be used: {reason}")
        self.report = f"{NAME} cannot be used: {reason}"


class Full(Invalid):
    reason = "scratch 0 job directories available, 1 required (no space left)"


def make_folder(chosen, prefix="factory-job-", make=containment.ScratchDirectory):
    def refuse(why):
        raise Invalid(chosen, why)
    if not os.path.isabs(chosen):
        refuse("it has to be an absolute path")
    try:
        os.stat(chosen)  # refuses `file/..`, which resolving lets through
        root = Path(chosen).resolve(strict=True)  # sandbox rules go by the real path
    except (FileNotFoundError, NotADirectoryError):
        refuse("it is not a folder that exists")
    except (OSError, RuntimeError) as error:  # such as links that go round in a circle
        refuse(getattr(error, "strerror", None) or "cannot resolve symbolic links")
    if not root.is_dir():
        refuse("it is not a folder that exists")
    if any(root.is_relative_to(hidden) for hidden in containment.HIDDEN):
        refuse("the sandboxes keep it hidden")
    try:
        # Codex lists neighbours along the path through home to hide them.
        home = Path.home().resolve()
        for parent in (root, *root.parents):
            if not parent.is_relative_to(home):
                break
            with os.scandir(parent):
                pass
        if containment.git_folder(root):
            refuse("it is inside a Git repository")
        return make(prefix=prefix, dir=root)
    except OSError as error:
        if error.errno == errno.ENOSPC:
            raise Full(chosen, error.strerror) from error
        refuse(error.strerror)


@contextlib.contextmanager
def uninterrupted():
    """An interrupt that comes meanwhile is acted on at the end."""
    came = []
    handlers = {number: signal.signal(number, lambda *got: came.append(got[0])) for number in (signal.SIGINT, signal.SIGTERM)}
    try:
        yield
    finally:
        for number, handler in handlers.items():
            signal.signal(number, handler)
        if came:
            signal.raise_signal(came[0])


def new_folder(prefix="factory-job-"):
    """One for a job, which the caller has to `remove`. None if no folder was chosen."""
    chosen = os.environ.get(NAME)
    return make_folder(chosen, prefix) if chosen else None


def forget_checkouts(root, folder):
    """A killed worker could not unregister its detached checkouts. Leave other jobs alone."""
    listing = git("worktree", "list", "--porcelain", "-z", cwd=root, check=False, raw=True)
    for record in (listing or "").split("\0\0"):
        path, *fields = record.split("\0")
        checkout = Path(path.removeprefix("worktree "))
        if "detached" in fields and checkout.is_relative_to(folder) and not os.path.lexists(checkout):
            # An interrupted add may leave Git's initialization lock.
            if git("worktree", "remove", "--force", "--force", str(checkout), cwd=root, check=False) is None:
                say(f"  Could not unregister temporary checkout {checkout}")


def remove(job, patience=0, repo=None):
    """Remove a job's folder, if there is one. For `patience` seconds a failure is tried again, since what a killed worker
    started may still be writing there while it is being stopped."""
    if not job:
        return
    end = time.monotonic() + patience
    with uninterrupted():
        while True:
            try:
                job.cleanup()  # does not follow links
                if repo:
                    forget_checkouts(repo, job.name)
                return
            except OSError as error:
                if time.monotonic() >= end:  # no reason to call the job itself failed
                    return say(f"  Temporary files were left in {job.name} ({error.strerror})")
            time.sleep(0.05)


@contextlib.contextmanager
def job_folder(given=None, prefix="factory-job-"):
    """A folder in the chosen one that takes the place of the temporary folder, here and in what is started from here, and
    is gone afterwards. One that was `given` is left to its owner. None if no folder was chosen."""
    if not given and not os.environ.get(NAME):
        yield None
        return
    before, cached, job = os.environ.get("TMPDIR"), tempfile.tempdir, None
    try:
        with uninterrupted():
            job = given or new_folder(prefix)
            os.environ["TMPDIR"] = tempfile.tempdir = job.name
        yield Path(job.name)
    finally:
        with uninterrupted():
            tempfile.tempdir = cached
            if before is None:
                os.environ.pop("TMPDIR", None)
            else:
                os.environ["TMPDIR"] = before
            if not given:
                remove(job)


def check(*, allow_full=False):
    """Raise if a folder was chosen that no job could use."""
    try:
        with job_folder():
            pass
    except Full:
        # A scheduler can wait for disk space before the first job.
        if not allow_full:
            raise
