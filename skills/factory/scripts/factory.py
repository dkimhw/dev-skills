#!/usr/bin/env python3
"""Take GitHub issues that a person labelled to a draft pull request.

  run     make one pass over the labelled issues, or over the ones named
  queue   submit NAME ISSUE for the next available worker
  cancel  withdraw a waiting request by name
  watch   keep polling GitHub until interrupted
  builder change who builds new work in `watch`, without restarting it
  status  show what a pass would do, and change nothing
  daily   `daily run` makes one unattended pass and reports it on the repo's report issue;
          `daily on`, `off` and `status` schedule that for each night

`ready-for-spec` gets a spec and tickets drafted, which then wait for approval. `ready-for-agent` gets
built. Only a person adds those two labels. Exit codes: 0 nothing needs a person, 2 something does,
1 stopped early, 130 interrupted.
"""
import argparse
import contextlib
import fcntl
import functools
import hashlib
import json
import multiprocessing
import os
import re
import signal
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from multiprocessing.connection import wait
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import build  # noqa: E402
import capacity  # noqa: E402
import scratch  # noqa: E402
import reasoning  # noqa: E402
from approval import AGENT, APPROVAL, MARK, ORIGINAL, SPEC, Approved, Missing, Untrusted, Withdrawn, login, visible  # noqa: E402
from build import PR_MARK, PROMPTS, SKILLS, TEXT, Build, checkout, choice, many, shape  # noqa: E402
from daily import Daily  # noqa: E402
from schedule import Schedule  # noqa: E402
from rework import Rework  # noqa: E402
from issue_claim import Busy, Claims, check_built, check_prs, children_of, merged_partial, recover_draft  # noqa: E402
from ralph import UNATTENDED, HandOver, RemoteError, Stop, agy_builder, containment, cross_review, ensure_claim_base, git, outage, plain, sandbox_check, say  # noqa: E402
from tracker import HUMAN, TrackerError, label_names, open_tracker  # noqa: E402

PREFLIGHT = shape(kind=choice("feature", "bug"), route=choice("build", "split", "send_back"), reason=TEXT)
DRAFT = shape(change_needed={"type": "boolean"}, spec=TEXT,
              tickets=many(shape(title=TEXT, body=TEXT, blocked_by=many({"type": "integer"}))),
              questions=many(shape(question=TEXT, recommendation=TEXT)),
              notes=TEXT, disputes=many(shape(id=TEXT, evidence=TEXT)))
MAX_COMMENT = 60000
REMOTE_TIMEOUT = 180
TROUBLE = (Stop, TrackerError, cross_review.Failure, OSError, subprocess.SubprocessError, json.JSONDecodeError)


def public(text):
    """A reason without the folders of this machine, which would show the user's name and change every time."""
    text = re.sub(r"\.? Its output is in \S+", "", text)
    return re.sub(r"(?<![\w:/.])/(?:[\w.@+-]+/)+[\w.@+-]*", "(a folder on this machine)", text)


def in_order(draft):
    """Usable tickets: at least one, each blocked only by earlier ones."""
    return not draft["change_needed"] or draft["spec"].strip() and draft["tickets"] and all(
        t["title"].strip() and "\n" not in t["title"].strip() and all(1 <= b < n for b in t["blocked_by"])
        for n, t in enumerate(draft["tickets"], 1))


class Jobs:
    """One ordered snapshot per clone. Never hold the submission lock during remote calls."""

    def __init__(self, folder):
        self.path = folder / "queue.json"
        self.activity = folder / "queue-active"

    def read(self):
        return json.loads(self.path.read_text()) if self.path.exists() else []

    @contextlib.contextmanager
    def edit(self):
        with self.path.with_suffix(".lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            jobs = self.read()
            yield jobs
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(jobs))
            tmp.replace(self.path)

    def submit(self, args):
        if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*", args.name):
            raise Stop("use letters, digits, dots, underscores or dashes for the job name")
        if not re.fullmatch(r"#?0*[1-9][0-9]*", args.issue):
            raise Stop("expected a positive issue number")
        number = args.issue.lstrip("#0")
        with self.edit() as jobs:
            if any(j["name"] == args.name for j in jobs):
                raise Stop(f"{args.name} is already in the queue")
            jobs.append(dict(id=uuid.uuid4().hex, name=args.name, number=number, submitted=time.time(),
                             reason="awaiting scheduler", builder=args.builder, model=args.model, effort=args.effort))
        self.show([number])

    def idle(self):
        try:
            with self.activity.open() as lock:
                fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
        except FileNotFoundError:
            pass
        return True

    def cancel(self, name):
        with self.edit() as jobs:
            for job in jobs:
                if job["name"] == name:
                    if "started" in job and not self.idle():
                        raise Stop(f"{name} already started")
                    jobs.remove(job)
                    return
            raise Stop(f"no waiting job named {name}")

    def update(self, job, reason=None, *, start=False, done=False):
        # The name may have been cancelled and reused while we polled GitHub.
        with self.edit() as jobs:
            for current in jobs:
                if current["id"] != job["id"]:
                    continue
                if done:
                    jobs.remove(current)
                elif start:
                    current["started"] = time.time()
                else:
                    current.pop("started", None)
                    current["reason"] = reason
                return True
        return False

    def recover(self, active=()):
        # The scheduler and its children all inherit the repository lock.
        for job in self.read():
            if "started" in job and job["number"] not in active:
                self.update(job, "interrupted, awaiting retry")

    def show(self, issues, describe=lambda number: None):
        position = 0
        jobs = self.read()
        idle = jobs and self.idle()
        for job in jobs:
            number = job["number"]
            if idle and "started" in job:
                job.pop("started")
                job["reason"] = "interrupted, awaiting scheduler"
            running = "started" in job
            if not running:
                position += 1
            if issues and number not in {n.lstrip("#0") for n in issues}:
                continue
            seconds = int(job.get("started", time.time()) - job["submitted"])
            state = "running" if running else f"waiting, position {position}, {job['reason']}"
            print(f"{job['name']} #{number} {state}, waited {seconds}s")
            describe(number)
        return jobs


class Selection:
    """Who `watch` has build new work. One choice per clone, which every linked worktree shares."""

    def __init__(self, folder):
        self.path = folder / "builder.json"

    def read(self):
        """(builder, model), each None if nothing was chosen."""
        try:
            saved = json.loads(self.path.read_text())
        except FileNotFoundError:
            return None, None
        return saved["builder"], saved["model"]

    def save(self, builder, model):
        self.edit(lambda *_: (builder, model))

    def edit(self, change):
        """Save what `change` makes of the builder and model that are saved now, and return it. No other choice comes in between."""
        with self.path.with_suffix(".lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            builder, model = change(*self.read())
            # Replaced in one step, so that a reader never sees a builder with the model of another.
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps({"builder": builder, "model": model}))
            tmp.replace(self.path)
        return builder, model


def in_words(builder, model):
    """A builder and its model in words."""
    if not builder:
        return "automatic, claude or codex" + (f", model {model}" if model else "")
    return f"{builder}, " + (f"model {model}" if model else "its default model")


class Factory(Rework):
    job = None  # the named request being worked on, whose settings come before the defaults
    marker = None  # the open `.running` file of the issue being worked on
    automatic = None  # if no builder was named for this build: the model that was asked for

    def __init__(self, args):
        self.args = args
        self.root = Path(git("worktree", "list", "--porcelain", cwd=os.getcwd()).splitlines()[0].split(" ", 1)[1])
        config = self.root / "docs/agents/issue-tracker.md"
        if config.exists() and re.search(r"^#.*local", config.read_text().split("\n", 1)[0], re.I):
            raise Stop("this repo keeps its tickets in local files, and the factory works from GitHub issues. Use ralph")
        self.names = label_names(self.root)
        self.folder = containment.git_folder(self.root) / "dev-factory"
        self.folder.mkdir(exist_ok=True)
        self.jobs = Jobs(self.folder)
        self.selection = Selection(self.folder)
        self.waits = capacity.Waits(self.folder)
        self.remote_timeout = REMOTE_TIMEOUT if args.command in UNATTENDED else None
        self.held = {}  # pull requests that rework was not allowed to touch, and why
        self.busy = {}  # issues this process stopped on because someone else has them, and why
        self.reading = False  # whether only a report is being written, which fetches nothing
        self.blocked = False  # whether the issue just worked on is someone else's for now
        self.room = None  # the daily run's caps, which `run` and `watch` do not have
        self.stopped = self.step = None  # why the last issue stopped the pass, and what was to be done with it

    # --- what is known about an issue ----------------------------------------------

    def load(self, number):
        path = self.folder / f"{number}.json"
        self.state = json.loads(path.read_text()) if path.exists() else {}

    def save(self):
        temporary = self.folder / f"{self.number}.tmp"
        temporary.write_text(json.dumps(self.state, indent=2))
        temporary.replace(self.folder / f"{self.number}.json")

    def look(self, number, label=AGENT):
        self.number = str(number)
        self.complete = False
        self.issue = None
        self.load(self.number)
        self.tracker = Approved(self.root, self.number, label)
        self.issue = self.tracker.fetch(self.number)

    def approved(self, label):
        """When the approver gave this label. Raises if they did not, or if someone changed the issue since."""
        self.tracker.label = label
        since = self.tracker.approved_at(self.issue)
        self.tracker.unchanged(self.issue, since)
        return since

    # --- writing to GitHub ------------------------------------------------------------

    def name(self, label):
        return self.names.get(label, label)

    def gh(self, *args, **more):
        return self.tracker.gh(*args, **more)

    def label(self, add, *remove):
        """The two labels that stand for a person's decision are only ever removed here."""
        if add not in (APPROVAL, HUMAN, None):
            raise ValueError(f"the factory never adds {add}")
        gone = [self.name(label) for label in remove if label in self.issue["labels"]]
        if add:
            self.gh("label", "create", self.name(add), "--description",
                    {APPROVAL: "Spec and tickets are waiting for approval", HUMAN: "Stopped; needs a person"}[add], check=False)
        if add or gone:
            self.gh("issue", "edit", self.number, *(["--add-label", self.name(add)] if add else []),
                    *(["--remove-label", ",".join(gone)] if gone else []))

    def comment(self, text):
        """Returns the new comment's id."""
        url = self.gh("issue", "comment", self.number, "--body-file", "-", text=f"{MARK}\n{text}").strip().splitlines()[-1]
        self.state["here"] = True  # so its comments are not taken for another machine's
        return int(url.rsplit("-", 1)[1])

    def progress(self, text):
        """One comment that is kept up to date. Not worth stopping for if it fails."""
        body = f"{MARK}\n**Factory:** {text}"
        if self.state.get("said") == body:
            return
        try:
            if self.state.get("comment"):
                self.gh("api", "-X", "PATCH", f"repos/{self.tracker.repo}/issues/comments/{self.state['comment']}", "-F", "body=@-", text=body)
            else:
                self.state["comment"] = self.comment(body.removeprefix(f"{MARK}\n"))
            self.state["said"] = body
        except TrackerError as error:
            say(f"  The progress comment could not be written: {error}")
        self.save()

    def hand_over(self, text, *remove):
        """Kept until GitHub has it, so a failure is repeated on the next pass."""
        if pin := self.state.get("pinned"):
            pin["automatic"] = None  # a clean handover still belongs to the builder that started it
        self.state["handover"] = {"text": text, "remove": list(remove)}
        self.state["building"] = False  # it gives up its place under the review cap
        self.save()
        self.deliver()

    def deliver(self):
        if waiting := self.state.get("handover"):
            if not waiting.get("told"):
                waiting["told"] = self.comment(waiting["text"])
                self.save()
            self.label(HUMAN, *waiting["remove"])
            say(f"  Needs you: {waiting['text'].splitlines()[0]}")
            self.state["handover"] = None
            self.save()

    # --- who builds --------------------------------------------------------------------

    def switch(self):
        """Change who builds new work. The watcher reads the choice when it starts something, so nothing running notices."""
        cli = self.args.builder
        for name in ("checks", cli):
            good, why = sandbox_check.check(name)
            if not good:
                raise Stop(f"{self.unswitched()}. The sandbox for {name} does not work: {why}. See setup")
        if not cross_review.logged_in(cli):
            raise Stop(f"{self.unswitched()}. {cli} is not logged in")
        self.selection.save(cli, self.args.model)
        print(f"Builder for new work: {in_words(cli, self.args.model)}. What has started keeps its builder")

    def unswitched(self):
        return f"not switched to {self.args.builder}, so new work still goes to: {in_words(*self.selection.read())}"

    def pinned(self, number):
        """What this issue's build started with, or None if there is no build. One author, so that it is known who may review it."""
        try:
            path, ralph = self.folder / f"{number}.json", self.folder.parent / "dev-ralph" / number / "state.json"
            pin = (json.loads(path.read_text()) if path.exists() else {}).get("pinned")
            saved = json.loads(ralph.read_text()) if ralph.exists() else {}
            branch, author, used = saved.get("branch"), saved.get("author"), saved.get("model")
        except (ValueError, AttributeError):
            return None  # the check of who owns the issue says so
        if branch and git("rev-parse", "--verify", "-q", f"refs/heads/{branch}", cwd=self.root, check=False) is None:
            return None  # it was deleted to start over
        if pin and branch:
            if author != "agy" and not pin.get("resolved") and used and author == pin["builder"]:  # what ralph recorded is exact, and an alias is not
                return {**pin, "model": used, "resolved": True}
            return pin
        if author and (branch or git("for-each-ref", f"refs/heads/{number}-*", cwd=self.root)):  # started by ralph, or before pins
            return {"builder": author, "model": None if author == "agy" else used, "effort": None, "resolved": bool(used)}
        return None

    def pin(self):
        ralph = self.builder
        self.state["pinned"] = {"builder": ralph.builder, "model": ralph.chosen_model, "effort": getattr(ralph.args, "effort", None),
                                "resolved": bool(ralph.fixed),  # whether the model is the exact one, and not an alias or a default
                                "automatic": None if ralph.settled else self.automatic, "base": ralph.base, "branch": ralph.branch}
        self.save()

    def choice(self):
        """The builder, model and effort for what is about to start, or to go on, on this issue."""
        builder, model = self.selection.read() if self.args.command == "watch" else (self.args.builder, self.args.model)
        job = self.job or {"builder": None, "model": None, "effort": None}
        if job["builder"]:
            builder, model = job["builder"], None
        # A Neon model ID and effort select the same tier. Only combine options
        # from the same source so explicit contradictions still fail validation.
        if builder == "agy" and job["effort"]:
            model = None
        model, effort = job["model"] or model, job["effort"]
        pin = self.pinned(self.number)
        if not pin:
            self.automatic = None if builder else {"model": model}
            return {"builder": builder, "model": model, "effort": effort}
        self.automatic = pin.get("automatic")
        if self.automatic and not pin.get("resolved") and not Build.has_work(self.root, pin["base"], pin["branch"]):  # it may still go to either, as on its first try
            pin = {"builder": None, "model": self.automatic["model"], "effort": pin["effort"]}
        # Automatic selection only considers Claude and Codex. Its queued
        # options cannot change a Neon pin unless the job names agy.
        same = builder == pin["builder"] or (builder is None and pin["builder"] != "agy")
        if pin["builder"] == "agy" and same and (job["model"] or effort):
            return {"builder": "agy", "model": job["model"], "effort": effort}
        if not same or model not in (None, pin["model"]):
            say(f"  Going on with {in_words(pin['builder'], pin['model'])}, which this build started with")
        return {"builder": pin["builder"], "model": pin["model"], "effort": effort if effort and same else pin["effort"],
                "resolved": pin.get("resolved", False)}

    def note_builder(self):
        """For `status`, in the file whose lock says that this worker is alive."""
        self.marker.seek(0)
        self.marker.truncate()
        self.marker.write(json.dumps({"builder": self.builder.builder, "model": self.builder.chosen_model}))
        self.marker.flush()

    def show_builder(self, number):
        """Who works on an issue, or goes on with it later."""
        found = self.pinned(number)
        if self.worker_status(number) == "running":
            with contextlib.suppress(FileNotFoundError, ValueError):  # it has only just started, or ended
                found = json.loads((self.folder / f"{number}.running").read_text())
        if found:
            print(f"   Builder: {in_words(found['builder'], found['model'])}")

    # --- deciding ----------------------------------------------------------------------

    def next_step(self, claims=None):
        try:
            try:
                step, why = self.request()
            except Untrusted:
                self.check_ownership(claims)  # a handover also changes the issue
                raise
            if step == "done":
                self.complete = True
                return "wait", why
            if step != "wait":
                self.check_ownership(claims)
            return step, why
        except Busy as error:
            self.blocked = True
            return "wait", str(error)

    def refresh_ownership(self):
        self.issue = self.tracker.fetch(self.number)
        if self.issue["state"] != "OPEN":
            raise Busy(f"#{self.number} is closed")
        self.check_ownership(self.claims)

    def check_ownership(self, claims):
        children = children_of(self.tracker, self.issue)
        issues = [self.issue] + [child for child in children if child["state"] == "OPEN"]
        numbers = [str(raw["number"]) for raw in issues]
        state = self.folder.parent / "dev-ralph" / self.number / "state.json"
        try:
            saved = json.loads(state.read_text()) if state.exists() else {}
            own = recover_draft(state.parent, self.tracker, saved)
        except (ValueError, AttributeError):
            raise Busy(f"Check the damaged Ralph state for #{self.number}")
        # A scheduler probe releases immediately. A worker holds through publication.
        context = contextlib.nullcontext(claims) if claims is not None else Claims(self.root, self.args.base)
        with context as owner:
            if claims is None:
                owner.inspect(numbers)
            else:
                owner.reserve(numbers)
            if self.args.base:
                ensure_claim_base(owner, read_only=self.args.command == "status" or self.reading, timeout=REMOTE_TIMEOUT)
            built = owner.check_worktrees(self.number)
            branch = owner.draft_branch(self.issue, saved.get("after_pr")) if own else None
            for raw in issues:
                check_prs(raw, own, owner.base, branch)
            if owner.checkout and merged_partial(built, children, own, branch, owner.checkout["head"], owner.base):
                return  # Ralph starts the remaining tickets on a new branch from the updated base.
            check_built(built, [{"id": str(t["number"]), "closed": t["state"] == "CLOSED"}
                                for t in children or [self.issue]])

    def request(self):
        """Return (what to do, why). Reads only."""
        labels, draft = self.issue["labels"], self.state.get("draft")
        if self.issue["state"] != "OPEN":
            return "done", "it is closed"
        if self.state.get("handover"):
            return "deliver", "GitHub was not told yet that it stopped"
        if HUMAN in labels:
            return "wait", f"it needs you; remove `{self.name(HUMAN)}` when you have answered"
        if not {AGENT, SPEC} & set(labels) and not (draft and APPROVAL in labels):
            return "wait", "it has no label that asks for work"
        if not self.state.get("here") and not self.args.take_over and any(
                MARK in c["body"] and self.tracker.can_write(login(c["author"])) for c in self.issue["comments"]["nodes"]):
            return "wait", "a factory on another machine has worked on it; use --take-over if that one has stopped"
        if draft and not draft.get("published"):
            if draft.get("unlabelled"):
                return "relabel", "GitHub did not take the labels for the draft"
            if AGENT in labels:
                since = self.approved(AGENT)
                if since <= draft["posted"]:
                    return "wait", f"`{self.name(AGENT)}` is older than the draft; remove it and add it again to approve"
                self.untouched(draft)
                if reason := self.held_back():
                    return "wait", reason
                return "publish", "the draft is approved"
            if self.tracker.said(self.issue, draft["heard"]) or self.reworded(draft):
                return "draft", "there are comments on the draft, or you changed the description"
            return "wait", "the draft waits for your approval"
        if SPEC in labels and not draft:
            self.approved(SPEC)
            if reason := self.room and self.room.draft_held(int(self.number)):
                return "wait", reason
            return "draft", "a spec is asked for"
        if AGENT not in labels:
            return "wait", f"its spec is published; `{self.name(AGENT)}` builds it"
        since = self.approved(AGENT)
        if self.state.get("done") == since:
            return "done", f"it is built: {self.state['url']}"
        if reason := self.held_back() or self.unadopted() or self.no_room(since):
            return "wait", reason
        return "build", "it is approved"

    def draft_url(self, number, tracker=None):
        """The pull request ralph opened for this issue, which the factory's own state learns of only when ralph returns."""
        folder = self.folder.parent / "dev-ralph" / str(number)
        try:
            saved = json.loads((folder / "state.json").read_text()) if (folder / "state.json").exists() else {}
            return recover_draft(folder, tracker or self.tracker, saved)
        except (ValueError, AttributeError):
            return None  # the check of who owns the issue says so

    def unadopted(self):
        """Why the daily run does not resume this build, or None: its open draft does not carry the factory's mark."""
        if self.args.command != "daily" or not (url := self.draft_url(self.number)):
            return None
        found = json.loads(self.gh("pr", "view", url, "--json", "state,body"))
        if found["state"] == "OPEN" and PR_MARK not in found["body"]:
            return f"its draft {url} does not carry the factory's mark, so the daily run does not resume it"
        return None

    def no_room(self, since):
        """Why the caps keep an approved issue from being built now, or None."""
        if not self.room:
            return None
        if reason := self.room.build_held(int(self.number), self.state.get("url") or self.draft_url(self.number)):
            return reason
        return self.room.draft_held(int(self.number)) if self.to_split(since) else None

    def to_split(self, since):
        """Whether the last pre-flight, still current, found that building this means drafting a spec first."""
        found = self.state.get("preflight") or {}
        if self.issue["subIssues"]["nodes"] or found.get("route") != "split" or found.get("kind") == "bug":
            return False
        return found["for"] == self.seen(since, self.tracker.plain_issue(self.issue))

    @staticmethod
    def seen(since, issue):
        """What a pre-flight's answer rests on."""
        return hashlib.sha256(json.dumps([since, issue["title"], issue["body"], "bug" in issue["labels"], issue["comments"]]).encode()).hexdigest()

    def held_back(self):
        """Why an approved issue is not built now, or None."""
        parent = self.issue["parent"]
        if parent and AGENT in self.tracker.fetch(parent["number"])["labels"]:
            return f"it is a ticket of #{parent['number']}, which is built as a whole"
        blockers = [b["id"] for b in self.tracker.plain_issue(self.issue)["blockers"] if not b["closed"]]
        return "it is blocked by " + ", ".join(open_ref(b) for b in blockers) if blockers else None

    def reworded(self, draft):
        """Whether the approver changed the request since the draft. Changes by others are left out."""
        if self.issue["body"].replace("\r\n", "\n").strip() == draft.get("wrote"):  # it was stopped just after replacing it
            draft["described"] = True
        edits = self.issue["userContentEdits"]["nodes"]
        return bool(edits) and not draft.get("described") and login(edits[0]["editor"]) == self.tracker.approver \
            and self.issue["body"] != draft["request"]["body"]

    def untouched(self, draft):
        """What gets built is what the factory wrote, so an edited draft would not be what was approved."""
        comment = next((c for c in self.issue["comments"]["nodes"] if c["databaseId"] == draft["comment"]), None)
        if not comment or comment["lastEditedAt"]:
            raise Untrusted("the comment with the draft was edited or removed after it was posted, so it is unclear what was approved. "
                            f"Remove `{self.name(AGENT)}` and say in a new comment what should change")
        return comment

    # --- a pass --------------------------------------------------------------------------

    def candidates(self):
        if self.args.issues:
            return [n.lstrip("#0") or "0" for n in self.args.issues]
        found = set()
        labels = (SPEC, AGENT, APPROVAL)
        if self.args.command == "status":
            labels += (HUMAN,)
            found.update(int(n) for n in self.marked() if self.worker_status(n) == "running")
        for label in labels:
            tracker = Approved(self.root, "1")
            limit = 500
            while True:
                rows = json.loads(tracker.gh("issue", "list", "--state", "open", "--label", self.name(label),
                                             "--limit", str(limit), "--json", "number"))
                found.update(row["number"] for row in rows)
                if len(rows) < limit or self.args.command == "run":
                    break
                limit *= 2  # gh paginates up to the requested limit
        return [str(n) for n in sorted(found)]

    def marked(self):
        return [path.stem for path in self.folder.glob("*.running") if path.stem.isdigit()]

    def worker_status(self, number):
        # A marker may survive a crash. Only a live worker holds the lock.
        try:
            with (self.folder / f"{number}.running").open() as marker:
                fcntl.flock(marker, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            return "running"
        except FileNotFoundError:
            return None
        return "stopped"

    def status(self, number):
        worker = self.worker_status(number)
        if worker == "running":
            return worker, "worker active"
        try:
            step, why = self.next_step()
        except (Untrusted, Withdrawn) as error:
            return "waiting", str(error)
        except TrackerError as error:
            return "stopped", str(error)
        if HUMAN in self.issue["labels"]:
            return "stopped", why
        if step == "wait":
            return "waiting", why
        if worker or self.state.get("paused"):
            return "stopped", f"next step: {step}, {why}"
        return step, why

    def show(self):
        print(f"Builder for new work: {in_words(*self.selection.read())}")
        jobs = self.jobs.show(self.args.issues, self.show_builder)
        named = {job["number"] for job in jobs}
        running = {job["number"] for job in jobs if "started" in job}
        delayed = self.waits.current()
        for number, (since, reason) in delayed.items():
            if not self.args.issues or number in {n.lstrip("#0") for n in self.args.issues}:
                print(f"#{number} waiting: {reason}, waited {int(time.time() - since)}s")
                self.show_builder(number)
        code = 0
        try:
            numbers = self.candidates()
        except TROUBLE as error:
            print(f"Cannot list issues: {error}")
            for number in self.marked():
                if state := self.worker_status(number):
                    print(f"#{number}: {state} (local status only)")
                    self.show_builder(number)
            return 1
        for number in numbers:
            if number in delayed or number in running or (number in named and self.worker_status(number) != "running"):
                continue
            try:
                self.look(number)
            except Missing as error:
                print(f"#{number}: skipped ({error})")
                continue
            except TROUBLE as error:
                print(f"#{number}: {self.worker_status(number) or 'stopped'} ({error})")
                self.show_builder(number)
                code = 1
                continue
            step, why = self.status(number)
            print(f"#{number} {self.issue['title']}: {step} ({why})")
            self.show_builder(number)
            if (self.state.get("paused") or {}).get("reason"):
                print(f"   Last stopped by: {self.state['paused']['reason']}")
            private = Path.home() / ".local/state/dev-factory"
            if found := list(private.glob(f"{self.root.name}-*/{number}/scenarios.json")):
                print(f"   Acceptance scenarios: {found[0]}")
        if not numbers and not named and not delayed:
            print("No open issue has a label that asks for work")
        return code

    def run(self):
        scratch.check(allow_full=True)
        capacity.budgets()
        with open(self.folder / "lock", "w") as lock, self.jobs.activity.open("a") as activity:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise Stop("another factory is working in this repo")
            if git("remote", "get-url", "origin", cwd=self.root, check=False) is None:
                raise Stop("there is no GitHub repository to work from")
            git("worktree", "prune", cwd=self.root)
            self.jobs.recover()
            # Only queue consumers hold this marker. Brief status probes must
            # never contend with the nonblocking repo lock, even during daily.
            fcntl.flock(activity, fcntl.LOCK_EX)
            if self.args.command == "watch":
                self.start_selection()
                return Watch(self).run()
            git("fetch", "--quiet", "origin", cwd=self.root)
            sandbox_check.check = functools.lru_cache(sandbox_check.check)  # once per pass is enough
            worst = 0
            numbers = self.candidates()
            if not numbers:
                say("No open issue has a label that asks for work")
            scheduler = Watch(self)
            attempted = set()
            while True:
                jobs = self.jobs.read()
                self.waits.clear({j["number"] for j in jobs})
                pending = [(j["number"], j) for j in jobs if j["id"] not in attempted]
                result = scheduler.dispatch(pending)
                if result is None:
                    # A queued request only shadows a run target while it exists.
                    # Submissions and cancellations can race the GitHub checks.
                    ids = [j["id"] for j in jobs]

                    def queue_changed():
                        return [j["id"] for j in self.jobs.read()] != ids

                    if queue_changed():
                        continue
                    if scheduler.delayed:
                        self.wait_for_capacity(scheduler.delayed, queue_changed)
                        continue
                    queued = {j["number"] for j in jobs}
                    number = next((n for n in numbers if n not in queued), None)
                    if number is None:
                        break
                    code = self.try_work(number, queue_changed)
                    if code is None:
                        continue
                    numbers.remove(number)
                else:
                    job, code = result
                    attempted.add(job["id"])
                    numbers = [n for n in numbers if n != job["number"]]
                worst = max(worst, code)
                if code == 1:  # the cause is likely to stop the next one too
                    return 1
            return worst

    def start_selection(self):
        """What `watch` was started with becomes the choice, until `builder` changes it. Without that the saved one stands."""
        def started_with(builder, model):
            if self.args.builder:
                builder, model = self.args.builder, self.args.model
            elif self.args.model:
                model = self.args.model
            if problem := agy_builder.refused(argparse.Namespace(**{**vars(self.args), "builder": builder, "model": model})):
                raise Stop(problem)
            return builder, model

        if self.args.builder or self.args.model:
            builder, model = self.selection.edit(started_with)
        else:
            builder, model = started_with(*self.selection.read())
        say(f"Builder for new work: {in_words(builder, model)}")

    def wait_for_capacity(self, delayed, changed):
        def refresh(reason):
            self.waits.report(dict.fromkeys(self.waits.waiting, reason))
            if all(previous == reason for previous in delayed.values()):
                return
            with self.jobs.edit() as jobs:
                for job in jobs:
                    if job["id"] in delayed:
                        job["reason"] = delayed[job["id"]] = reason
        reason = next(iter(delayed.values()))
        refresh(reason)
        capacity.pause(reason, changed, refresh)

    def run_job(self, job, folder=None):
        # A fresh Factory keeps a one-shot run's defaults intact for the next issue.
        worker = Factory(argparse.Namespace(**vars(self.args)))
        worker.job = job
        code = worker.work_on(job["number"], folder=folder)
        finished = worker.complete or (code in (0, 2) and worker.step not in (None, "wait", "withdrawn")
                                       and not worker.blocked)
        self.jobs.update(job, "awaiting retry", done=finished)
        return code

    def try_work(self, number, changed, upkeep=None):
        """Handle holds and handovers even under pressure. Release claims before waiting."""
        reason = capacity.shortage()
        if not reason:
            try:
                return self.work_on(number, upkeep)
            except scratch.Full:
                reason = scratch.Full.reason

        self.blocked = False
        with Claims(self.root, self.args.base) as self.claims:
            code = self.process(number, upkeep, check_only=True)
        if code is None:
            self.waits.defer(number, reason, changed)
        else:
            self.waits.report({})
        return code

    def work_on(self, number, upkeep=None, folder=None):
        marker = self.folder / f"{number}.running"
        resumed, self.blocked = marker.exists(), False
        with scratch.job_folder(folder) as self.scratch, marker.open("w") as self.marker, Claims(self.root, self.args.base) as self.claims:
            fcntl.flock(self.marker, fcntl.LOCK_EX)
            if self.args.command != "watch":
                self.waits.report({})
            code = self.process(number, upkeep)
            # Unfinished work that someone else has for now keeps its place at the front of the daily queue.
            building = self.state.get("building")
            unfinished = self.args.command == "daily" and (self.blocked and (resumed or building) or upkeep and resumed and building)
            if code != 1 and not unfinished:
                marker.unlink()
            return code

    def process(self, number, upkeep=None, *, check_only=False):
        """Return the issue exit code, or None if ready but waiting for capacity."""
        try:
            try:
                self.look(number)
            except Missing as error:
                say(f"#{number}: skipped, because {error}")
                return 2
            say(f"#{number} {plain(self.issue['title'])}")
            if upkeep:  # a pull request and what was said on it, which comes before what the issue's labels ask for
                request, found = upkeep
                if why := self.no_rework(request):
                    self.held[request["url"]] = why
                    say(f"  Not touched: {why}")
                    return 0
                if check_only:
                    return None
                self.step = "rework"
                say(f"  Rework: {len(found)} comment(s) on {request['url']}" if found else f"  Merge the base into {request['url']}")
                code = self.rework(request, found) if found else self.merge(request)
            else:
                step, why = self.next_step(self.claims)
                if check_only and step != "wait":
                    return None
                self.step = step
                say(f"  {step.capitalize()}: {why}")
                code = {"wait": lambda: 0, "deliver": lambda: self.deliver() or 2, "draft": self.draft, "relabel": self.relabel,
                        "publish": self.publish, "build": self.build}[step]()
        except Busy as error:
            say(f"  Stopped: {error}")
            self.blocked = True
            if upkeep:
                self.held[upkeep[0]["url"]] = str(error)  # for the report, and so no merge is tried either
            else:
                self.busy[number] = str(error)  # the check before dispatch may not see this one
            if self.state.get("comment") and not upkeep:  # nothing about the build changed, so its comment stands
                self.progress(f"stopped. {plain(str(error))} Review the branch before continuing.")
            # A worker-only conflict may still look ready to the scheduler. Back off this issue.
            return 1 if self.args.command == "watch" else 2
        except Withdrawn as error:
            self.step = "withdrawn"
            say(f"  Not worked on: {error}")
            if upkeep:
                self.held[upkeep[0]["url"]] = str(error)
            elif self.state.get("comment"):
                self.progress(f"stopped, because {plain(str(error))}. The work so far is kept.")
            return 0
        except (Untrusted, HandOver) as error:
            self.hand_over(f"The factory stopped on this issue.\n\n{plain(public(str(error)))}\n\nWhen that is settled, remove "
                           f"`{self.name(HUMAN)}`.")
            return 2
        except TROUBLE as error:
            retry = self.args.command in UNATTENDED and outage(error)
            return self.pause(str(error) or type(error).__name__, retry)
        waited = self.args.command == "daily" and self.step == "wait"  # which says nothing about an earlier failure
        if code != 1 and not waited and not (upkeep and self.state.get("building")) and self.state.get("paused"):
            self.state["paused"] = None
            self.save()
        return code

    def pause(self, reason, retry):
        """Keep the cause visible. Only a temporary outage gets more than one retry."""
        say(f"  Stopped: {reason}")
        reason = public(reason)
        first = reason.splitlines()[0]
        self.stopped = ("outage" if retry else "failed", first)
        if not retry and self.issue and (self.state.get("paused") or {}).get("reason") == first:
            self.state["paused"] = None
            try:
                self.hand_over(f"The factory stopped twice on this issue for the same reason.\n\n{plain(reason)}\n\nThe work so far is kept. "
                               f"When that is settled, remove `{self.name(HUMAN)}`.")
                self.stopped = ("handed over", first)
            except TrackerError as error:
                say(f"  GitHub could not be told: {error}")
            return 1
        self.state["paused"] = {"reason": first}
        self.save()
        if self.issue and self.state.get("comment"):
            self.progress(f"paused. {plain(first)} The next pass continues.")
        return 1

    # --- drafting ---------------------------------------------------------------------------

    def ralph(self):
        """Ralph for this issue, with the base branch, its config and a builder settled."""
        choice = self.choice()
        resolved = choice.pop("resolved", False)
        options = {**vars(self.args), **choice, "spec": self.number, "ticket": None}
        self.builder = Build(argparse.Namespace(**options))
        self.builder.fixed = choice["model"] if resolved else None
        self.builder.scratch = self.scratch
        if self.remote_timeout:
            self.builder.remote_timeout = self.remote_timeout
        self.builder.configure()
        self.note_builder()
        self.builder.chosen = self.note_builder
        return self.builder

    def ask(self, prompt, schema, folder, good=lambda answer: True):
        return self.builder.consult(prompt, schema, folder, good, phase="plan" if schema is DRAFT else "assess")

    def draft(self, why=""):
        """Write a spec and tickets, have them cross-reviewed, and post them for approval."""
        if self.issue["subIssues"]["nodes"]:
            raise HandOver(f"It already has tickets, so there is no spec to draft. Label it `{self.name(AGENT)}` to build them.")
        old = self.state.get("draft")
        comments = self.tracker.said(self.issue, old["heard"] if old else ())
        # Not the time the draft is posted: someone may comment while it is being written.
        heard = self.tracker.heard(self.issue)
        # After the first draft the request is taken from here, so that later edits by others change nothing.
        request = old["request"] if old and not self.reworded(old) else {"title": self.issue["title"], "body": self.issue["body"]}
        self.ralph()
        self.progress("drafting a spec and tickets." if not old else "revising the draft.")
        rules = {name: (SKILLS / f"{name}/SKILL.md").read_text() for name in ("spec", "tickets")}
        prompt = (PROMPTS / "draft.md").read_text()
        prompt += "\n\n## The spec's form\n" + rules["spec"].split("## Template", 1)[1]
        prompt += "\n\n## How to cut tickets\n" + rules["tickets"].split("## 1. Draft", 1)[1].split("## 2.", 1)[0]
        prompt += "\n\n## A ticket's body\n\n```markdown\n" + rules["tickets"].split("```markdown\n", 1)[1].split("```", 1)[0] + "```"
        prompt += cross_review.fenced("The request", f"# {visible(request['title'])}\n\n{visible(request['body'])}")
        if comments:
            prompt += cross_review.fenced("What the maintainers say about it", "\n\n---\n\n".join(visible(c["body"]) for c in comments))
        now = {k: old[k] for k in ("spec", "tickets", "questions")} if old else None
        with checkout(self.root, self.builder.base) as copy:
            changes = f"\n\n{(PROMPTS / 'revise.md').read_text()}" + cross_review.fenced("The current draft", json.dumps(now, indent=2)) if now else ""
            answer, model = self.ask(prompt + changes, DRAFT, copy, lambda d: in_order(d) and (d["change_needed"] or now))
            if not answer["change_needed"]:
                old.update(request=request, heard=heard)
                self.save()
                say("  The comments ask for no change")
                return 0
            answer, review = self.review_draft(prompt, answer, model, copy)
        number = (old or {}).get("number", 0) + 1
        text = self.draft_text(number, answer, review, model, why)
        if len(text) > MAX_COMMENT:
            raise HandOver("The draft is too long for one GitHub comment, which suggests this is more than one piece of work. "
                           "Split the request into several issues.")
        self.state["draft"] = {**{k: answer[k] for k in ("spec", "tickets", "questions")}, "number": number, "request": request,
                               "pending": text, "heard": heard, "unlabelled": True}
        self.save()
        self.relabel()
        say(f"  Draft {number} is posted, with {len(answer['tickets'])} ticket(s), {len(answer['questions'])} open question(s) and {size(answer)} words")
        return 2

    def relabel(self):
        """Its own step, so that it is made up for if GitHub fails between the comment and the labels."""
        draft = self.state["draft"]
        if "pending" in draft:
            # GitHub may have received the draft even if the worker never got its id.
            text = draft["pending"]
            match = next((c for c in self.issue["comments"]["nodes"] if str(c["databaseId"]) not in draft["heard"]
                          and login(c["author"]) == self.tracker.approver and c["body"] == f"{MARK}\n{text}"), None)
            self.refresh_ownership()
            draft["comment"] = match["databaseId"] if match else self.comment(text)
            del draft["pending"]
            self.save()
        if "posted" not in draft:
            self.issue = self.tracker.fetch(self.number)
            draft["posted"] = self.untouched(draft)["createdAt"]
            self.save()
        try:
            newer = self.approved(AGENT) > draft["posted"]
        except (Untrusted, Withdrawn):
            newer = False
        self.label(APPROVAL, SPEC, *([] if newer else [AGENT]))
        draft["unlabelled"] = False
        self.save()
        self.progress(f"draft {draft['number']} waits for your approval.")
        return 2

    def review_draft(self, prompt, draft, model, copy):
        """Cross-review it, let the drafter answer, and return the draft with what is left open."""
        subject = f"factory-spec-{self.number}"

        def call(*args):
            result = containment.run_guarded([sys.executable, str(SKILLS / "cross-review/scripts/cross_review.py"), *args, "--subject", subject], copy)
            try:
                return json.loads(result.stdout)
            except ValueError:
                return {"error": cross_review.last_line(result.stderr)}

        who, author = None, self.builder.builder
        for number in range(1, cross_review.MAX_ROUNDS + 1):
            say(f"  Cross-review of the draft, round {number}")
            with tempfile.NamedTemporaryFile("w", suffix=".md") as file:
                file.write(draft_body(draft))
                file.flush()
                report = call("spec", "--spec", file.name, "--author", author, "--author-model", model,
                              *agy_builder.reviewer_options(author), *(["--restart"] if number == 1 else []))
            results = report.get("results", [{"status": "not run", "reason": report.get("error")}])
            missing = list(dict.fromkeys(r["reason"] for r in results if r["status"] != "reviewed"))
            if missing:
                say(f"  Not run, or in part: {missing[0]}")
            if self.args.command in UNATTENDED:
                for reason in missing:
                    if outage(RemoteError(reason)):
                        raise RemoteError(reason)
            found = [f for r in results for f in r.get("findings", [])]
            self.state.setdefault("draft_reviews", []).append({
                "author_model": model, "round": number, "findings": len(found),
                "missing": sum(r["status"] != "reviewed" for r in results)})
            serious = [f for f in found if f["severity"] != "minor"]
            for finding in found:
                if finding["severity"] == "minor":
                    call("settle", finding["id"], "escalated", "--note", "minor; left for the user")
            who = next((r["model"] for r in results if r["status"] == "reviewed"), who)
            if not serious or number == cross_review.MAX_ROUNDS:
                break
            say(f"  Settling {len(serious)} finding(s)")
            answer, model = self.ask(prompt + "\n\n" + (PROMPTS / "settle.md").read_text() +
                                 f"\nThe draft is {size(draft)} words long now.\n" + cross_review.fenced(
                "The current draft", json.dumps({k: draft[k] for k in ("spec", "tickets", "questions")}, indent=2)) + cross_review.fenced(
                "The findings", build.ralph.describe(serious)), DRAFT, copy, lambda d: in_order(d) and d["change_needed"])
            author = self.builder.builder  # who wrote this version
            draft, disputes = answer, {d["id"].strip(): d["evidence"].strip() for d in answer["disputes"] if d["evidence"].strip()}
            for finding in serious:
                evidence = disputes.get(finding["id"])
                state = "fixed" if not evidence else "escalated" if finding["severity"] == "blocker" else "rejected"
                call("settle", finding["id"], state, "--note", evidence or "changed in the draft")
        waiting = [f for f in call("status").get("waiting", []) if f["severity"] != "minor"] if who else []
        return draft, {"model": who, "missing": missing, "open": waiting}

    def draft_text(self, number, draft, review, model, why):
        agent, human = f"`{self.name(AGENT)}`", self.tracker.approver
        lines = [f"# Draft {number}" + (", which replaces the earlier one" if number > 1 else ""), ""]
        lines += [why, ""] if why else []
        if review["missing"]:
            lines += ["**Not fully reviewed.** The last review of this draft did not run, or only in part. The reason is under \"Review\" at the end.", ""]
        lines += [f"**To approve**, {human} adds the {agent} label. This text then becomes the issue's description, with the original kept "
                  "below it, each ticket becomes a sub-issue, and the build starts on the next pass.", "",
                  "**To change something**, say so in a comment. The next pass revises the draft.", ""]
        if draft["questions"]:
            lines += ["## Open decisions", "", "Approving without an answer accepts the recommendation.", ""]
            for n, q in enumerate(draft["questions"], 1):
                lines += [f"{n}. {plain(q['question'])}", f"   Recommended: {plain(q['recommendation'])}"]
            lines.append("")
        body = plain(draft_body({**draft, "questions": []}))
        lines += [body, "", "## Review", "", f"Drafted by {model}. " + (f"Reviewed by {review['model']}" + (", but not in full." if review["missing"] else ".") if review["model"] else "")]
        lines += [f"- {plain(draft['notes'])}"] if draft["notes"].strip() else []
        lines += [f"- Part of the review was not run: {plain(m)}" for m in review["missing"]]
        lines += [f"- Still open, {f['severity']}: {plain(f['problem'])}" + (f" The drafter's answer: {plain(f['note'])}" if f["note"] else "")
                  for f in review["open"]]
        return "\n".join(lines)

    # --- after approval -------------------------------------------------------------------------

    def publish(self):
        """Turn the approved draft into the issue's text and its tickets, then build it."""
        draft = self.state["draft"]
        if self.tracker.said(self.issue, draft["heard"]) or self.reworded(draft):
            say("  Reading what was said after the draft")
            if code := self.draft("There were comments on the draft you approved, and they ask for a change, so please look once more."):
                return code
        made = draft.setdefault("made", {})
        ours = {(plain(t["title"].strip()), plain(t["body"])) for t in draft["tickets"]}
        there = {}
        for node in self.issue["subIssues"]["nodes"]:
            child = self.tracker.fetch(node["number"])
            # One of these can be the factory's own, if it was stopped between making it and noting that down.
            if str(node["number"]) not in made.values() and (child["title"], child["body"].replace("\r\n", "\n").strip()) not in ours:
                raise HandOver(f"#{node['number']} became a ticket of this issue, but it is not in the draft that was approved. Detach it, or "
                               "say in a comment that it should be part of the draft.")
            there[child["title"]] = str(node["number"])
        if not draft.get("described"):  # from the state, because anyone could have put the marker in the issue
            settled = "".join(f"\n- {plain(q['question'])} {plain(q['recommendation'])}" for q in draft["questions"])
            body = plain(draft["spec"]) + (f"\n\n## Accepted recommendations\n{settled}" if settled else "")
            original = self.issue["body"].replace(ORIGINAL, "")
            text = f"{body}\n\n{ORIGINAL}\n<details><summary>The original request</summary>\n\n{original}\n\n</details>"
            draft["wrote"] = text.replace("\r\n", "\n").strip()  # to recognize it, if this is stopped right after the edit
            self.save()
            self.refresh_ownership()
            self.gh("issue", "edit", self.number, "--body-file", "-", text=text)
            draft["described"] = True
            self.save()
        for number, ticket in enumerate(draft["tickets"], 1):
            title = plain(ticket["title"].strip())
            if str(number) not in made:
                self.refresh_ownership()
                blockers = [made[str(b)] for b in ticket["blocked_by"]]
                made[str(number)] = there.get(title) or self.gh(
                    "issue", "create", "--title", title, "--body-file", "-", "--parent", self.number,
                    *(["--blocked-by", ",".join(blockers)] if blockers else []), text=plain(ticket["body"])).strip().rsplit("/", 1)[1]
                self.save()
        self.label(None, APPROVAL, SPEC)
        draft["published"] = True  # last, so that everything before it is made up for if GitHub fails
        self.save()
        say(f"  Published the spec and {len(made)} ticket(s)")
        self.issue = self.tracker.fetch(self.number)
        return self.build()

    def preflight(self, since):
        """For an issue without tickets: can it be built as it is? Asked once per approval."""
        known, issue = self.state.get("preflight"), self.tracker.plain_issue(self.issue)
        seen = self.seen(since, issue)
        if known and known["for"] == seen:
            return known
        say("  Pre-flight")
        text = f"# {issue['title']}\n\n{issue['body']}" + "".join(f"\n\n---\n\nComment:\n{c}" for c in issue["comments"])
        with checkout(self.root, self.builder.base) as copy:
            answer, _ = self.ask((PROMPTS / "preflight.md").read_text() + cross_review.fenced("The issue", text), PREFLIGHT, copy)
        if "bug" in issue["labels"]:
            answer["kind"] = "bug"
        self.state["preflight"] = {**answer, "for": seen}
        self.save()
        say(f"  {answer['kind'].capitalize()}, {answer['route'].replace('_', ' ')}: {answer['reason'].splitlines()[0] if answer['reason'] else ''}")
        return self.state["preflight"]

    def build(self):
        since = self.approved(AGENT)
        if reason := self.no_room(since):  # it may have just been published, which the caps do not hold back
            say(f"  Not built now: {reason}")
            return 0
        ralph = self.ralph()
        single = not self.issue["subIssues"]["nodes"]
        if single:
            self.progress("reading the issue.")
            found = self.preflight(since)
            if found["route"] == "send_back":
                raise HandOver(f"It cannot be built yet: {found['reason']}\n\nAnswer in a comment, or change the description.")
            if found["route"] == "split" and found["kind"] != "bug":
                if reason := self.room and self.room.draft_held(int(self.number)):
                    say(f"  Not drafted now: {reason}")
                    self.progress("it is too big to build as one, so it needs a spec. That waits until fewer drafts wait for approval.")
                    return 0
                return self.draft(f"You asked for this to be built, but it is more than one piece of work: {plain(found['reason'])} "
                                  "So here are a spec and tickets for you to approve first.")
            ralph.bug = found["kind"] == "bug"
        elif "bug" in self.issue["labels"] and not any(
                "bug" in self.tracker.fetch(n["number"])["labels"] for n in self.issue["subIssues"]["nodes"]):
            raise HandOver("It is labelled `bug` and has tickets, but none of them is labelled `bug`, so it is unclear which one needs a test that "
                           "reproduces it. Add `bug` to those that fix something.")
        self.progress("building.")
        self.state["building"] = True  # it holds a place under the review cap until its pull request does
        self.save()
        ralph.chosen = lambda: (self.note_builder(), self.pin())
        self.watch_tickets(ralph)
        code = ralph.run_alone(self.claims)
        self.tracker.label = AGENT
        self.issue = self.tracker.fetch(self.number)
        url = ralph.state["finish"].get("url") if ralph.done() else None
        needs = ralph.needs_you(ralph.sort_out(ralph.tracker.tickets())[1])
        if url:
            self.state["url"] = url
            self.progress(("finished." if code == 0 else "stopped, with something for you.") + f" Draft pull request: {url}" + (
                f"\n\n{ralph.tally()}." if (ralph.state["finish"].get("acceptance") or {}).get("results") else ""))
        else:
            self.progress("stopped before there was anything to open a pull request for.")
        if code == 0:
            self.state["building"] = False
            self.state["done"] = since
            self.save()
            return 0
        self.state["building"] = False  # it is the user's now
        self.save()
        if HUMAN in self.issue["labels"]:  # ralph has said so already, since this issue is its own ticket
            return 2
        where = f"The draft pull request is {url}. " if url else ""
        self.hand_over(f"{where}This needs you:\n\n" + "\n".join(f"- {n}".replace("\n", "\n  ") for n in needs[:30]) +
                       f"\n\nTo have the factory go on with what is left, settle these, remove `{self.name(HUMAN)}` from the tickets that "
                       "have it, and then from this issue. If nothing is left to build, merge the pull request instead.")
        return 2

    def watch_tickets(self, ralph):
        """Keep the progress comment up to date as tickets are finished."""
        build_ticket = ralph.do_ticket

        def do_ticket(ticket, limit):
            self.progress(f"building {open_ref(ticket['id'])}.{done()}")
            build_ticket(ticket, limit)
            self.progress(f"building.{done()}")

        def done():
            rows = [f"- {open_ref(i)} {plain(t['title'])}: {'built' if t['outcome'] == 'done' else 'needs you'}"
                    for i, t in ralph.state["tickets"].items()]
            return "\n\n" + "\n".join(rows) if rows else ""
        ralph.do_ticket = do_ticket


WATCH_SCALE = float(os.environ.get("DEV_FACTORY_WATCH_SCALE", "1"))


interrupted = False


def interrupt(*_):
    global interrupted
    interrupted = True
    raise KeyboardInterrupt


def stop_if_interrupted():
    """Python discards what a signal handler raises while an object is being finalized, so the watcher also looks here."""
    if interrupted:
        raise KeyboardInterrupt


class Watch:
    """One scheduler owns the repository lock. Each issue gets its own copy of Factory and Ralph."""

    def __init__(self, factory):
        self.factory = factory
        self.running = {}
        self.interval = getattr(factory.args, "interval", 60)
        self.retries = {}
        self.seen = set()

    def back_off(self, key, reason):
        _, previous = self.retries.get(key, (0, 0))
        delay = min(max(self.interval, previous * 2), max(900, self.interval))
        self.retries[key] = time.monotonic() + delay * WATCH_SCALE, delay
        say(f"{reason}, retry in {delay}s")

    def run(self):
        try:
            while True:
                try:
                    self.fill()
                    self.retries.pop("poll", None)
                except TROUBLE as error:
                    self.back_off("poll", error)
                    stop_if_interrupted()
                    time.sleep(self.retries["poll"][1] * WATCH_SCALE)
                else:
                    self.wait_for_work()
                self.reap()
        finally:
            signal.signal(signal.SIGINT, signal.SIG_IGN)
            signal.signal(signal.SIGTERM, signal.SIG_IGN)
            for worker, _ in self.running.values():
                worker.terminate()
            for worker, folder in self.running.values():
                worker.join(15)
                if worker.is_alive():
                    worker.kill()
                    worker.join()
                self.clean_worker(worker, folder)

    def clean_worker(self, worker, folder):
        # A signal can bypass the worker's own git worktree removal.
        scratch.remove(folder, patience=5, repo=self.factory.root if worker.exitcode not in (0, 2) else None)

    def wait_for_work(self):
        # A local submission can use a spare slot before the next GitHub poll.
        end = time.monotonic() + self.interval * WATCH_SCALE
        workers = [worker.sentinel for worker, _ in self.running.values()]
        while time.monotonic() < end:
            stop_if_interrupted()
            if any(j["id"] not in self.seen for j in self.factory.jobs.read()):
                break
            if wait(workers, min(0.5 * WATCH_SCALE, max(0, end - time.monotonic()))):
                break

    def reap(self):
        for (number, parent), (worker, folder) in list(self.running.items()):
            if worker.exitcode is None:
                continue
            worker.join()
            self.clean_worker(worker, folder)  # before it is forgotten, as an interrupt is acted on right after
            del self.running[number, parent]
            if worker.exitcode in (0, 2):
                self.retries.pop(number, None)
            else:
                self.back_off(number, f"#{number} stopped")

    def fill(self):
        factory = self.factory
        factory.jobs.recover({n for n, _ in self.running})
        jobs = factory.jobs.read()
        if len(self.running) == factory.args.workers:
            for job in jobs:
                if job["id"] not in self.seen:
                    self.delay(job["number"], job, "all workers busy")
            self.seen = {j["id"] for j in jobs}
            return
        self.seen = {j["id"] for j in jobs}
        queued = {j["number"] for j in jobs}
        factory.waits.clear(queued)
        self.dispatch([(j["number"], j) for j in jobs if "started" not in j])
        numbers = factory.candidates()
        if not factory.args.issues:
            # Only a complete poll can tell which issues left the queue.
            factory.waits.clear(factory.waits.waiting.keys() - set(numbers))
            active = {n for n, _ in self.running}
            for number in set(factory.marked()) - set(numbers) - active - queued:
                (factory.folder / f"{number}.running").unlink(missing_ok=True)
                self.retries.pop(number, None)
        if not numbers and not jobs:
            say("No open issue has a label that asks for work")
        self.dispatch([(n, None) for n in numbers if n not in queued], next(iter(self.delayed.values()), ""))
        factory.waits.report(self.delayed)

    def delay(self, number, job, reason, *, pressure=False):
        key = job["id"] if job else number
        if pressure:
            self.delayed[key] = reason
        else:
            self.delayed.pop(key, None)
        if job:
            if job["reason"] != reason or reason == scratch.Full.reason:
                self.factory.jobs.update(job, reason)
        elif pressure:
            self.factory.waits.record(number, reason)
        else:
            self.factory.waits.clear({number})
        say(f"#{number} waiting: {reason}")

    @staticmethod
    def parent_of(issue):
        return str(issue["parent"]["number"]) if issue["parent"] else None

    def eligible(self, number, job, active_parent=None):
        factory = self.factory
        try:
            factory.look(number)
            parent = self.parent_of(factory.issue)
            if number == active_parent or (parent and parent == active_parent) or any(
                    number == spec or parent == n or (parent and parent == spec) for n, spec in self.running):
                self.delay(number, job, "work on the same spec is running")
                return False
            step, why = factory.next_step()
            if step != "wait":
                return True
            if job and factory.complete:
                factory.jobs.update(job, done=True)
                say(f"#{number} skipped: {why}")
            else:
                self.delay(number, job, why)
        except (Missing, Withdrawn) as error:
            self.delay(number, job, str(error))
        except TROUBLE as error:
            if isinstance(error, TrackerError) and factory.issue is not None and not outage(error):
                # Let work_on recheck a permanent problem and use the usual handover policy.
                return True
            if job:
                self.delay(number, job, str(error))
            if factory.args.command == "run":
                raise
            self.back_off(number, f"#{number} stopped: {error}")
        return False

    def dispatch(self, requests, shortage=""):
        self.delayed = {}
        factory = self.factory
        for number, job in requests:
            if len(self.running) == getattr(factory.args, "workers", 1):
                if not job:
                    break
                self.delay(number, job, "all workers busy")
                continue
            if any(n == number for n, _ in self.running):
                if job:
                    self.delay(number, job, "issue already running")
                continue
            if time.monotonic() < self.retries.get(number, (0, 0))[0]:
                if job:
                    self.delay(number, job, "retry backoff")
                continue
            if not self.eligible(number, job):
                continue
            git("fetch", "--quiet", "origin", cwd=factory.root, timeout=REMOTE_TIMEOUT)
            try:
                # Every job needs the same budget. Once one cannot fit, retry
                # from the front next poll so a later job cannot jump the queue.
                shortage = shortage or capacity.shortage(len(self.running))
                if not shortage:
                    # Either issue may have changed during the fetch. Protect
                    # the original reservation as well as the current parent.
                    current = None
                    if self.running:  # at most one other worker
                        active, _ = next(iter(self.running))
                        current = self.parent_of(Approved(factory.root, active).fetch(active))
                    if not self.eligible(number, job, current):
                        continue
                    # GitHub lookups can outlast the free space we measured.
                    shortage = capacity.shortage(len(self.running))
            except scratch.Invalid as error:
                if factory.args.command == "run":
                    raise
                self.cannot_start(number, job, error)
                continue
            if shortage:
                self.delay(number, job, shortage, pressure=True)
                continue
            if not job and any(j["number"] == number for j in factory.jobs.read()):
                continue  # a named request arrived during the GitHub poll
            if job and not factory.jobs.update(job, start=True):
                continue
            try:
                if factory.args.command == "run":
                    # Reconsider older waiting requests after every completed issue.
                    factory.waits.report({})
                    return job, factory.run_job(job)
                self.start(number, self.parent_of(factory.issue), job)
            except scratch.Full:
                # Free bytes alone do not guarantee that mkdir can allocate an inode.
                shortage = scratch.Full.reason
                self.delay(number, job, shortage, pressure=True)

    def cannot_start(self, number, job, error):
        if job:
            self.factory.jobs.update(job, str(error))
        self.back_off(number, f"#{number} stopped: {error}")

    def start(self, number, parent, job):
        # Defer shutdown until the child and its folder are registered for cleanup.
        previous = signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGINT, signal.SIGTERM})
        folder = None
        try:
            try:
                folder = scratch.new_folder()  # made and removed here, so that it goes even if the worker is killed
            except scratch.Full:
                raise
            except Stop as error:
                return self.cannot_start(number, job, error)
            self.factory.waits.clear({number})
            worker = multiprocessing.get_context("fork").Process(target=work, args=(self.factory, number, job, folder))
            worker.start()
            self.running[number, parent] = worker, folder
        except BaseException:
            scratch.remove(folder)
            raise
        finally:
            signal.pthread_sigmask(signal.SIG_SETMASK, previous)


def work(factory, number, job, folder):
    def stop_if_orphaned():
        multiprocessing.parent_process().join()
        os.kill(os.getpid(), signal.SIGTERM)

    # A worker inherits the repo lock. Even if the scheduler dies, interrupt it
    # through the usual cleanup path so that Ralph saves progress and stops its agents.
    os.setsid()
    threading.Thread(target=stop_if_orphaned, daemon=True).start()
    try:
        signal.pthread_sigmask(signal.SIG_UNBLOCK, {signal.SIGINT, signal.SIGTERM})
        sandbox_check.check = functools.lru_cache(sandbox_check.check)
        code = factory.run_job(job, folder) if job else factory.work_on(number, folder=folder)
        sys.exit(code)
    except TROUBLE as error:
        sys.exit(f"#{number} stopped: {error}")
    except KeyboardInterrupt:
        cross_review.stop_all()
        sys.exit(130)
    finally:
        if not multiprocessing.parent_process().is_alive():  # otherwise the scheduler does it
            scratch.remove(folder, patience=5)


def open_ref(number):
    return f"#{number}" if str(number).isdigit() else str(number)


def draft_body(draft):
    """The draft as text, for the cross-review and for the comment."""
    lines = [draft["spec"].strip(), "", "# Tickets"]
    for number, ticket in enumerate(draft["tickets"], 1):
        after = f"\n\nBlocked by: ticket {', '.join(map(str, ticket['blocked_by']))}" if ticket["blocked_by"] else ""
        lines += ["", f"## {number}. {ticket['title'].strip()}{after}", "", re.sub(r"^#", "##", ticket["body"].strip(), flags=re.M)]
    if draft["questions"]:
        lines += ["", "# Open decisions, which the user is asked about", ""]
        lines += [f"- {q['question']} Recommended: {q['recommendation']}" for q in draft["questions"]]
    return "\n".join(lines)


def size(draft):
    return len(draft_body(draft).split())


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    queue = commands.add_parser("queue")
    queue.add_argument("name")
    queue.add_argument("issue")
    queue.add_argument("--builder", choices=["claude", "codex", "agy"])
    queue.add_argument("--model")
    queue.add_argument("--effort", choices=reasoning.LEVELS)
    queue.set_defaults(issues=[])
    cancel = commands.add_parser("cancel")
    cancel.add_argument("name")
    cancel.set_defaults(issues=[])
    switch = commands.add_parser("builder", help="change who builds new work in `watch`")
    switch.add_argument("builder", choices=["claude", "codex"])
    switch.add_argument("--model", help="the builder's model (default: opus, or Codex's own default)")
    switch.set_defaults(issues=[])
    for name in ("run", "watch", "status", "daily"):
        p = commands.add_parser(name)
        if name == "daily":
            p.add_argument("action", choices=["run", "on", "off", "status"])
            p.add_argument("--scheduled", action="store_true", help="keep to the daily hours, as the scheduler's run does")
            p.set_defaults(issues=[], take_over=False)
        else:
            p.add_argument("issues", nargs="*", metavar="ISSUE", help="only these issues (default: every labelled one)")
            p.add_argument("--take-over", action="store_true", help="also work on issues that a factory elsewhere has started")
        p.add_argument("--base", help="the branch to build on (default: the default branch)")
        if name == "watch":
            p.add_argument("--workers", type=int, choices=(1, 2), default=1, help="concurrent issues (default: 1)")
            p.add_argument("--interval", type=int, default=60, help="seconds between polls (default: 60)")
        if name != "status":
            p.add_argument("--builder", choices=["claude", "codex", "agy"],
                           help="default: claude or codex, the first whose sandbox works. agy only if named")
            p.add_argument("--model", help="the builder's model (default: opus, Codex's own default, or automatic Neon effort)")
            p.add_argument("--dangerously-skip-sandbox", action="store_true",
                           help="for disposable machines only: agents can reach everything you can")
    args = parser.parse_args()
    if args.command == "watch" and args.interval < 1:
        parser.error("--interval must be positive")
    if bad := [n for n in args.issues if not re.fullmatch(r"#?\d+", n)]:
        parser.error(f"not an issue number: {bad[0]}")
    if problem := agy_builder.refused(args):
        parser.error(problem)

    signal.signal(signal.SIGTERM, interrupt)
    if signal.getsignal(signal.SIGINT) is signal.default_int_handler:  # a shell may have it ignored
        signal.signal(signal.SIGINT, interrupt)
    try:
        factory = Factory(args)
        if args.command == "queue":
            return factory.jobs.submit(args)
        if args.command == "cancel":
            return factory.jobs.cancel(args.name)
        if args.command == "builder":
            return factory.switch()
        if args.command == "status":
            code = factory.show()
        elif args.command == "daily":
            daily = Daily(factory, TROUBLE, public)
            code = daily.run() if args.action == "run" else getattr(Schedule(factory, daily.base), args.action)()
        else:
            code = factory.run()
    except TROUBLE as error:
        sys.exit(f"factory: {error}")
    except KeyboardInterrupt:
        print("factory: interrupted. Run the same command to continue", file=sys.stderr)
        cross_review.stop_all()
        os._exit(130)
    sys.exit(code)


if __name__ == "__main__":
    main()
