"""Where a job's temporary checkouts and test files go, if the operator chose a folder for them."""
import contextlib
import os
import signal
import tempfile
import time
from pathlib import Path

from ralph import Stop, containment, say

NAME = "DEV_FACTORY_SCRATCH"


def make_folder(chosen):
    def refuse(why):
        raise Stop(f"{NAME}={chosen} cannot be used: {why}")
    if not os.path.isabs(chosen):
        refuse("it has to be an absolute path")
    try:
        os.stat(chosen)  # refuses `file/..`, which resolving lets through
        root = Path(chosen).resolve(strict=True)  # sandbox rules go by the real path
    except (FileNotFoundError, NotADirectoryError):
        refuse("it is not a folder that exists")
    except (OSError, RuntimeError) as error:  # such as links that go round in a circle
        refuse(getattr(error, "strerror", None) or error)
    if not root.is_dir():
        refuse("it is not a folder that exists")
    if any(root.is_relative_to(hidden) for hidden in containment.HIDDEN):
        refuse("the sandboxes keep it hidden")
    if containment.git_folder(root):  # from which a checkout without its own .git would be taken for a part of that one
        refuse("it is inside a Git repository")
    try:
        return tempfile.TemporaryDirectory(prefix="factory-job-", dir=root)
    except OSError as error:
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


def new_folder():
    """One for a job, which the caller has to `remove`. None if no folder was chosen."""
    chosen = os.environ.get(NAME)
    return make_folder(chosen) if chosen else None


def remove(job, patience=0):
    """Remove a job's folder, if there is one. For `patience` seconds a failure is tried again, since what a killed worker
    started may still be writing there while it is being stopped."""
    if not job:
        return
    end = time.monotonic() + patience
    with uninterrupted():
        while True:
            try:
                return job.cleanup()  # does not follow links
            except OSError as error:
                if time.monotonic() >= end:  # no reason to call the job itself failed
                    return say(f"  Temporary files were left in {job.name} ({error.strerror})")
            time.sleep(0.05)


@contextlib.contextmanager
def job_folder(given=None):
    """A folder in the chosen one that takes the place of the temporary folder, here and in what is started from here, and
    is gone afterwards. One that was `given` is left to its owner. None if no folder was chosen."""
    if not given and not os.environ.get(NAME):
        yield None
        return
    before, cached, job = os.environ.get("TMPDIR"), tempfile.tempdir, None
    try:
        with uninterrupted():
            job = given or new_folder()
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


def check():
    """Raise if a folder was chosen that no job could use."""
    with job_folder():
        pass
