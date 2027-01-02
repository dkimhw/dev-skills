#!/usr/bin/env python3
"""What is proven about the work on an issue, and what has to happen next.

  resume   compare the saved results with git and GitHub, and name the next step; changes nothing there
  checks   run the repo's checks here, and save what they answered
  record   save the outcome of a review, or that something was skipped
  settle   save what was decided about a finding
  authorize  save that the user confirmed their request, after the saved file was lost

Each result belongs to the exact files it was obtained on, and to the base commit at that time. Ralph saves its
own. Exit codes of `resume` and `checks`: 0 nothing is open, 2 something is, 1 the request was wrong.
"""
import argparse
import contextlib
import datetime
import fcntl
import hashlib
import itertools
import json
import os
import re
import shutil
import stat
import subprocess
import sys
from pathlib import Path

SKILLS = Path(__file__).resolve().parents[2]
for folder in ("cross-review/scripts", "factory/scripts"):
    sys.path.insert(0, str(SKILLS / folder))
import cross_review  # noqa: E402
from issue_claim import containment, interactive_file, own_pr, worktree  # noqa: E402
from tracker import AGENT, HUMAN, TRUSTED, TrackerError, latest_checks, open_tracker, run_gh  # noqa: E402

PROGRESS = ".ralph-progress.md"  # a builder's note to the next one, named in build.md; never part of the work
CHECKS, CODE, CROSS = "checks", "code-review", "cross-review"
RAN = ("passed", "failed", "skipped")  # the results that settle something about the files; `unavailable` does not
FINE = ("passed", "skipped")
PR, REVIEWS = "pull request", "reviews on GitHub"
PR_FIELDS = ("number,url,state,isDraft,isCrossRepository,baseRefName,headRefName,headRefOid,mergeable,reviewDecision,"
             "reviews,statusCheckRollup")
NO_ANSWER = (TrackerError, OSError, ValueError, KeyError, TypeError)  # also an answer that is not what was asked for


class Failure(Exception):
    """The request cannot be carried out."""


def git(*args, cwd, check=True):
    """Agents write in the worktree, so nothing in it may run here: no hooks and no file monitor."""
    result = subprocess.run(["git", "-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false", *args], cwd=cwd,
                            capture_output=True, text=True, errors="surrogateescape", env=dict(os.environ, GIT_TERMINAL_PROMPT="0"))
    if result.returncode:
        if check:
            raise Failure(f"git {args[0]} failed: {result.stderr.strip()}")
        return None
    return result.stdout.strip("\n")


def commit_at(name, root):
    return git("rev-parse", "--verify", "-q", name + "^{commit}", cwd=root, check=False)


def is_work(path):
    """Whether an untracked file is part of the work. Claude's sandbox puts devices and empty, read-only files at paths
    where commands may not make one."""
    try:
        info = path.lstat()
    except OSError:
        return False
    return path.name != PROGRESS and (stat.S_ISLNK(info.st_mode) or stat.S_ISREG(info.st_mode) and bool(
        info.st_size or info.st_mode & 0o333))


def tree_of(work):
    """Git's id for the files as they are now, committed or not, new ones included. The cross-review's own leaves those out."""
    try:
        return cross_review.snapshot(work, is_work)[0]
    except cross_review.Failure as error:
        raise Failure(str(error))


def scope_of(*tickets):
    """Stands for what each issue asks. Comments and labels change for other reasons, so they are left out, also of a local file."""
    return {t["id"]: hashlib.sha256(json.dumps([t["title"], t.get("asks", t["body"])]).encode()).hexdigest() for t in tickets}


def serious(findings):
    return [f for f in findings if f["severity"] != "minor"]


def why_not(error):
    return str(error) or type(error).__name__


def now():
    return datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="microseconds")


class Evidence:
    """One file per issue in the clone's shared git folder, so it outlives sessions and worktrees."""

    def __init__(self, root, issue):
        self.repository = cross_review.repository(root)
        shared, name = containment.git_folder(root), re.sub(r"[^\w.-]+", "-", issue) + ".json"
        self.path = shared / "dev-gates" / name
        self.known = shared / "dev-gates-known" / name  # elsewhere, so that it is not lost together with the file it tells of
        self.lost = None  # why the saved file does not count

    def repositories(self):
        """Those that something was saved about, by which a lost file can be told from one that never was."""
        try:
            found = json.loads(self.known.read_text())
            return found if isinstance(found, list) else [self.repository]
        except FileNotFoundError:
            return []
        except (OSError, ValueError):
            return [self.repository]

    def read(self):
        """A file that cannot be read proves nothing, and neither does one about the repository that origin was before. `forgotten` stays
        in what is saved next: an approval may have been seen and withdrawn, and only a new one or the user can tell."""
        damaged = False
        try:
            data = json.loads(self.path.read_text())
            if not isinstance(data["entries"], list) or not all(
                    isinstance(e, dict) and {"gate", "result", "tree", "at", "findings"} <= e.keys() for e in data["entries"]):
                raise ValueError
            about = data.get("repository")
            if not about and self.repository in self.repositories():
                raise ValueError
            if about == self.repository or not about and not data["entries"]:
                return data
            self.lost = "is about another repository"
        except FileNotFoundError:
            pass
        except (ValueError, KeyError, TypeError):
            self.lost, damaged = "was damaged", True
        return {"entries": [], **({"forgotten": True} if damaged or self.repository in self.repositories() else {})}

    @contextlib.contextmanager
    def edit(self):
        self.path.parent.mkdir(exist_ok=True)
        with open(self.path.with_suffix(".lock"), "w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            before, self.lost = self.lost, None
            data = self.read()
            if self.lost:
                self.path.replace(self.path.with_suffix(".set-aside"))
            self.lost = self.lost or before
            data["repository"] = self.repository
            yield data
            # A crash between writes must leave a missing record detectable.
            if self.repository not in (known := self.repositories()):
                self.known.parent.mkdir(exist_ok=True)
                temporary = self.known.with_suffix(".tmp")
                temporary.write_text(json.dumps([*known, self.repository]))
                temporary.replace(self.known)
            temporary = self.path.with_suffix(".tmp")
            temporary.write_text(json.dumps(data, indent=2))
            temporary.replace(self.path)

    def add(self, gate, result, tree, *, base, base_ref, start=None, head=None, merging=None, detail="", commands=None, findings=(),
            scope=None, by="session", failed_command=None, **about):
        """`start` is the commit that a review's diff began at; `base` is where the base branch, `base_ref`, was. `merging` is a commit
        that was being merged in, so it is in the files but not in `head`. `commands` are the checks that ran. `about` describes the work."""
        entry = {"gate": gate, "result": result, "tree": tree, "from": start, "head": head, "merging": merging, "base": base, "base_ref": base_ref,
                 "detail": detail, "commands": commands, "scope": scope or {}, "by": by, "at": now(), "findings": []}

        if failed_command:
            entry["failed_command"] = failed_command

        def key(e):
            if e["gate"] == CHECKS:  # the last answer of the same commands is the one that counts, also if it is none
                return CHECKS, e["tree"], e.get("commands")
            return e["gate"], e.get("from"), e["tree"], e["result"] in RAN
        with self.edit() as data:
            for finding in findings:
                data["numbered"] = data.get("numbered", 0) + 1
                entry["findings"].append({"state": "open", "note": "", **finding, "id": f"R{data['numbered']}"})
            replaced = [e for e in data["entries"] if key(e) == key(entry)]
            if not all(e.get("by") == by == "ralph" for e in replaced):  # Ralph names again what is still open, a session only what is new
                entry["findings"] = [f for e in replaced for f in e["findings"]] + entry["findings"]
            data["entries"] = [e for e in data["entries"] if key(e) != key(entry)] + [entry]
            data.update(about, base_ref=base_ref)
        return entry

    def approved(self):
        """That the approval was there, so that its absence later can be told from never having had one."""
        with self.edit() as data:
            data["approval"] = now()
            data.pop("forgotten", None)

    def requested(self):
        """That the user confirmed their own request. It cannot stand in for an approval that is known to have been withdrawn."""
        with self.edit() as data:
            if data.get("approval"):
                raise Failure(f"this was approved with the label `{AGENT}`, so only that label can approve it again")
            data["requested"] = now()
            data.pop("forgotten", None)


def cross_entries(subjects, repository, by="session"):
    """The cross-review's own record, as evidence. Its rounds name the repository and the revision they covered."""
    found = []
    for subject in subjects:
        try:
            ledger = cross_review.load(cross_review.ledger_path(subject), subject)
            known = {f["id"]: f for f in ledger["findings"]}
            rounds = [{**r, "detail": f"{r['kind']} review by {r['model']}" + (f", without {', '.join(r['excluded'])}" if r["excluded"] else ""),
                       "findings": [known[i] for i in r["findings"]]} for r in ledger.get("covered", []) if r.get("repository") == repository]
            elsewhere = {i for r in ledger.get("covered", []) if r.get("repository") not in (None, repository) for i in r["findings"]}
            elsewhere -= {f["id"] for r in rounds for f in r["findings"]}
            if "covered" not in ledger and ledger["rounds"]:  # from before rounds were tied to a revision
                rounds = [{"from": None, "tree": None, "head": None, "at": "", "detail": "", "findings": []}]
            attempts = [{**a, "findings": []} for a in ledger.get("attempts", [])
                        if a.get("repository") == repository and {"from", "tree", "head", "at", "detail"} <= set(a)]
        except (ValueError, KeyError, TypeError, cross_review.Failure):
            continue  # unreadable, so it proves nothing
        if rounds:  # a finding that waits for the user is not raised again, so it stays with the latest round
            last = rounds[-1]["findings"]
            last += [f for f in serious(known.values()) if f["state"] in ("open", "escalated") and f not in last and f["id"] not in elsewhere]
        latest = {(r["from"], r["tree"]): r for r in rounds}  # a round that went over the same again replaces the one before
        found += [{**r, "gate": CROSS, "by": by, "result": "failed" if serious(r["findings"]) else "passed"} for r in latest.values()]
        found += [{**a, "gate": CROSS, "by": by, "result": "unavailable"} for a in attempts]  # nobody answered
    return found


def approval_now(issue, labels, saved):
    """Whether a GitHub issue is approved, where everyone who can label it may do that. `saved` is the evidence, which tells if it ever was."""
    if AGENT in labels:
        return Gate("approval", "passed", f"#{issue} is labelled `{AGENT}`")
    if seen := saved.get("approval"):
        return Gate("approval", "failed", f"#{issue} was labelled `{AGENT}` on {seen[:10]}, and no longer is")
    if saved.get("forgotten"):
        return Gate("approval", "pending", f"The saved file about #{issue} was lost or damaged, so an approval may have been withdrawn since")
    if confirmed := saved.get("requested"):
        return Gate("approval", "skipped", f"The user confirmed on {confirmed[:10]} that they want #{issue}")
    return Gate("approval", "skipped", f"#{issue} was never seen with `{AGENT}`, so the user's own request is the approval")


class Gate:
    def __init__(self, name, result, text, findings=(), state=None):
        self.name, self.result, self.text, self.findings = name, result, text, list(findings)
        self.state = state  # of a pull request, as GitHub names it
        self.since, self.reworded = None, False  # of a review: where the next one has to begin, and whether the issue changed after it

    @property
    def fine(self):
        return self.result in FINE


class Resume:
    """Everything known about one issue's work, read again from the files, git and GitHub each time."""

    def __init__(self, root, issue, base=None):
        self.root, self.tracker = root, open_tracker(root, issue)
        self.id = self.tracker.id
        shared = containment.git_folder(root)
        self.factory = self.tracker.kind == "github" and (shared / "dev-factory" / f"{self.id}.json").exists()
        if self.factory:  # its approval counts only if nobody else changed the issue since
            from approval import Approved  # here, because it imports ralph, which imports this
            self.tracker = Approved(root, self.id)
        self.evidence = Evidence(root, self.id)
        self.saved = self.evidence.read()
        folder = shared / "dev-ralph" / re.sub(r"[^\w.-]+", "-", self.id)
        self.state, self.draft = self.load(folder / "state.json"), self.load(folder / "draft.json")
        self.ralph = bool(self.state.get("tickets") or self.state.get("current")
                          or any(e.get("by") == "ralph" for e in self.saved["entries"]))
        self.base = base or self.saved.get("base_ref") or worktree.default_base(root)
        self.find_work()
        self.measure()

    @staticmethod
    def load(path):
        try:
            found = json.loads(path.read_text())
            return found if isinstance(found, dict) else {}
        except (OSError, ValueError):
            return {}

    def find_work(self):
        """The checkout this work is in, or only its branch if the checkout is gone."""
        here, saved = git("rev-parse", "--show-toplevel", cwd=os.getcwd()), self.saved.get("branch")
        rows = [r for r in worktree.worktrees(self.root) if r["branch"] and Path(r["path"]).is_dir()]
        rows.sort(key=lambda r: Path(r["path"]).resolve() != Path(here).resolve())
        row = next((r for r in rows if r["branch"] == saved), None) or next(
            (r for r in rows if worktree.matches(r, self.id, str(self.root), external=True)), None)
        self.work = Path(row["path"]) if row else None
        self.branch = row["branch"] if row else saved
        draft = self.load(interactive_file(row).with_name("dev-implement-draft")) if row else {}
        self.known_pr = self.draft.get("url") or own_pr(self.state) or draft.get("url") or (self.saved.get("pr") or {}).get("url")
        if self.known_pr and self.known_pr.rsplit("/", 1)[-1] == str(self.state.get("after_pr")):
            self.known_pr = None  # it was merged, and Ralph went on with the rest on a new branch

    def measure(self):
        """Where the work is, and where it left the base branch."""
        self.head = commit_at(f"refs/heads/{self.branch}", self.root) if self.branch else None
        self.tree = tree_of(self.work) if self.work and self.head else self.tree_at(self.head)
        self.dirty = self.tree != self.tree_at(self.head)
        self.merging = commit_at("MERGE_HEAD", self.work) if self.work else None
        self.target = self.base.removeprefix("origin/")  # the branch it goes into, by name
        self.tip = commit_at(self.base, self.root)
        self.fork = self.forked_from(self.tip)

    @property
    def empty(self):
        """Whether nothing was made yet."""
        return not self.head or self.fork == self.head and not self.dirty

    def forked_from(self, commit):
        return git("merge-base", commit, self.head, cwd=self.root, check=False) if commit and self.head else None

    def tree_at(self, commit):
        return git("rev-parse", "--verify", "-q", commit + "^{tree}", cwd=self.root, check=False) if commit else None

    def ancestor(self, older, newer):
        return git("merge-base", "--is-ancestor", older, newer, cwd=self.root, check=False) is not None

    # --- what the saved results cover ---------------------------------------------

    def clean_merge(self, commit):
        """What was there before the base was merged in, if that is git's own merge and so adds nothing to review."""
        parents = (git("log", "-1", "--format=%P", commit, cwd=self.root, check=False) or "").split()
        if len(parents) == 2 and self.ancestor(parents[1], self.fork):
            made = git("merge-tree", "--write-tree", *parents, cwd=self.root, check=False)
            if made and made.splitlines()[0] == self.tree_at(commit):
                return parents[0]
        return None

    def cover(self, entries, tree, commit, seen=()):
        """The reviews, newest first, that together saw every change since the base, or None if part of it was not seen."""
        if commit and self.ancestor(commit, self.fork):
            return []
        if tree in seen:
            return None
        for entry in entries:
            if entry["tree"] == tree and entry.get("from") and (before := self.tree_at(entry["from"])):
                rest = self.cover(entries, before, entry["from"], (*seen, tree))
                if rest is not None:
                    return [entry, *rest]
        if commit and (before := self.clean_merge(commit)):
            return self.cover(entries, self.tree_at(before), before, (*seen, tree))
        return None

    def entries(self, gate):
        found = [e for e in self.saved["entries"] if e["gate"] == gate]
        if gate == CROSS:
            found += cross_entries([f"ralph-{self.id}"], self.evidence.repository, by="ralph")
            found += cross_entries([self.branch], self.evidence.repository)
        return sorted(found, key=lambda e: e["at"], reverse=True)

    @staticmethod
    def unresolved(entry, tip):
        """A fix counts once a later revision was reviewed."""
        return [f for f in serious(entry["findings"]) if f["state"] != "rejected" and (tip or f["state"] != "fixed")]

    def left_on(self, entries, tree, tip):
        """What is unresolved of all reviews of exactly these files. A later one does not take back what an earlier one found."""
        found = []
        for entry in entries:
            if entry["tree"] == tree:
                found += [f for f in self.unresolved(entry, tip) if f not in found]
        return found

    def at(self, entry):
        """The revision in words: the commit that holds these files, or the one they were changed from."""
        if not entry["tree"]:
            return "on an unrecorded revision"
        known = commit_at(entry["head"], self.root)  # git may have cleaned it up since
        log = git("log", "-500", "--format=%H %T", self.head, *([known] if known else []), cwd=self.root)
        held = dict(reversed(line.split()) for line in log.splitlines())
        if entry["tree"] in held:
            return f"at {held[entry['tree']][:9]}"
        return f"on uncommitted work after {known[:9]}" if known else f"at or after {entry['head'][:9]}, which is not here any more"

    def unproven(self, gate, entries):
        latest = next((e for e in entries if e["result"] in RAN), None)
        if missing := next((e for e in entries if e["result"] == "unavailable" and e["tree"] == self.tree), None):
            return Gate(gate, "unavailable", f"It could not be run: {missing['detail']}" + (
                f". The last result that there is, {latest['result']}, is {self.at(latest)}" if latest else ""))
        tried = next((e for e in entries if e["result"] == "unavailable" and (not latest or e["at"] > latest["at"])), None)
        later = f". The last attempt, {self.at(tried)}, could not be run: {tried['detail']}" if tried else ""
        if latest:
            return Gate(gate, "pending", f"The last result, {latest['result']}, is {self.at(latest)} and does not cover what is here now{later}")
        return Gate(gate, "pending", "There is no saved result" + (
            f", because the saved file {self.evidence.lost}" if self.evidence.lost else "") + later)

    def listed(self):
        """The checks that the base branch asks for. Read from there, because the work must not change its own."""
        config = git("show", f"{self.tip}:{worktree.CONFIG}", cwd=self.root, check=False) if self.tip else None
        try:
            return json.loads(config or "{}").get("checks") or []
        except (ValueError, AttributeError):
            raise Failure(f"{worktree.CONFIG} cannot be read on {self.target}")

    def had_base(self, entry):
        """Whether the base branch was in these files as far as it is now. Merging it can change that and none of the files."""
        now = git("merge-base", self.tip, self.merging, cwd=self.root, check=False) if self.tip and self.merging else None
        if not now or self.fork and self.ancestor(now, self.fork):
            now = self.fork
        return not now or any(c and self.ancestor(now, c) for c in (entry["head"], entry.get("merging")))

    def checks(self, moved=None, merged=False):
        """`merged` if the pull request was. Then the base branch holds the work, and there is nothing left to keep up with."""
        entries = self.entries(CHECKS)
        here = [e for e in entries if e["tree"] == self.tree]
        try:
            listed = [] if merged else self.listed()
        except Failure as error:
            return Gate(CHECKS, "unavailable", str(error))

        def missing(e):
            return [f"`{c}`" for c in listed if c not in (e.get("commands") or ())]
        # Without a configured suite, separate --run invocations can check different things.
        # A pass for one command never settles another command's failure on the same files.
        if not listed and not merged:
            passed = set()
            for check in here:
                if check["result"] == "skipped":
                    break
                commands = check.get("commands") or ()
                if check["result"] == "passed":
                    passed.update(commands)
                elif check["result"] == "failed":
                    failed = [check["failed_command"]] if check.get("failed_command") else commands
                    if not failed or not passed.issuperset(failed):
                        return Gate(CHECKS, "failed", f"{self.at(check)}: {check['detail']}")

        # The latest one decides, but a pass of other commands says nothing about the listed ones and takes nothing back.
        entry = next((e for e in here if e["result"] != "passed" or not missing(e)), here[0] if here else None)
        if not entry or entry["result"] == "unavailable":
            return self.unproven(CHECKS, entries)
        if entry["result"] == "passed" and not merged:
            target = (entry.get("base_ref") or "an unknown branch").removeprefix("origin/")
            if left := missing(entry):
                moved = f"without {', '.join(left)}, which {self.target} lists"
            elif target != self.target:
                moved = f"they were run for {target}, and this goes into {self.target}"
            elif not moved and not self.had_base(entry):
                moved = "the base branch was merged in after that"
        if entry["result"] == "passed" and moved:
            return Gate(CHECKS, "pending", f"They passed {self.at(entry)}, but {moved}")
        return Gate(CHECKS, entry["result"], f"{self.at(entry)}: {entry['detail']}")

    def review(self, gate, scope=None):
        found, entries = self.judge(gate, scope), self.entries(gate)
        ran = [e for e in entries if e["result"] in RAN]
        tried = next((e for e in entries if e["result"] == "unavailable" and e["tree"] == self.tree), None)
        if tried and ran and tried["at"] > ran[0]["at"] and (found.findings or found.reworded):
            found.text += f". A later attempt could not be run: {tried['detail']}"
        # Only uncommitted work is left to review if the rest was, unless everything has to be held against another text.
        rest = self.dirty and self.fork and not found.reworded and self.cover(ran, self.tree_at(self.head), self.head) is not None
        found.since = self.head if rest else self.fork
        return found

    def history(self):
        """The files at each commit since the base, newest first."""
        return (git("log", "--format=%T", self.head, "--not", self.fork, cwd=self.root, check=False) or "").split()

    def judge(self, gate, scope):
        entries = self.entries(gate)
        ran = [e for e in entries if e["result"] in RAN]
        path = self.cover(ran, self.tree, None if self.dirty else self.head) if self.fork else None
        if path:
            # Together they span every commit since the base, so a finding on any of those has to be settled, also if a wide review on
            # top did not raise it again. One on files that were changed before they were committed is not in there.
            left = []
            for tree in dict.fromkeys([*(e["tree"] for e in path), *self.history()]):
                left += [f for f in self.left_on(ran, tree, tip=tree in (self.tree, path[0]["tree"])) if f not in left]
            if left:
                return Gate(gate, "failed", f"{len(left)} unresolved, from the review {self.at(path[0])}", left)
            # A retry on these files may have reached no reviewer. Keep the prior result as context only.
            if any(e["result"] == "unavailable" and e["tree"] == self.tree and e["at"] > path[0]["at"] for e in entries):
                return self.unproven(gate, entries)
            if other := next((e["scope"] for e in path if e.get("scope") and self.id not in e["scope"]), None):
                found = Gate(gate, "pending", f"It was held against {', '.join(map(self.tracker.ref, sorted(other)))}, not against {self.tracker.ref(self.id)}")
                found.reworded = True
                return found
            # One that is gone counts as changed, unless the tickets were never read. What is saved in `scope` was a full answer.
            changed = sorted({i for e in path for i, was in (e.get("scope") or {}).items()
                              if scope and scope.get(i) != was and (i in scope or self.all_read or self.saved.get("scope"))})
            # Without any text to compare with, a code review can still be all there is to do offline. A cross-review needs the issue anyway.
            unknown = (scope or gate == CROSS) and not all(e.get("scope") for e in path)
            # Ralph reviews each ticket as it builds it, and `committed` names those that are left. But from the last review by anyone
            # else on down, each has to know every ticket that Ralph did not build, or only the latest work was held against a new one.
            built = {i for e in path if e.get("by") == "ralph" for i in e.get("scope") or ()}
            below = itertools.dropwhile(lambda e: e.get("by") == "ralph", path)
            added = [] if unknown else sorted({i for e in below for i in set(scope or ()) - built - set(e["scope"])})
            if changed or unknown or added:
                gone = [i for i in changed if i not in scope]
                why = f"{', '.join(map(self.tracker.ref, gone))} is not part of this any more" if gone else \
                    f"the text of {', '.join(map(self.tracker.ref, changed))} has changed since" if changed else \
                    f"it was not saved what {self.tracker.ref(self.id)} said then" if unknown else \
                    f"{', '.join(map(self.tracker.ref, added))} was added since"
                found = Gate(gate, "pending", f"It passed {self.at(path[0])}, but {why}")
                found.reworded = True
                return found
            # Not the saved result: once its findings are rejected with evidence, a review has nothing against the code.
            return Gate(gate, "skipped" if any(e["result"] == "skipped" for e in path) else "passed",
                        self.at(path[0]) + (f": {path[0]['detail']}" if path[0]["detail"] else ""))
        if ran and (left := self.left_on(ran, ran[0]["tree"], tip=ran[0]["tree"] == self.tree)):
            return Gate(gate, "failed", f"{len(left)} unresolved, from the review {self.at(ran[0])}. It does not cover what is here now", left)
        return self.unproven(gate, entries)

    def acceptance(self):
        """The factory's scenarios, which only it can run."""
        state = (self.state.get("finish") or {}).get("acceptance")
        if not state:
            return []
        name, failed = "acceptance", [r["behaviour"] for r in state["results"] if r["result"] == "failed"]
        if self.tree_at(state["head"]) != self.tree:
            return [Gate(name, "pending", "The scenarios were not tried on what is here now")]
        if state["reason"]:
            return [Gate(name, "unavailable", f"They could not be run: {state['reason']}")]
        if failed:
            return [Gate(name, "failed", f"at {state['head'][:9]}: {'; '.join(failed)}")]
        if untried := [r["behaviour"] for r in state["results"] if r["result"] == "not_run"]:
            return [Gate(name, "unavailable", f"Not tried at {state['head'][:9]}: {'; '.join(untried)}")]
        return [Gate(name, "passed", f"at {state['head'][:9]}")]

    def local(self, scope=None):
        """Only what this clone knows, for a run that asks GitHub itself. `scope` is what the issue says now."""
        return [self.checks(), self.review(CODE, scope), self.review(CROSS, scope)] if self.head else []

    # --- GitHub, now --------------------------------------------------------------

    all_read = False  # whether `ask_issue` could read the tickets too

    def approval(self, raw, labels):
        """(gate, tickets, trouble). The tickets are None if what they say was not approved, or if `trouble` kept them from being read."""
        name, tickets, trouble = "approval", None, None
        if self.factory:
            from approval import Untrusted, Withdrawn
            try:
                since, tickets = self.tracker.approved_at(raw), self.tracker.tickets()
            except (Withdrawn, Untrusted) as error:
                return Gate(name, "failed", str(error)), None, None
            except NO_ANSWER as error:  # someone else may have changed one of them
                return Gate(name, "unavailable", f"The tickets could not be read: {why_not(error)}"), None, error
            return Gate(name, "passed", f"{self.tracker.approver} gave it on {since[:10]}"), tickets, None
        try:
            tickets = self.tracker.tickets()
        except NO_ANSWER as error:
            trouble = error
        if self.tracker.kind != "github":
            return Gate(name, "skipped", "This tracker has none"), tickets, trouble
        return approval_now(self.id, labels, self.saved), tickets, trouble

    def ask_issue(self):
        """(hold, approval, tickets, issues), all from now. What the issue itself says counts also if its tickets cannot be read."""
        raw = self.tracker.fetch(self.id) if self.factory else None
        spec = self.tracker.plain_issue(raw) if raw else self.tracker.spec()
        approval, tickets, trouble = self.approval(raw, spec.get("labels", []))
        self.all_read = tickets is not None
        if approval.result == "passed":
            self.evidence.approved()
        issues = {t["id"]: t for t in [*(tickets or []), spec]}
        held = [self.tracker.ref(i) for i, t in issues.items() if HUMAN in t.get("labels", []) and not t.get("closed")]
        if spec.get("closed"):
            hold = Gate("hold", "failed", f"#{self.id} is closed")
        elif held:
            hold = Gate("hold", "failed", f"{', '.join(sorted(held))} waits for a person (`{HUMAN}`)")
        elif trouble:
            hold = Gate("hold", "unavailable", f"The tickets could not be read: {why_not(trouble)}")
        else:
            hold = Gate("hold", "passed", "Nothing waits for a person")
        scope = scope_of(*issues.values())
        if self.all_read and self.saved.get("scope") != scope:
            with self.evidence.edit() as data:
                data["scope"] = scope
        return hold, approval, tickets, list(issues.values())

    def scope(self):
        """What the issue says now or, if it cannot be read, what it said when it was last seen."""
        try:
            issues = self.ask_issue()[3]
            if self.all_read:
                return scope_of(*issues)
            trouble = "its tickets are not known"
        except NO_ANSWER as error:
            trouble = why_not(error)
        print(f"The issue could not be read, so its text as last seen is used, if it ever was: {trouble}", file=sys.stderr)
        return self.saved.get("scope")

    def on_github(self):
        """Whether the work can have a pull request. Where the tickets are says nothing about that. Raises if it cannot be told."""
        if self.tracker.kind == "github" or self.known_pr:
            return True
        url = git("remote", "get-url", "origin", cwd=self.root, check=False)
        if not url:
            return False
        try:
            run_gh(self.root, "repo", "view")
        except TrackerError as error:
            if "none of the git remotes" in str(error) or not shutil.which("gh") and "github" not in url.lower():
                return False
            raise
        return True

    def ask_pull_request(self):
        """This branch's pull requests: an open one first, then the one that is known to be ours."""
        if not self.branch:
            return []
        found = [p for p in json.loads(run_gh(self.root, "pr", "list", "--head", self.branch, "--state", "all", "--limit", "50",
                                              "--json", PR_FIELDS)) if not p["isCrossRepository"]]
        opened = [p for p in found if p["state"] == "OPEN"]
        ended = [p for p in found if p["state"] != "OPEN" and (
            p["url"] == self.known_pr or self.head and self.ancestor(p["headRefOid"], self.head))]
        if pr := next(iter(opened or ended), None):
            with self.evidence.edit() as data:
                data["pr"] = {**{k: pr[k] for k in ("url", "state", "headRefOid", "baseRefName")}, "at": now()}
        return opened or ended[:1]

    def pull_request(self, found):
        if len(found) > 1:
            return Gate(PR, "failed", f"{self.branch} has several: {', '.join(p['url'] for p in found)}")
        if not found:
            if self.known_pr:
                return Gate(PR, "failed", f"{self.known_pr} is not a pull request of {self.branch or 'a branch here'} any more")
            return Gate(PR, "pending", "There is none yet")
        pr, = found
        same, there = pr["headRefOid"] == self.head, pr["headRefOid"][:9]
        what = f"{pr['url']} ({'draft' if pr['isDraft'] else 'ready for review'})"
        if pr["state"] == "CLOSED":
            return Gate(PR, "failed", f"{pr['url']} was closed without merging")
        if pr["state"] == "MERGED":
            return Gate(PR, "passed", f"{pr['url']} was merged", state="MERGED") if same and not self.dirty else Gate(
                PR, "pending", f"{pr['url']} was merged at {there}, without what is here now", state="MERGED")
        if same:
            return Gate(PR, "passed", f"{what} is at {there}")
        if not self.head:
            return Gate(PR, "pending", f"{what} is at {there}, but the local branch is missing", state="OPEN")
        if self.ancestor(pr["headRefOid"], self.head):
            return Gate(PR, "pending", f"{what} is at {there}, and the newer commits here are not pushed")
        return Gate(PR, "failed", f"{what} is at {there}, which is not in the branch here")

    def ci(self, pr):
        if not pr or pr["state"] == "CLOSED":
            return Gate("CI", "pending", "There is no open pull request to run it on")
        if pr["headRefOid"] != self.head:
            return Gate("CI", "pending", f"Its results are for {pr['headRefOid'][:9]}, not for what is here")
        if self.dirty and pr["state"] == "OPEN":
            return Gate("CI", "pending", f"Its results are for {self.head[:9]}, without the uncommitted changes")
        at, rollup = f"at {self.head[:9]}", pr["statusCheckRollup"] or []
        names = {"fail": [], "pending": [], "pass": []}
        for check in latest_checks(rollup):
            names[check["bucket"]].append(check["name"])
        for bucket, result in (("fail", "failed"), ("pending", "pending"), ("pass", "passed")):
            if names[bucket]:
                if all(c.get("conclusion") == "SKIPPED" for c in rollup):
                    result = "skipped"
                return Gate("CI", result, f"{at}: {', '.join(names[bucket])}")
        finish = self.state.get("finish") or {}
        waited = finish.get("head") == self.head and str(finish.get("ci")).startswith("not run: the pull request has no checks")
        if waited or not git("ls-tree", self.head, ".github/workflows/", cwd=self.root):
            return Gate("CI", "skipped", "This pull request has no checks")
        return Gate("CI", "pending", f"No check has started {at}")

    def reviews(self, pr):
        if not pr or pr["state"] == "CLOSED":
            return Gate(REVIEWS, "pending", "There is no open pull request to review")
        latest = {}  # of each person who can write here
        for review in sorted(pr["reviews"] or [], key=lambda r: r["submittedAt"] or ""):
            if review["state"] in ("APPROVED", "CHANGES_REQUESTED", "DISMISSED") and review["authorAssociation"] in TRUSTED:
                latest[(review["author"] or {}).get("login", "a deleted account")] = review
        states = [r["state"] for r in latest.values()]
        if "CHANGES_REQUESTED" in states or pr["reviewDecision"] == "CHANGES_REQUESTED":
            asked = {w: (r.get("commit") or {}).get("oid") for w, r in latest.items() if r["state"] == "CHANGES_REQUESTED"}
            # Without a known commit it may be about what is here now.
            here = [w for w, oid in asked.items() if not oid or oid == self.head and not self.dirty]
            if here or not asked:
                return Gate(REVIEWS, "failed", f"{', '.join(here) or 'A reviewer'} asked for changes")
            return Gate(REVIEWS, "pending", "; ".join(f"{w} asked for changes at {oid[:9]}" for w, oid in asked.items()) +
                        ", before what is here now")
        approved = {w: (r.get("commit") or {}).get("oid") for w, r in latest.items() if r["state"] == "APPROVED"}
        if approved and not any(oid and oid == self.head for oid in approved.values()):
            if unknown := [w for w, oid in approved.items() if not oid]:
                return Gate(REVIEWS, "pending", f"GitHub does not say which commit {', '.join(unknown)} approved. Check whether it was "
                            f"{pr['headRefOid'][:9]}, or have that approved again")
            return Gate(REVIEWS, "pending", "The approval is for an earlier commit")
        if pr["reviewDecision"] == "REVIEW_REQUIRED" or "DISMISSED" in states and "APPROVED" not in states:
            return Gate(REVIEWS, "pending", "The approval was withdrawn" if "DISMISSED" in states else "An approval is required")
        if "APPROVED" in states:
            return Gate(REVIEWS, "passed", f"Approved at {self.head[:9]}")
        return Gate(REVIEWS, "skipped", "None is required")

    def base_tip(self, name):
        """Where that branch is now, asked without fetching, so nothing here moves. Raises if origin does not answer."""
        if not git("remote", "get-url", "origin", cwd=self.root, check=False):
            return commit_at(f"refs/heads/{name}", self.root)
        answer = subprocess.run(["git", "ls-remote", "origin", f"refs/heads/{name}"], cwd=self.root, capture_output=True, text=True,
                                timeout=30, env=dict(os.environ, GIT_TERMINAL_PROMPT="0"))
        if answer.returncode:
            raise OSError(answer.stderr.strip())
        return answer.stdout.split()[0] if answer.stdout else None

    def base_branch(self, pr):
        """(gate, why the checks are out of date, if they are)."""
        if pr and pr["state"] != "CLOSED":
            self.target = pr["baseRefName"]
        name = self.target
        if pr and pr["state"] == "MERGED":
            return Gate("base", "passed", f"It was merged into {name}"), None
        try:
            tip = self.base_tip(name)
        except (OSError, subprocess.TimeoutExpired):
            return Gate("base", "unavailable", f"origin could not be asked where {name} is"), None
        if not tip:
            return Gate("base", "failed", f"{name} does not exist any more"), None
        # The pull request may go into another branch than before. Then other changes are part of it.
        self.tip = commit_at(tip, self.root) or commit_at(f"refs/remotes/origin/{name}", self.root)
        self.fork = self.forked_from(self.tip)
        if self.head and self.ancestor(tip, self.head):
            return Gate("base", "passed", f"{name} is at {tip[:9]}, which is in the branch"), None
        if self.merging and self.ancestor(tip, self.merging):
            return Gate("base", "passed", f"{name} is at {tip[:9]}, which is being merged in"), None
        if pr and pr["mergeable"] == "CONFLICTING":
            return Gate("base", "failed", f"The pull request conflicts with {name}"), f"the branch conflicts with {name}"
        # Where the base was when the checks ran does not matter, because they ran on files without it.
        why = f"{name} moved" + (f" from {self.fork[:9]}" if self.fork else "") + f" to {tip[:9]}, which is not in the branch"
        return Gate("base", "pending", why), why

    def committed(self, tickets, merged):
        """Whether everything that was asked for is committed. `merged` if the pull request was, with this commit."""
        name, current = "work", self.state.get("current")
        if not self.head:
            return Gate(name, "pending", "There is no branch for it")
        if current:
            return Gate(name, "pending", f"Ralph is in the middle of {current['id']}, after {current['attempts']} attempt(s)")
        if self.ralph and tickets is None:
            return Gate(name, "unavailable", "It is unknown which tickets are left")
        if self.ralph:
            beyond = ["--not", self.fork] if self.fork and not merged else []  # once merged, the base may hold all of it
            done = git("log", "--format=%(trailers:key=Ralph-Ticket,valueonly)", self.head, *beyond, cwd=self.root).split()
            if left := [self.tracker.ref(t["id"]) for t in tickets if not t["closed"] and t["id"] not in done]:
                return Gate(name, "pending", f"Not built yet: {', '.join(left)}")
        if self.merging:
            return Gate(name, "pending", "The merge has not been committed")
        if self.dirty:
            return Gate(name, "pending", "There are uncommitted changes")
        if self.fork == self.head and not merged:
            return Gate(name, "pending", "Nothing is committed")
        return Gate(name, "passed", f"It is committed at {self.head[:9]}")

    def gates(self):
        """Every gate, in the order in which work passes them."""
        # What cannot be read now still says what it did when it was last seen, so nothing that was open passes for the lack of an answer.
        tickets, scope, found, published, away = None, self.saved.get("scope"), [], True, None
        try:
            hold, approval, tickets, issues = self.ask_issue()
            scope = {**({} if self.all_read else scope or {}), **scope_of(*issues)}
        except NO_ANSWER as error:
            seen = self.saved.get("approval")
            hold = Gate("hold", "unavailable", f"The issue could not be read: {why_not(error)}")
            approval = Gate("approval", "unavailable", f"It was last seen on {seen[:10]}" if seen else "It cannot be seen now")
        try:  # on its own, so that a failure here takes back nothing that the issue said
            if published := self.on_github():
                found = self.ask_pull_request()
        except NO_ANSWER as error:
            away = f"GitHub could not be asked: {why_not(error)}"
        pr = found[0] if found else None
        base, moved = self.base_branch(pr)
        if away:
            last = f"The last one known is {self.known_pr}" if self.known_pr else "It is unknown whether there is one"
            remote = [Gate(PR, "unavailable", f"{last}. {away}"),
                      Gate("CI", "unavailable", "It cannot be seen now"), Gate(REVIEWS, "unavailable", "They cannot be seen now")]
        elif published:
            remote = [self.pull_request(found), self.ci(pr), self.reviews(pr)]
        else:
            remote = [Gate(name, "skipped", "This repository is not on GitHub") for name in (PR, "CI", REVIEWS)]
        over = bool(pr) and pr["state"] == "MERGED"
        # Uncommitted work is committed first. A new base is merged in after that, and then checked with it.
        ours = [self.checks(None if self.dirty else moved, over), self.review(CODE, scope), self.review(CROSS, scope)] if self.head else [
            Gate(name, "pending", "There is nothing to run it on") for name in (CHECKS, CODE, CROSS)]
        merged = over and pr["headRefOid"] == self.head
        return [hold, approval, self.committed(tickets, merged), base, *ours, *self.acceptance(), *remote]

    # --- what now -------------------------------------------------------------------

    def merged(self, gates):
        """Whether the pull request was, with everything that is here."""
        return any(g.name == PR and g.result == "passed" and g.state == "MERGED" for g in gates)

    def finished(self, gates):
        """A draft can be merged while tickets are left. Then Ralph goes on with those."""
        return self.merged(gates) and all(g.fine for g in gates if g.name == "work")

    def next_step(self, gates):
        """One step: what went wrong first, then what is missing, in the order in which work passes the gates."""
        if self.finished(gates):
            return "Nothing. The pull request was merged."
        found, here = {g.name: g for g in gates}, f"python3 {Path(__file__).resolve()}"
        runner = "factory" if self.factory else "ralph"
        last = self.state.get("builder") or self.state.get("author")  # older runs saved only who finished something
        builder = " --builder agy" if last == "agy" else ""  # unnamed, another provider would go on with its work
        go_on = f"`python3 {SKILLS / runner / 'scripts' / runner}.py run {self.id}{builder}`"
        running = self.state.get("current")
        target = "" if self.target == self.base.removeprefix("origin/") else f" --base origin/{self.target}"
        check = f"`{here} checks {self.id}{target}`"

        def ids(name):
            return ", ".join(f["id"] for f in found[name].findings)
        conflict = ("base", "failed", f"Run {go_on}, which merges the base branch in." if self.ralph else
                    "Merge the base branch in and resolve the conflicts.")
        behind = ("base", "pending", f"Run {go_on}, which merges the base branch in." if self.ralph else
                  f"Fetch and merge the base branch, then run {check}.")
        start = (found[CODE].since or "")[:9]
        since = f" --since {start}" if start else ""
        steps = [
            ("hold", "failed", "Stop, and take it to the user, with any finding above. Only they remove the label or reopen the issue."),
            ("approval", "failed", "Stop, and ask the user. Only they can approve it again."),
            ("approval", "pending", f"Stop, and ask the user whether they still want this. Then they label it `{AGENT}`, or you save their "
             f"answer with `{here} authorize {self.id} --user-decided`."),
            *([(PR, "passed", f"Go on with {go_on}, which builds what is left after the merge.")] if self.merged(gates) else []),
            (PR, "failed", "Stop, and ask the user what to do about the pull request. Do not open another."),
            (CHECKS, "failed", f"Go on with {go_on}." if running else f"Fix what fails, then run {check}."),
            (CODE, "failed", f"Go on with {go_on}, which starts at {ids(CODE)}." if running else
             f"Settle {ids(CODE)}. Fix it, then check and review the new code. Or reject it with evidence, with `{here} settle {self.id} "
             "<finding> rejected --note <evidence>`. Only the user can reject a blocker."),
            (CROSS, "failed", f"Settle {ids(CROSS)} as `dev:cross-review` describes. Only the user can reject a blocker."),
            ("acceptance", "failed", "Show the user what failed. They decide whether it has to be fixed."),
            *([] if self.dirty else [conflict]),
            ("CI", "failed", "Read the log of what failed, and fix it." if not self.ralph else f"Run {go_on}, which fixes CI."),
            (REVIEWS, "failed", "Read the review, and make the changes it asks for."),
        ]
        if not self.head and found[PR].state == "OPEN":
            steps.append((PR, "pending", f"Restore the local branch {self.branch} from the existing pull request, then resume."))
        if self.empty and not running and not self.ralph:
            steps.append(("work", "pending", "Build it. There is nothing yet."))
        if self.ralph and not self.dirty or running:
            steps.append(("work", "pending", f"Go on with {go_on}."))
        for lack in ("pending", "unavailable"):  # these do not need GitHub
            if lack == "pending" and not self.dirty:
                steps.append(behind)
            steps += [(CHECKS, lack, f"Run {check} in the worktree."),
                      (CODE, lack, f"Run `dev:code-review` on everything since {start or 'the base branch'}, uncommitted work included, and save "
                       f"the outcome with `{here} record {self.id} {CODE} <result>{since}`.")]
        steps += [("work", "pending", "Commit what was checked and reviewed."), conflict, behind]
        for lack in ("pending", "unavailable"):
            steps += [(CROSS, lack, f"Run `dev:cross-review` on the branch with `--issue {self.id}`. It saves its own outcome."),
                      ("acceptance", lack, "Tell the user that the finished work was not tried against the scenarios.")]
        steps += [(name, "unavailable", "Leave GitHub alone, and run this again once it can be reached.")
                  for name in ("hold", "approval", "work", "base", PR, "CI", REVIEWS)]
        steps += [
            (PR, "pending", f"Run {go_on}, which publishes it." if self.ralph else
             "Push the branch. Open a draft pull request only if there is none."),
            ("CI", "pending", "Wait for CI, and run this again."),
            (REVIEWS, "pending", "Ask the user for the review, once any changes that were asked for are made. An agent cannot give it."),
        ]
        for name, result, text in steps:
            if name in found and found[name].result == result:
                return text
        return "The user decides about merging. No agent does that."

    def blocked(self, gates):
        """What may not happen yet, and because of which gates."""
        found = {g.name: g for g in gates}

        def open_ones(*names):
            return ", ".join(n for n in names if n in found and not found[n].fine)
        # Ralph publishes a draft that lists what is open, so findings do not keep it from that.
        publish = ["hold", "approval", *(() if self.ralph else ("work", CHECKS, CODE)), *([PR] if found[PR].result != "pending" else [])]
        # A commit stays here, so only a hold or an approval that is known to be against it keeps it back.
        against = [n for n in ("hold", "approval") if found[n].result == "failed"]
        kept = [("commit", open_ones(*against, CHECKS, CODE) if self.dirty else ""),
                ("publish", open_ones(*publish) if self.dirty or not found[PR].fine else ""), ("merge", open_ones(*found))]
        return [] if self.finished(gates) else [f"{what} ({why})" for what, why in kept if why]

    def show(self):
        gates = self.gates()
        where = f"{self.branch} at {self.head[:9]}, {self.work or 'without a worktree'}" if self.head else "no branch"
        print(f"{self.tracker.ref(self.id)} in {self.evidence.repository}: {where}")
        for gate in gates:
            print(f"  {gate.name}: {gate.result}. {gate.text}")
            for f in gate.findings:
                print(f"    {f['id']} ({f['severity']}, {f['state']}) {f['location']}: {f['problem']}" + (f" Note: {f['note']}" if f["note"] else ""))
        print(f"Next: {self.next_step(gates)}")
        if kept := self.blocked(gates):
            print(f"Not yet: {'; '.join(kept)}")
        return 0 if self.finished(gates) or all(g.fine for g in gates) else 2


# --- saving what a session did ------------------------------------------------------


def primary():
    """The main checkout."""
    return Path(worktree.worktrees(Path.cwd())[0]["path"])


def finding(text):
    match = re.fullmatch(r"(blocker|should[- ]fix|minor):\s*(\S+)\s+(\S.*)", text.strip(), re.S)
    if not match:
        raise argparse.ArgumentTypeError("write it as `<blocker|should-fix|minor>: <file:line> <what is wrong>`")
    return {"severity": match[1].replace(" ", "-"), "location": match[2].rstrip(":"), "problem": match[3]}


class Session(Resume):
    """The same, for the checkout this is run in. What is saved belongs to the files in it."""

    def find_work(self):
        super().find_work()
        known, self.work = self.branch, Path(git("rev-parse", "--show-toplevel", cwd=os.getcwd()))
        self.branch = git("branch", "--show-current", cwd=self.work)
        if not self.branch or self.branch == self.base.removeprefix("origin/"):
            raise Failure("run this in the issue's worktree, on a branch of its own")
        if self.ralph and self.branch != known:
            raise Failure(f"Ralph's work on this is on {known}, not on {self.branch}")

    def measure(self):
        super().measure()
        if not self.fork:
            raise Failure(f"{self.branch} has nothing in common with {self.base} as it is here. Fetch that, or name its base branch with --base")

    def save(self, gate, result, **more):
        return self.evidence.add(gate, result, self.tree, base=self.tip, head=self.head, merging=self.merging, scope=self.scope(),
                                 branch=self.branch, base_ref=self.base, **more)


def run_checks(root, args):
    session = Session(root, args.issue, args.base)
    commands = args.commands or session.listed()
    if not commands:
        raise Failure(f"{worktree.CONFIG} lists no checks on {session.base}. Name each with --run")
    result, detail = "passed", ", ".join(f"`{c}`" for c in commands)
    for command in commands:
        print(f"$ {command}", flush=True)
        good = not subprocess.run(command, shell=True, cwd=session.work, stdin=subprocess.DEVNULL).returncode
        changed = tree_of(session.work) != session.tree  # after each, because a later one may put the files back
        if changed:
            print("The files changed meanwhile, so nothing is proven about what is here now. See `git status`, then run it again.", file=sys.stderr)
        if not good:  # it began on the files as they were, so this is true of them
            result, detail = "failed", f"`{command}` failed"
        elif changed:  # the rest would run on other files
            result, detail = "unavailable", f"the files changed while `{command}` ran"
        if result != "passed":
            break
    session.save(CHECKS, result, detail=detail, commands=commands, failed_command=command if result == "failed" else None)
    print(result)
    return 0 if result == "passed" else 2


def record(root, args):
    if args.gate == CHECKS and args.result in ("passed", "failed"):
        raise Failure("`checks` runs them and saves the result itself")
    if args.result in ("skipped", "unavailable") and not args.note.strip():
        raise Failure("say why with --note")
    if args.result == "skipped" and not args.user_decided:
        raise Failure("only the user can decide to go without it. Ask, then use --user-decided")
    if (args.result == "failed") != bool(serious(args.finding)):
        raise Failure("a review has failed if it has a finding above minor, and only then. Give each with --finding")
    session = Session(root, args.issue, args.base)
    # Unless it is claimed, a review of uncommitted work says nothing about earlier commits, which may have findings open.
    start = commit_at(args.since, session.work) if args.since else session.head if session.dirty else session.fork
    if not start:
        raise Failure(f"there is no commit {args.since}")
    ran = [e for e in session.entries(args.gate) if e["result"] in RAN]
    if args.result in FINE and (left := session.left_on(ran, session.tree, tip=True)):
        raise Failure(f"a review of exactly this code left {', '.join(f['id'] for f in left)} open. Settle that first")
    entry = session.save(args.gate, args.result, start=start, detail=args.note, findings=args.finding)
    print("\n".join([args.result, *(f"{f['id']} {f['location']}: {f['problem']}" for f in entry["findings"])]))


def settle(root, args):
    if not args.note.strip():
        raise Failure("the note is empty. Say what was done, or give the evidence")
    with Evidence(root, open_tracker(root, args.issue).id).edit() as data:
        known = [f for e in data["entries"] for f in e["findings"] if f["id"] == args.id]
        if not known:
            raise Failure(f"there is no finding {args.id}. One from a cross-review is settled with cross_review.py")
        if args.state == "rejected" and known[0]["severity"] == "blocker" and not args.user_decided:
            raise Failure(f"{args.id} is a blocker, so only the user can reject it. Ask, then use --user-decided")
        for f in known:
            f.update(state=args.state, note=args.note, decided_by="user" if args.user_decided else "author")
    print(f"{args.id} {args.state}")


def authorize(root, args):
    if not args.user_decided:
        raise Failure("only the user can confirm that they want this. Ask, then use --user-decided")
    Evidence(root, open_tracker(root, args.issue).id).requested()
    print("authorized")


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    made = {name: commands.add_parser(name) for name in ("resume", "checks", "record", "settle", "authorize")}
    for name, p in made.items():
        p.add_argument("issue", help="the issue's number, or the spec's folder in .scratch/")
        if name not in ("settle", "authorize"):
            p.add_argument("--base", help="the branch it goes into (default: the saved one, or the default branch)")
    made["checks"].add_argument("--run", dest="commands", action="append", metavar="COMMAND",
                                help=f"instead of the checks in {worktree.CONFIG}; repeatable")
    made["record"].add_argument("gate", choices=[CHECKS, CODE, CROSS])
    made["record"].add_argument("result", choices=[*RAN, "unavailable"])
    made["record"].add_argument("--finding", type=finding, action="append", default=[],
                                help="<blocker|should-fix|minor>: <file:line> <what is wrong>; repeatable")
    made["record"].add_argument("--since", metavar="COMMIT", help="where the reviewed diff began (default: the last commit if there is "
                                "uncommitted work, or else the base branch)")
    made["record"].add_argument("--note", default="", help="who reviewed it, or why it did not happen")
    made["settle"].add_argument("id")
    made["settle"].add_argument("state", choices=["fixed", "rejected"])
    made["settle"].add_argument("--note", required=True, help="what was done, or the evidence against the finding")
    for name in ("record", "settle", "authorize"):
        made[name].add_argument("--user-decided", action="store_true", help="the user made this decision")
    args = parser.parse_args()
    act = {"resume": lambda root, args: Resume(root, args.issue, args.base).show(), "checks": run_checks, "record": record, "settle": settle,
           "authorize": authorize}
    try:
        sys.exit(act[args.command](primary(), args))
    except (Failure, TrackerError, OSError, worktree.Failure, cross_review.Failure) as error:
        sys.exit(f"gates: {error}")


if __name__ == "__main__":
    main()
