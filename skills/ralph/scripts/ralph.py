#!/usr/bin/env python3
"""Build a spec's tickets unattended, one fresh sandboxed agent at a time, ending in one draft pull request.

  run     work through the tickets; run it again to continue after a stop
  status  show where a run stands

This script owns git and GitHub. Agents only edit files. Exit codes: 0 every ticket is built and nothing
needs a person, 2 finished with something for a person, 1 stopped early, 130 interrupted.
"""
import argparse
import contextlib
import json
import os
import re
import secrets
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
from collections import Counter
from pathlib import Path

SKILLS = Path(__file__).resolve().parents[2]
for folder in ("cross-review/scripts", "setup/scripts"):
    sys.path.insert(0, str(SKILLS / folder))
import agy_builder  # noqa: E402
import containment  # noqa: E402
import reasoning  # noqa: E402
import cross_review  # noqa: E402
import sandbox_check  # noqa: E402
import scratch  # noqa: E402
from basics import RemoteError, Stop, git, say  # noqa: E402
from issue_claim import (Busy, Claims, check_built, check_prs, children_of, merged_partial, open_issue, own_pr, owner_file,  # noqa: E402
                         recover_draft, save_draft, spec_slug, worktree)
import gates  # noqa: E402
from gates import PROGRESS  # noqa: E402
from tracker import AGENT, HUMAN, TrackerError, latest_checks, open_tracker  # noqa: E402

PROMPTS = SKILLS / "ralph/prompts"
CONFIG = "docs/agents/factory.json"
LIMITS = {"attemptsPerTicket": 3, "ciFixRounds": 2, "noOutputMinutes": 10, "iterationMinutes": 60, "iterationsPerTicket": 2}
POLL = float(os.environ.get("DEV_RALPH_POLL", 20))  # seconds between looks at CI
MAX_INSTALLS = 3
MAX_MERGES = 3  # of the base branch in one run, while waiting for CI
PATIENCE = 6  # looks at GitHub before its answer about conflicts is taken as it is
REVIEW_SECONDS = cross_review.TIMEOUT
NO_CI = "not run: the pull request has no checks"
PROTECTED = re.compile(r"(\.github|docs/agents)/|\.gitmodules$")
PACKAGE = re.compile(r"(@[\w.-]+/)?[A-Za-z0-9][\w.-]*(\[[\w,-]+\])?((@|==|[~^<>=!]=?)[\w.*^~<>=-]+)?")
TEST_FILE = re.compile(r"(^|/)(tests?|__tests__|specs?|fixtures|e2e|stories)/|[._-](test|spec|stories)\.", re.I)
MIGRATION = re.compile(r"(^|/)(migrations?|migrate)/(?!.*\.(json|md)$|.*__init__\.py$)", re.I)
SCREEN = re.compile(r"\.(tsx|jsx|vue|svelte|astro|html|erb|css|scss|less)$", re.I)
SECRET_FILE = re.compile(r"(^|/)(\.env(?!.*\.(example|sample|template)$)[^/]*|\.npmrc|\.yarnrc\.yml|\.netrc|\.pypirc)$")
LOCKFILES = ["package-lock.json", "pnpm-lock.yaml", "yarn.lock", "uv.lock", "poetry.lock", "Cargo.lock", "go.sum"]
MANIFESTS = {*LOCKFILES, "package.json", "pyproject.toml", "requirements.txt", "Cargo.toml", "go.mod", "Gemfile"}
TEXT, WORDS = {"type": "string"}, {"type": "array", "items": {"type": "string"}}
FIELDS = {"status": {"type": "string", "enum": ["done", "needs_human", "needs_dependency"]}, "summary": TEXT,
          "question": TEXT, "dependencies": WORDS, "notes": TEXT,
          "disputes": {"type": "array", "items": {
              "type": "object", "additionalProperties": False, "required": ["id", "evidence"],
              "properties": {"id": TEXT, "evidence": TEXT}}}}
TIDIED = {"type": "object", "additionalProperties": False, "required": ["notes", "outdated"], "properties": {"notes": WORDS, "outdated": WORDS}}
OUTCOME = {"type": "object", "additionalProperties": False, "required": list(FIELDS), "properties": FIELDS}


# Commands that nobody watches: a failure to reach GitHub or a model is raised, to be retried.
UNATTENDED = ("watch", "daily")


def outage(error):
    """Retry positive signs of a temporary failure, whichever CLI reported it."""
    if isinstance(error, (subprocess.TimeoutExpired, TimeoutError, ConnectionError)):
        return True
    if not isinstance(error, (RemoteError, TrackerError)):
        return False  # Local setup and check output can contain the very same words.
    return cross_review.out_of_usage(error) or bool(re.search(
        r"\b(?:HTTP(?:/\d(?:\.\d)?)?|status(?: code)?|API error|returned error)\s*[:=]?\s*(?:408|429|5\d\d)\b|"
        r"rate[ _-]?limit|too many requests|overloaded|temporarily unavailable|"
        r"service unavailable|bad gateway|gateway timeout|error connecting|could not (?:resolve (?:host|hostname|proxy)|connect)|"
        r"failed to (?:connect|reach)|can(?:not|'t) reach the API|connection (?:failed|reset|refused|timed out|closed)|"
        r"i/o timeout|unexpected EOF|no route to host|the remote end hung up unexpectedly|"
        r"network (?:error|is unreachable)|temporary failure in name resolution|TLS handshake timeout|timed out after \d+ seconds|"
        r"\b(?:EAI_AGAIN|ECONNRESET|ETIMEDOUT|ENETUNREACH|ECONNREFUSED)\b", str(error), re.I))


class HandOver(Exception):
    """This piece of work needs a person; others may still go on."""


class TimedOut(Exception):
    pass


def tail(text, size=4000):
    return text if len(text) <= size else "[...]\n" + text[-size:]


def plain(text):
    """Text from an agent or a log, made unable to mention people, close issues or hide in comments on GitHub."""
    text = re.sub(r"@(?=\w)", "@\u200b", text)
    text = re.sub(r"#(?=\d)|(?<=/issues/)(?=\d)|(?<=/pull/)(?=\d)|\bGH-(?=\d)", lambda m: m.group() + "\u200b", text)
    return text.replace("<!--", "<\u200b!--").strip()


def ensure_claim_base(claims, read_only=False, timeout=None):
    """History checks precede builder configuration, including in single-branch clones."""
    base = claims.base
    if git("rev-parse", "--verify", "-q", f"{base}^{{commit}}", cwd=claims.root, check=False):
        return
    name = base.removeprefix("origin/")
    if read_only:
        raise Busy(f"Fetch origin/{name} before checking ownership on this base")
    git("check-ref-format", f"refs/heads/{name}", cwd=claims.root)
    git("fetch", "--quiet", "origin", f"+refs/heads/{name}:refs/remotes/origin/{name}",
        cwd=claims.root, timeout=timeout)
    claims.base = f"origin/{name}"


def watch(command, cwd, env, prompt="", log=None, silent=None, limit=None, hold=(), keep=None):
    """Run it, holding the open files in `hold`. Stop it after `silent` seconds without output or `limit` seconds in all.
    Of a long output, only the first and last `keep` bytes are certain to be kept."""
    try:
        process = containment.Guarded(command, hold, cwd=cwd, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                      stderr=subprocess.PIPE)
    except OSError as error:
        return 127, "", str(error)
    began = last = time.monotonic()
    chunks = {process.stdout: [], process.stderr: []}

    def read(stream):
        nonlocal last
        while data := stream.read1(65536):
            last = time.monotonic()
            chunks[stream].append(data)
            if keep and sum(map(len, chunks[stream])) > 4 * keep:
                whole = b"".join(chunks[stream])
                chunks[stream][:] = [whole[:keep], whole[-keep:]]
            if log:
                log.write(data)
                log.flush()

    def write():
        try:
            process.stdin.write(prompt.encode())
            process.stdin.close()
        except OSError:
            pass  # it ended without reading everything

    readers = [threading.Thread(target=read, args=(s,), daemon=True) for s in chunks]
    for thread in [*readers, threading.Thread(target=write, daemon=True)]:
        thread.start()
    try:
        while process.poll() is None:
            now = time.monotonic()
            if limit and now - began > limit:
                raise TimedOut(f"it was stopped after {limit / 60:g} minutes")
            if silent and now - last > silent:
                raise TimedOut(f"it was stopped after {silent / 60:g} minutes without output")
            try:
                process.wait(timeout=0.05)
            except subprocess.TimeoutExpired:
                pass
    finally:
        process.stop()  # also whatever it left running
    for thread in readers:
        thread.join(5)
    out, err = (b"".join(chunks[s]).decode(errors="replace") for s in (process.stdout, process.stderr))
    return process.returncode, out, err


def valid(outcome):
    return (isinstance(outcome, dict) and set(outcome) == set(FIELDS)
            and outcome["status"] in FIELDS["status"]["enum"]
            and all(isinstance(outcome[k], str) for k in ("summary", "question", "notes"))
            and isinstance(outcome["dependencies"], list) and all(isinstance(d, str) for d in outcome["dependencies"])
            and isinstance(outcome["disputes"], list)
            and all(isinstance(d, dict) and set(d) == {"id", "evidence"} and all(isinstance(v, str) for v in d.values())
                    for d in outcome["disputes"]))


def review_prompts():
    """The two reviewers' prompts, from the code-review skill, so there is one copy of them."""
    text = (SKILLS / "code-review/SKILL.md").read_text().split("## Reviewer prompts", 1)[1]
    parts = re.split(r"^### (.+)$", text, flags=re.M)
    quoted = {name: "\n".join(line[1:].lstrip(" ") for line in body.splitlines() if line.startswith(">"))
              for name, body in zip(parts[1::2], parts[2::2])}
    return quoted["Both prompts start with"], quoted["Standards"], quoted["Spec"]


def context_use(log):
    """The largest context the agent reached, and its model's limit, in tokens. None where the log does not say: Codex
    does not report it, and Claude gives the limit only at the end."""
    largest = window = None
    with open(log, errors="replace") as lines:
        for line in lines:
            try:
                event = json.loads(line)
                if event["type"] == "assistant" and not event.get("parent_tool_use_id"):
                    used = event["message"]["usage"]
                    largest = max(largest or 0, sum(used.get(k) or 0 for k in (
                        "input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")))
                elif event["type"] == "result":
                    window = max(event["modelUsage"].values(), key=lambda m: m.get("outputTokens", 0)).get("contextWindow")
            except (ValueError, KeyError, TypeError, AttributeError):
                continue
    return largest, window


def size_of(run):
    """One builder run in words."""
    if run["minutes"] is None:
        return "cut off with ralph itself, so nothing was measured"
    context = "context unknown" if run["context"] is None else f"context {run['context']:,}" + (
        f" of {run['window']:,}" if run["window"] else "") + " tokens"
    return f"{run['minutes']} min, {context}, " + ("changed lines unknown" if run["lines"] is None else f"{run['lines']:,} changed lines so far")


def describe(findings):
    return "\n\n".join(f"{f['id']} ({f['severity']}) {f['location']}\n{f['problem']}\n{f['consequence']}\n"
                       f"Evidence: {f['evidence']}" for f in findings)


class Ralph:
    remote_timeout = None
    scratch = None  # the job's folder on disk for temporary files, if the operator chose one

    def __init__(self, args):
        self.args = args
        self.root = Path(git("worktree", "list", "--porcelain", cwd=os.getcwd()).splitlines()[0].split(" ", 1)[1])
        self.serial_vitest = git("config", "--local", "--bool", "--get", "dev.ralphSerialVitest",
                                 cwd=self.root, check=False) == "true"
        self.tracker = self.open_tracker()
        self.id = self.tracker.id
        self.folder = containment.git_folder(self.root) / "dev-ralph" / re.sub(r"[^\w.-]+", "-", self.id)
        self.folder.mkdir(parents=True, exist_ok=True)
        self.evidence = gates.Evidence(self.root, self.id)
        self.load()
        self.iterations, self.handed, self.coming, self.tried = 0, set(), [], set()
        self.deadline = float("inf")
        self.spent = set()  # CLIs found to be out of usage
        self.open_gates = []  # see `held_open`
        self.lock = ()  # the open lock file, which everything that works in the worktree holds too

    # The factory changes these six. See skills/factory/scripts/build.py.

    def open_tracker(self):
        return open_tracker(self.root, self.args.spec)

    def confirm_approval(self):
        """Raise if this may no longer be published."""
        if self.tracker.kind == "github":
            self.reserve_tickets(self.tracker.tickets())

    def confirm_issue(self):
        """Raise if a person put the spec on hold, or took back an approval that was there. Each step asks, because a run takes hours."""
        labels = self.tracker.spec()["labels"]
        approval = gates.approval_now(self.id, labels, self.evidence.read())
        if approval.result == "passed":  # saved before anything can stop the run, or it would not be missed once it is gone
            self.evidence.approved()
        if HUMAN in labels:
            raise Stop(f"#{self.id} waits for a person (`{HUMAN}`), so nothing more is built or published. Only the user removes that label")
        if approval.result == "failed":
            raise Stop(f"{approval.text}, so nothing more is built or published. Only the user can approve it again")
        if approval.result == "pending":
            raise Stop(f"{approval.text}, so nothing more is built or published. If you still want it, label it `{AGENT}`, or run "
                       f"`python3 {gates.__file__} authorize {self.id} --user-decided`")

    def accept(self, tickets, waiting, last=False):
        """Try the finished work from the outside, before the cross-review, and once more after it (`last`)."""

    def more_needs(self):
        return []

    def more_sections(self):
        return []

    def load(self):
        path = self.folder / "state.json"
        self.state = json.loads(path.read_text()) if path.exists() else {
            "tickets": {}, "current": None, "model": None, "author": None, "finish": {}}

    def save(self):
        temporary = self.folder / "state.tmp"
        temporary.write_text(json.dumps(self.state, indent=2))
        temporary.replace(self.folder / "state.json")

    # --- getting ready --------------------------------------------------------

    def configure(self):
        """Everything that needs no worktree: the base branch, its config, and a builder whose sandbox works."""
        self.base = self.args.base or cross_review.default_branch()
        if self.args.base and not self.base.startswith("origin/") and git(
                "rev-parse", "--verify", "-q", f"refs/remotes/origin/{self.base}", cwd=self.root, check=False):
            if git("rev-parse", "--verify", "-q", f"refs/heads/{self.base}", cwd=self.root, check=False) is None:
                self.base = f"origin/{self.base}"
        if not self.base or git("rev-parse", "--verify", "-q", f"{self.base}^{{commit}}", cwd=self.root, check=False) is None:
            raise Stop("cannot find the branch to build on; name it with --base")
        self.base = git("rev-parse", "--abbrev-ref", self.base, cwd=self.root) or self.base  # origin/HEAD -> origin/main
        # The pull request goes into the branch on GitHub, and a local one of that name may be behind it.
        if not self.base.startswith("origin/"):
            self.fetch(self.base)
            if git("rev-parse", "--verify", "-q", f"refs/remotes/origin/{self.base}", cwd=self.root, check=False):
                self.base = f"origin/{self.base}"
            elif git("remote", "get-url", "origin", cwd=self.root, check=False) and git(
                    "ls-remote", "--heads", "origin", f"refs/heads/{self.base}", cwd=self.root,
                    check=self.args.command in UNATTENDED, timeout=self.remote_timeout) != "":
                raise Stop(f"origin could not be asked about {self.base}, so it is unknown whether the local branch is up to date")
        self.read_config()
        settings = git("config", "--get-regexp", r"(url|extraheader)", cwd=self.root, check=False) or ""
        if re.search(r"://[^/\s@]*:[^/\s@]+@|authorization:", settings, re.I):
            raise Stop("this repo's git config holds a password or token, which agents could read. "
                       "Move it to a credential helper")
        self.choose_builder()

    def fetch(self, name, check=False):
        """Whether it worked. The ref is named in full, because a clone of a single branch does not keep the others up to date."""
        return git("fetch", "--quiet", "origin", f"+refs/heads/{name}:refs/remotes/origin/{name}",
                   cwd=self.root, check=check, timeout=self.remote_timeout) is not None

    def read_config(self, at=None):
        # From the base, because the branch being built must not change its own checks or limits.
        try:
            config = json.loads(git("show", f"{at or self.base}:{CONFIG}", cwd=self.root, check=False) or "")
            self.checks = config["checks"]
            self.limits = {**LIMITS, **config.get("limits", {})}
            self.setup = (config.get("worktree") or {}).get("setup")
            self.install = (config.get("dependencies") or {}).get("install")
            self.readable = (config.get("sandbox") or {}).get("readable") or []
        except (ValueError, KeyError, AttributeError):
            raise Stop(f"{CONFIG} is missing or unreadable on {self.base}. Run setup, and merge what it writes")
        if not self.checks:
            raise Stop(f"{CONFIG} on {self.base} lists no checks, so nothing could tell a good change from a bad one")

    def prepare(self):
        self.configure()
        spec = self.tracker.spec()
        self.spec = f"# {spec['title']}\n\n{spec['body']}"
        self.spec_title = spec["title"]
        self.scope = gates.scope_of(spec)
        if self.tracker.kind == "github" and AGENT in spec["labels"]:
            self.evidence.approved()
        slug = spec_slug(spec["title"], self.state.get("after_pr"))
        fresh = False
        if self.tracker.kind == "github":
            self.claims.base = self.base
            self.claims.check_worktrees(self.id)
            if not self.claims.checkout:
                fresh = True
        try:
            self.work = Path(worktree.create(self.id, slug, self.base, str(self.root), setup=False, fresh=fresh))
        except worktree.Failure as error:
            print(f"worktree: {error}", file=sys.stderr)
            raise Stop("the worktree could not be made")
        self.confirm_consent()  # another process may have fetched since the builder was chosen
        self.branch = git("branch", "--show-current", cwd=self.work)
        if not self.branch or self.branch == self.base.removeprefix("origin/"):
            raise Stop(f"{self.work} is not on a branch of its own")
        ours, foreign = self.commits()
        if foreign and not ours:
            raise Stop(f"{self.branch} already has {len(foreign)} commit(s) that ralph did not make, and they would be "
                       "published as part of this. Merge them first, or rename that branch and its worktree")
        continued = False
        if self.tracker.kind == "github":
            if self.claims.checkout:
                self.claims.check_worktrees(self.id)
                if not self.claims.checkout or self.claims.checkout["path"] != str(self.work):
                    raise Busy(f"#{self.id} changed worktrees during setup")
            continued = self.continue_partial()
            owner_file(self.work).write_text(f"{self.id} {self.branch}")
        self.clear_placeholders()  # left behind if a run was killed
        self.guard()
        current = self.state["current"]
        merging = ((current or {}).get("item") or {}).get("merge")
        if not merging:  # that installs for itself, and a builder may first have to make that possible
            self.set_up(again=continued)
        half = self.unfinished_merges()
        if half and (half != [self.head()] or not merging):
            raise Stop(f"{self.branch} holds an unfinished merge that ralph cannot go on with, because its record is lost or something was "
                       f"committed after it. Go back to before it, with `git reset --hard {half[-1][:9]}^` in {self.work}, and put your own "
                       "commits back on top")
        # Without unfinished work there is no note of ours, so whatever is there, ignored files included, is theirs.
        if git("ls-files", "--", PROGRESS, cwd=self.work) or (not current and os.path.lexists(self.work / PROGRESS)):
            raise Stop(f"{self.work} has a {PROGRESS} that ralph did not make. Ralph uses that name for its builders' notes, so rename yours")
        if self.dirty() and not current:
            raise Stop(f"{self.work} has changes that ralph did not make. Commit or remove them")
        if not current and not self.done():
            say("Running the checks before any change")
            failure = self.checked()
            self.drop_unstaged()
            if failure:
                raise Stop(f"the checks already fail, before any change.\n{failure}")

    def continue_partial(self):
        """Keep a squash-merged branch intact and start the remaining work from its base."""
        own = own_pr(self.state)
        if not own or not (built := self.done()):
            return False
        raw = open_issue(self.tracker, self.id)
        merged = merged_partial(built, children_of(self.tracker, raw), own, self.branch, self.head(), self.base)
        if not merged:
            return False
        self.guard()
        if self.state["current"] or self.dirty():
            raise Busy(f"Review unfinished work on {self.branch} before continuing after {own}")
        if self.base.startswith("origin/"):
            self.fetch(self.base.removeprefix("origin/"), check=True)
        if git("merge-base", "--is-ancestor", merged["mergeCommit"]["oid"], self.base, cwd=self.work, check=False) is None:
            raise Busy(f"{own} is not yet in {self.base}")
        self.confirm_consent()
        self.read_config()  # the updated base may have changed setup or the checks
        branch = f"{self.id}-{spec_slug(self.spec_title, merged['number'])}"
        git("checkout", "--no-overwrite-ignore", "--no-track", "-b", branch, self.base, cwd=self.work)
        self.branch = branch
        self.state["after_pr"] = merged["number"]
        self.state.pop("merges", None)
        self.state["finish"] = {}
        self.save()
        say(f"{own} was merged. Continuing on {branch} from {self.base}")
        return True

    def set_up(self, again=False):
        """Run the base branch's setup command, contained, because it may run code from this branch."""
        marker = Path(git("rev-parse", "--absolute-git-dir", cwd=self.work)) / "dev-setup-done"
        if again:
            marker.unlink(missing_ok=True)
        if not self.setup or marker.exists():
            return
        say(f"Setting up the worktree: {self.setup}")
        good, output = self.contained(self.setup, network=True, readable=[self.root], env={
            "DEV_MAIN_WORKTREE": str(self.root), "DEV_WORKTREE": str(self.work)})
        if not good:
            raise Stop(f"worktree.setup failed. It runs without your home folder and credentials.\n{output}")
        marker.touch()

    def choose_agy(self):
        """Only on request, and only with all it depends on: no other builder or reviewer takes its place."""
        if problem := agy_builder.refused(self.args):
            raise Stop(problem)
        config = git("show", f"{self.base}:docs/agents/reviewers.md", cwd=self.root, check=False) or ""
        try:
            reviewer = cross_review.choose("agy", containment.AGY_MODEL, config, config)
            cross_review.opus_fallback("agy", reviewer)
        except cross_review.NotRun as error:
            raise Stop(f"--builder agy needs Codex for its cross-review: {error}")
        if reviewer[1] != agy_builder.REVIEWER:
            raise Stop(f"--builder agy is cross-reviewed by {agy_builder.REVIEWER} only, and dev.neonReviewModel is {reviewer[1]}")
        if not cross_review.codex_can_read():
            raise Stop("--builder agy needs Codex for its cross-review, and Codex's sandbox does not work. See setup")
        good, why = sandbox_check.check("agy")
        if not good:
            raise RemoteError(f"no working sandbox to build in. agy: {why}. See setup")
        self.builder = "agy"

    def confirm_consent(self, at=None):
        """Stop an agy run if the base it goes on from, which may be newer than at the start, no longer agrees to a second provider."""
        if self.builder == "agy" and not cross_review.agreed(
                git("show", f"{at or self.base}:docs/agents/reviewers.md", cwd=self.root, check=False)):
            raise Stop(f"--builder agy cannot go on: docs/agents/reviewers.md on {self.base} no longer agrees to a second provider")

    def choose_builder(self):
        if self.args.builder == "agy":
            return self.choose_agy()
        wanted = [self.args.builder] if self.args.builder else ["claude", "codex"]
        if self.args.dangerously_skip_sandbox:
            say("WARNING: no sandbox. Agents can reach everything this user can, credentials included")
            self.builder = wanted[0]
            return
        good, why = sandbox_check.check("checks")
        if not good:
            raise Stop(f"the sandbox for running checks does not work: {why}. See setup")
        reasons, spent = [], []
        for cli in wanted:
            good, why = sandbox_check.check(cli)
            if good:
                if spent and not self.may_switch_to(cli):
                    break
                self.builder = cli
                for out in spent:
                    self.switched(out, cli)
                for reason in reasons:
                    say(f"Not using {reason}")
                return
            reasons.append(f"{cli}: {why}")
            if cross_review.out_of_usage(why):
                spent.append(cli)
        raise RemoteError("no working sandbox to build in. " + "; ".join(reasons) + ". See setup")

    def may_switch_to(self, cli):
        """Moving to another provider because of a usage limit sends it the code, so the repo has to have agreed."""
        if cross_review.agreed(git("show", f"{self.base}:docs/agents/reviewers.md", cwd=self.root, check=False)):
            return True
        say(f"Not going on with {cli}: docs/agents/reviewers.md on {self.base} does not agree to a second provider")
        return False

    def switched(self, out, to):
        self.spent.add(out)
        text = f"{out} reached its usage limit, so {to} carried on."
        say(text)
        if text not in self.state.setdefault("switched", []):
            self.state["switched"].append(text)

    def fall_back(self, reason):
        """Carry on with the other CLI if this one is out of usage. False if that is not the trouble, or it cannot be done."""
        other = "codex" if self.builder == "claude" else "claude"
        if self.args.builder or other in self.spent or not cross_review.out_of_usage(reason) or not self.may_switch_to(other):
            return False
        if not cross_review.logged_in(other):
            say(f"Not going on with {other}: it is not installed or not logged in")
            return False
        if not self.args.dangerously_skip_sandbox:
            good, why = sandbox_check.check(other)
            if not good:
                say(f"Not going on with {other}: {why}")
                return False
        self.switched(self.builder, other)
        self.builder = other
        return True

    @property
    def model(self):
        """The model asked for by name, which belongs to the CLI the run started with."""
        if self.builder == "agy":
            return containment.AGY_MODEL
        return None if self.spent else self.args.model

    # --- the worktree ---------------------------------------------------------

    def dirty(self):
        # The user's git may be set to leave out new files, which `stage` would still commit.
        return bool(git("status", "--porcelain", "--untracked-files=normal", cwd=self.work))

    def head(self):
        return containment.git_ref(self.work, "HEAD") or git("rev-parse", "HEAD", cwd=self.work)

    def done(self):
        """Tickets committed on this branch. Git is the record, so a lost state file repeats nothing."""
        head = self.head()
        base = containment.git_ref(self.work, self.base)
        if base:
            if head == base:
                return set()
            cache = getattr(self, "_done_cache", None)
            if cache is None:
                cache = self._done_cache = {}
            key = (base, head)
            if key in cache:
                return set(cache[key])
            out = git("log", "--format=%(trailers:key=Ralph-Ticket,valueonly)", f"{base}..{head}", cwd=self.work)
            found = frozenset(out.split())
            cache[key] = found
            return set(found)
        out = git("log", "--format=%(trailers:key=Ralph-Ticket,valueonly)", f"{self.base}..HEAD", cwd=self.work)
        return set(out.split())

    def commits(self):
        """This branch's commits: (made by ralph, made by someone else)."""
        out = git("log", "--format=%h %(trailers:key=Ralph-Ticket,valueonly,separator=%x2C)"
                  "%(trailers:key=Ralph-Fix,valueonly,separator=%x2C)%(trailers:key=Ralph-Merge,valueonly,separator=%x2C)", f"{self.base}..HEAD", cwd=self.work)
        rows = [line.split(" ", 1) for line in out.splitlines()]
        return [r[0] for r in rows if len(r) > 1 and r[1].strip()], [r[0] for r in rows if len(r) < 2 or not r[1].strip()]

    def guard(self):
        """A repo inside the worktree could bring its own git config, which git would then run commands from."""
        for folder, names, files in os.walk(self.work):
            if Path(folder) != self.work and ".git" in names + files and git(
                    "check-ignore", "-q", os.path.relpath(folder, self.work), cwd=self.work, check=False) is None:
                raise Stop(f"there is another git repository in {folder}; ralph does not work with those")
            names[:] = [n for n in names if n not in (".git", "node_modules", ".venv")]

    def stage(self, start):
        self.guard()
        if self.head() != start:  # only possible without a sandbox
            git("reset", "--soft", start, cwd=self.work)
        git("add", "-A", cwd=self.work)
        changed = git("diff", "--cached", "--name-only", "--no-renames", "-z", cwd=self.work).split("\0")
        if touched := [name for name in changed if PROTECTED.match(name)]:
            raise HandOver(f"The change touches {', '.join(touched)}, which only a person may change.")
        added = git("diff", "--cached", "--name-only", "--no-renames", "--diff-filter=A", "-z", cwd=self.work).split("\0")
        if secret := [name for name in added if SECRET_FILE.search(name)]:
            raise HandOver(f"The change would commit {', '.join(secret)}, which may hold credentials.")
        return any(changed)

    def changed_lines(self):
        """Lines added and removed since the last commit, without lockfiles. None if it cannot be told."""
        try:
            self.guard()
        except Stop:
            return None
        git("add", "-A", cwd=self.work)
        rows = [row.split("\t", 2) for row in git("diff", "--cached", "--numstat", "--no-renames", "-z", cwd=self.work).split("\0") if row]
        git("reset", "-q", cwd=self.work)
        return sum(int(n) for added, removed, name in rows if Path(name).name not in LOCKFILES
                   for n in (added, removed) if n.isdigit())

    def take_progress(self, current):
        """Move the builder's note out of the worktree, so that it is never checked, reviewed or committed."""
        path = self.work / PROGRESS
        if path.is_file() and not path.is_symlink():
            with open(path, errors="replace") as file:
                current["progress"] = file.read(6000).strip() or current.get("progress", "")
            self.save()  # before the file goes, or a kill in between would lose it
        if path.is_dir() and not path.is_symlink():
            shutil.rmtree(path)
        else:
            path.unlink(missing_ok=True)

    def drop_unstaged(self):
        """Remove what the checks left behind, so only what the builder made is reviewed and committed."""
        git("checkout-index", "--all", "--force", cwd=self.work)
        git("clean", "-fdq", cwd=self.work)

    def set_aside(self, name):
        """Move unfinished work to a branch of its own, and return the branch."""
        self.take_progress(self.state["current"] or {})
        self.guard()
        git("add", "-A", cwd=self.work)
        branch = None
        if git("diff", "--cached", "--quiet", cwd=self.work, check=False) is None:
            tree = git("write-tree", cwd=self.work)
            commit = git("commit-tree", tree, "-p", "HEAD", "-m", f"Unfinished: {name}", cwd=self.work)
            branch = stem = f"ralph-unfinished/{name}"
            count = 1
            while git("rev-parse", "--verify", "-q", f"refs/heads/{branch}", cwd=self.work, check=False):
                count += 1
                branch = f"{stem}-{count}"
            git("update-ref", f"refs/heads/{branch}", commit, cwd=self.work)
        git("reset", "-q", "--hard", cwd=self.work)
        git("clean", "-fdq", cwd=self.work)
        return branch

    # --- running things -------------------------------------------------------

    def left(self):
        """Seconds left in this iteration. One limit covers the builder, the checks and the reviews."""
        return max(1, min(self.deadline - time.monotonic(), self.limits["iterationMinutes"] * 60))

    def own_tmp(self):
        """A temporary folder on disk for one command or agent, or None without a scratch folder."""
        if not self.scratch:
            return contextlib.nullcontext()
        return containment.ScratchDirectory(prefix="tmp-", dir=self.scratch, ignore_cleanup_errors=True)  # the rest goes with the job

    def contained(self, command, network=False, masked=(), readable=(), env=(), limit=None):
        with self.own_tmp() as tmp:
            if self.args.dangerously_skip_sandbox:
                argv = ["bash", "-c", command]
            else:
                argv = containment.bwrap(command, self.work, [*self.readable, *readable], network, masked, tmp)
            env = {**containment.clean_env(), **({"TMPDIR": tmp} if tmp else {}), **dict(env)}
            try:
                code, out, err = watch(argv, self.work, env, limit=limit or self.limits["iterationMinutes"] * 60, hold=self.lock)
            except TimedOut as error:
                return False, str(error)
        return code == 0, tail((out + err).replace(f"{self.work}/", ""))  # it may end up on GitHub

    def run_checks(self):
        """Return what failed, or None. Each begins on the staged files, because those are what is committed."""
        staged, changed = git("write-tree", cwd=self.work), ""
        for command in self.checks:
            good, output = self.contained(command, limit=self.left())
            if not good:
                return f"`{command}` failed:\n{output}" + (f"\n\nBefore that, {changed}. They were put back." if changed else "")
            try:
                same = gates.tree_of(self.work) == staged
            except gates.Failure:  # it left something that git cannot read
                same = False
            if not same:
                self.drop_unstaged()
                changed = changed or f"the files changed while `{command}` ran"
                say(f"  The files changed while `{command}` ran, so they were put back. A check should only look, and git should ignore what it writes")
        self.changed_by_checks = changed
        return None

    def note(self, gate, result, item=None, **more):
        """Save a result with the staged files it is about, so that a later session can tell what it still covers."""
        merge = (item or {}).get("merge")  # the markers git left are in no commit that stays
        scope = {**self.scope, **(gates.scope_of(item) if item and not item.get("fix") else {})}
        self.evidence.add(gate, result, git("write-tree", cwd=self.work), start=merge["before"] if merge else self.head(), head=self.head(),
                          merging=merge and merge["base"],
                          base=git("rev-parse", f"{self.base}^{{commit}}", cwd=self.work), scope=scope, by="ralph", branch=self.branch,
                          base_ref=self.base, **more)

    def checked(self):
        """Run the checks and save what they answered. Returns what failed, or None."""
        self.changed_by_checks = ""
        failure = self.run_checks()
        changed = self.changed_by_checks  # one that repairs the files says nothing about them as they are committed
        self.note(gates.CHECKS, "failed" if failure else "unavailable" if changed else "passed", commands=self.checks, detail=plain(
            failure.splitlines()[0] if failure else changed) or ", ".join(f"`{c}`" for c in self.checks))
        return failure

    def empty_files(self):
        """The empty, read-only files in the worktree that git does not know."""
        found = []
        for options in ([], ["--ignored", "--directory"]):
            for name in git("ls-files", "-z", "--others", "--exclude-standard", *options, cwd=self.work, raw=True).split("\0"):
                try:
                    info = Path(self.work, name).lstat()
                except OSError:
                    continue
                if stat.S_ISREG(info.st_mode) and not info.st_size and not info.st_mode & 0o333:
                    found.append(name)
        return found

    def clear_placeholders(self):
        """While a command runs, Claude's sandbox has an empty, read-only file at each path it keeps the command from making,
        such as `.bashrc` and `.gitmodules`. They stay behind if it is killed then, and would pass for the builder's work."""
        before = self.state.get("empty_before")
        if before is not None:  # a Claude builder has run since it was noted
            for name in set(self.empty_files()) - set(before):
                (self.work / name).unlink()
            self.state["empty_before"] = None
            self.save()

    def model_for(self, effort):
        """Neon encodes the effort in its model ID. Other builders take a separate flag."""
        if self.builder == "agy":
            return reasoning.NEON[effort]
        return self.model or ("opus" if self.builder == "claude" else None)

    def effort(self, phase, **options):
        override = getattr(self.args, "effort", None)
        if self.builder == "agy" and getattr(self.args, "model", None):
            override = self.args.model.rsplit("-", 1)[1]
        return reasoning.effort(self.builder, phase, override, **options)

    def ask_builder(self, prompt, log, schema=OUTCOME, valid=valid, place=None, readable=(), *, item=None, attempt=1):
        """Return the outcome, or None if the CLI gave nothing usable. `place` is where it may write, if not the worktree."""
        effort = self.effort("build", item=item, attempt=attempt)
        if schema is OUTCOME:
            run = self.state["current"]["runs"][-1]
            run.update(effort=effort, model=self.model_for(effort) or self.builder, attempt=attempt)
        if not place:  # before it starts, because it may leave work behind without an answer
            self.state["builder"] = self.builder
            self.save()
        if place or self.builder != "claude":
            return self.run_builder(prompt, log, schema, valid, place or self.work, readable, effort)
        self.state["empty_before"] = self.empty_files()
        self.save()
        try:
            return self.run_builder(prompt, log, schema, valid, self.work, readable, effort)
        finally:
            self.clear_placeholders()

    def vitest_guard(self, place):
        """What loads the guard in the builder's Node processes: (files to read, environment)."""
        if not self.serial_vitest:
            return [], {}
        guard = SKILLS / "ralph/scripts/serial-vitest.cjs"
        return [str(guard)], {"NODE_OPTIONS": f'--require="{guard}"', "DEV_RALPH_WORKTREE": str(place)}

    def run_agy(self, prompt, log, schema, valid, place, readable, model):
        """Have agy propose commands, and run each in the container used for checks. See agy_builder."""
        guard, more = self.vitest_guard(place)
        readable, env = [*self.readable, *readable, *guard], {**containment.clean_env(), **more}
        silent, end = self.limits["noOutputMinutes"] * 60, time.monotonic() + self.left()

        def left():
            if (seconds := end - time.monotonic()) <= 0:
                raise TimedOut(f"it was stopped after {self.limits['iterationMinutes']:g} minutes")
            return seconds

        with self.own_tmp() as own, open(log, "wb") as output:
            def note(text):
                output.write(f"{text}\n".encode(errors="replace"))
                output.flush()

            def ask(text):
                with tempfile.TemporaryDirectory(prefix="ralph-agy-") as private:
                    workspace, settings = containment.agy_workspace(private)
                    return containment.agy_answer(*watch(
                        containment.agy_run("dev-build", settings, model, containment.AGY_STEP), workspace,
                        containment.clean_env("agy"), containment.agy_message(text), output, silent, left(), self.lock))

            def run(command):
                note(f"$ {command}")
                try:
                    argv = containment.bwrap(command, place, readable, tmp=own, include_git=place == self.work)
                    code, out, err = watch(argv, place, env, silent=silent, limit=left(), hold=self.lock, keep=2 * agy_builder.OUTPUT)
                    result = f"Exit code {code}\n{out}{err}"
                except TimedOut as error:
                    left()  # that was the whole attempt's time, not just this command's
                    result = f"The command did not finish: {error}"
                note(agy_builder.clip(result))
                return result

            try:
                outcome = agy_builder.drive(prompt, schema, valid, place, ask, run, acceptance=place != self.work)
            except containment.NoAnswer as error:
                self.problem = f"agy failed: {error}"
                return None
            except agy_builder.OutOfSteps as error:
                raise TimedOut(str(error))
        if place == self.work:  # an acceptance trial did not author the branch
            self.state["model"], self.state["author"] = model, self.builder
        return outcome

    def run_builder(self, prompt, log, schema, valid, place, readable, effort):
        if self.builder == "agy":
            return self.run_agy(prompt, log, schema, valid, place, readable, self.model_for(effort))
        readable = [*self.readable, *readable]
        model = self.model_for(effort)
        limits = {"silent": self.limits["noOutputMinutes"] * 60, "limit": self.left(), "hold": self.lock}
        choice = ["--model", model] if model else []
        if effort:
            choice += ["--effort", effort]
        guard, more = self.vitest_guard(place)
        readable, env = [*readable, *guard], {**containment.clean_env(self.builder), **more}
        with tempfile.TemporaryDirectory(prefix="ralph-") as tmp, self.own_tmp() as own, open(log, "wb") as output:
            if own:  # Claude gives its sandboxed commands a TMPDIR inside the second one
                env.update(TMPDIR=own, CLAUDE_CODE_TMPDIR=own)
            if self.builder == "claude":
                command = (["claude", "-p", "--safe-mode", "--strict-mcp-config", "--no-session-persistence",
                            "--dangerously-skip-permissions"] if self.args.dangerously_skip_sandbox
                           else containment.claude_run(place, readable, own))
                command += ["--tools", "Bash,Read,Edit,Write,Grep,Glob", "--output-format", "stream-json", "--verbose",
                            "--json-schema", json.dumps(schema), *choice]
                code, out, err = watch(command, place, env, prompt, output, **limits)
                outcome = used = None
                for line in out.splitlines():
                    try:
                        event = json.loads(line)
                        if event.get("type") == "result" and not event["is_error"]:
                            outcome, usage = event.get("structured_output"), event["modelUsage"]
                            used = max(usage, key=lambda m: usage[m].get("outputTokens", 0))
                    except (ValueError, KeyError, TypeError, AttributeError):
                        continue
            else:
                form, answer = Path(tmp, "schema.json"), Path(tmp, "answer.json")
                form.write_text(json.dumps(schema))
                command = containment.codex_exec(place, True, readable, own)
                if self.args.dangerously_skip_sandbox:
                    command = ["codex", "exec", "--dangerously-bypass-approvals-and-sandbox", "--ignore-user-config",
                               "--ephemeral", "--skip-git-repo-check", "--color", "never"]
                command += ["--output-schema", str(form), "-o", str(answer), *choice, "-"]
                code, out, err = watch(command, place, env, prompt, output, **limits)
                used, level = cross_review.codex_settings(err)
                if not code and level != effort:
                    self.reported_model = used
                    self.problem = f"codex did not confirm {effort} reasoning effort"
                    return None
                try:
                    outcome = json.loads(answer.read_text())
                except (OSError, ValueError):
                    outcome = None
        self.reported_model = used
        if code or not used or not valid(outcome):
            self.problem = cross_review.last_line(out if code == 0 or not err.strip() else err)
            return None
        if place == self.work:
            self.state["model"], self.state["author"] = used, self.builder
        return outcome

    def code_review(self, item, ledger):
        """Two fresh, read-only reviewers. Returns their results, or stops the run if either gave nothing."""
        diff = git("diff", "--cached", "--no-ext-diff", "--no-textconv", "--no-color", cwd=self.work, raw=True)
        if not diff and (merge := item.get("merge")):
            diff = "The builder kept everything as git merged it. Judge whether that is right."
            if merge["conflicts"]:
                diff += " What it means for the files with conflicts, compared to this branch before the merge:\n\n" + git(
                    "diff", "--cached", "--no-ext-diff", "--no-textconv", "--no-color", merge["before"], "--", *merge["conflicts"], cwd=self.work, raw=True)
        if len(diff) > cross_review.MAX_DIFF:
            raise HandOver(f"The change is {len(diff):,} characters long, which is too big to review. Split the ticket.")
        intro, standards, spec = review_prompts()
        common = (cross_review.PROMPTS / "common.md").read_text()
        with tempfile.TemporaryDirectory(prefix="ralph-review-") as tmp:
            copy = cross_review.copy_tracked(self.work, tmp)
            place = copy / ".ralph-change.diff"
            if place.is_symlink() or place.exists():  # the copy holds what an agent wrote, links included
                raise HandOver(f"The change adds {place.name}, a name ralph uses itself.")
            place.write_text(diff)
            rules = [n for n in ("AGENTS.md", "CLAUDE.md", "CONTRIBUTING.md", "docs/adr/") if (copy / n).exists()]
            copy, repo = cross_review.reviewer_workspace(self.builder, copy)
            change = repo / place.name if repo else place.name
            intro = intro.replace("with `<diff command>`", f"in `{change}`").replace("`<list>`", "none")
            prompts = {
                "standards": standards.replace("`<paths>`", ", ".join(rules) or "no file; use only the list below"),
                "spec": spec.replace("`<full text of the ticket and spec>`",
                                     cross_review.fenced("The ticket and spec", self.material(item)).strip())}
            # Every finding above minor costs an attempt, so it has to be worth one.
            worth = ("Nobody is watching this loop, and each `blocker` or `should-fix` sends the work back. Use them for "
                     "broken rules, missed requirements, and failures that a realistic caller or input would meet. Rate "
                     "anything that takes contrived input `minor`.")
            later = self.later(item)
            full = {n: "\n\n".join([common, intro, p, worth, *([later] if later else [])]) + cross_review.access(True, repo) + cross_review.settled_text(ledger)
                    for n, p in prompts.items()}
            reviewer = (self.builder, self.model_for("high"), "code-review", "")
            cross_review.TIMEOUT = min(REVIEW_SECONDS, max(1, self.left() / 2))  # each may be tried twice
            with cross_review.ThreadPoolExecutor() as pool:
                try:
                    results = list(pool.map(lambda n: cross_review.review(n, full[n], reviewer, "", copy), full))
                except KeyboardInterrupt:  # or leaving the pool would wait for them
                    cross_review.stop_all()
                    raise
        for result in results:
            if result["status"] != "reviewed":
                if self.fall_back(result["reason"]):
                    return self.code_review(item, ledger)
                self.note(gates.CODE, "unavailable", item, detail=result["reason"])
                raise RemoteError(f"the {result['review']} review was not run: {result['reason']}. The work is kept")
        return results

    # --- one piece of work ----------------------------------------------------

    def material(self, item):
        parts = [f"Ticket {item['id']}: {item['title']}\n\n{item['body']}"]
        parts += [f"Comment:\n{comment}" for comment in item.get("comments", [])]
        return "\n\n---\n\n".join(parts + ([f"The spec it belongs to:\n\n{self.spec}"] if self.spec else []))

    def later(self, item):
        """What the builder and its reviewers should know about the tickets that come after this one."""
        titles = [] if item.get("fix") else [t for i, t in self.coming if i != item["id"]]
        if not titles:
            return ""
        return ("These tickets of the same spec are built next, on this branch, before anyone merges it. What they add is not missing "
                "from this ticket. It is no problem if code or text that this ticket asks for only comes into use with them, and it "
                "needs no remark in the code, the documentation or the app that they are still to come." + cross_review.fenced(
                    "Titles of the tickets that come next", "\n".join(f"- {title}" for title in titles)))

    def prompt(self, item, current):
        text = (PROMPTS / "build.md").read_text()
        if self.serial_vitest:
            text += "\nFor Vitest, name the test file and use `vitest run path/to/file.test.ts --maxWorkers=1`."
        text += "\n\n## Test-driven development\n\n" + (SKILLS / "tdd/SKILL.md").read_text().split("---", 2)[2]
        text += cross_review.fenced("The ticket and its spec", self.material(item))
        text += f"\n\n{later}" if (later := self.later(item)) else ""
        if self.dirty():
            text += ("\n\nAn earlier agent worked on this, and its uncommitted changes are in the worktree. "
                     "Read them first, then keep, change or remove them as needed.")
        if current.get("progress"):
            text += cross_review.fenced("The progress note an earlier agent left. Check it against the files", current["progress"])
        if current["feedback"]:
            text += cross_review.fenced("What happened last time", current["feedback"])
        if findings := [f for f in current["ledger"]["findings"] if f["state"] == "open"]:
            text += "\n\n" + (PROMPTS / "findings.md").read_text() + cross_review.fenced("The findings", describe(findings))
        return text

    def add_packages(self, wanted, current):
        if not wanted:
            raise HandOver("The agent asked for a dependency but did not name one.")
        listed = ", ".join(f"`{name}`" for name in wanted)
        if bad := [name for name in wanted if not PACKAGE.fullmatch(name)]:
            raise HandOver(f"It needs {listed}. {', '.join(bad)} is not a plain package name, so it was not installed.")
        if not self.install or "{packages}" not in self.install:
            raise HandOver(f"It needs {listed}, and `dependencies.install` in {CONFIG} does not say how to add packages.")
        current["installs"] += 1
        if current["installs"] > MAX_INSTALLS:
            raise HandOver(f"It kept asking for packages, most recently {listed}.")
        say(f"  Installing {', '.join(wanted)}")
        # The package's code runs with network access, so it must find no credentials, ignored by git or not.
        # Where a link leads is hidden, since a link itself cannot be covered.
        files = [path for folder, _, names in os.walk(self.work) for name in names if (path := Path(folder, name)).exists()]
        masked = {path.resolve() for path in files if SECRET_FILE.search(path.name)}
        same = {(path.stat().st_dev, path.stat().st_ino) for path in masked}  # hard links to them, under any name
        masked |= {path.resolve() for path in files if (path.stat().st_dev, path.stat().st_ino) in same}
        good, output = self.contained(self.install.replace("{packages}", containment.quoted(wanted)), True, sorted(masked),
                                      limit=self.left())
        self.guard()
        if not good:
            raise HandOver(f"It needs {listed}, and installing failed:\n\n```\n{tail(output, 1500)}\n```")
        current["packages"] += wanted
        current["feedback"] = f"These packages are now installed: {', '.join(wanted)}. Continue the ticket."

    def settle(self, outcome, current, item):
        """Record what the builder did about each open finding."""
        fixed = []
        disputes = {d["id"].strip(): d["evidence"] for d in outcome["disputes"] if d["evidence"].strip()}
        for finding in current["ledger"]["findings"]:
            if finding["state"] != "open":
                continue
            if finding["id"] not in disputes:
                finding.update(state="fixed", note="changed by the builder")
                fixed.append(finding)
            elif finding["severity"] != "blocker":
                finding.update(state="rejected", note=disputes[finding["id"]])
            else:
                finding.update(state="escalated", note=disputes[finding["id"]])
                if not item.get("fix"):
                    raise HandOver(f"A reviewer and the builder disagree on a blocker.\n\n{describe([finding])}\n\n"
                                   f"The builder's answer: {finding['note']}")
        return fixed

    def begin(self, item):
        """The record of this piece of work: a new one, or the one an interrupted run left."""
        current = self.state["current"]
        if not current or current["id"] != item["id"]:
            current = self.state["current"] = {
                "id": item["id"], "attempts": 0, "installs": 0, "packages": [], "history": [], "notes": [], "summary": "",
                "item": item if item.get("fix") else None, "feedback": "", "ledger": {"rounds": 0, "findings": [dict(f) for f in item.get("findings", [])]}}
        return current

    def build(self, item, limit=None):
        """Build, check and review until it is good, and leave the result staged. False means nothing changed."""
        current = self.begin(item)
        ledger, allowed, broken = current["ledger"], self.limits["attemptsPerTicket"], 0

        def failed(why, detail=""):
            current["history"].append(why)
            current["feedback"] = f"{why}\n{detail}".strip()
            say(f"  {why.splitlines()[0]}")

        while True:
            self.take_progress(current)  # left behind if this script was killed
            if current["attempts"] >= allowed:
                raise HandOver(f"It did not succeed in {allowed} attempts. The last problem:\n\n{tail(current['feedback'], 1500)}")
            if limit and self.iterations >= limit:
                raise Stop(f"the limit of {limit} iterations is reached. Run it again to continue")
            self.iterations += 1
            self.deadline = time.monotonic() + self.limits["iterationMinutes"] * 60
            current["attempts"] += 1
            current.setdefault("runs", []).append(dict.fromkeys(("minutes", "context", "window", "lines")))  # until it ends
            self.save()
            say(f"  Attempt {current['attempts']} with {self.builder}")
            start = self.head()
            log = self.folder / f"{time.strftime('%Y%m%d-%H%M%S')}-{item['id']}-{self.iterations}.log"
            began = time.monotonic()
            try:
                outcome = self.ask_builder(self.prompt(item, current), log, item=item, attempt=current["attempts"])
                if outcome is not None:
                    current["runs"][-1].update(model=self.state["model"], completed=True)
                self.take_progress(current)
                self.record_run(current, log, began)
            except TimedOut as error:
                self.take_progress(current)
                self.record_run(current, log, began)
                failed(f"The agent did not finish: {error}.")
                continue
            except KeyboardInterrupt:
                self.take_progress(current)
                current["attempts"] -= 1
                current["runs"].pop()
                raise
            if outcome is None:  # the CLI's fault, not the ticket's
                current["attempts"] -= 1
                if self.fall_back(self.problem):
                    self.iterations -= 1
                    broken = 0
                    continue
                broken += 1
                if broken == 2:
                    raise RemoteError(f"{self.builder} failed twice: {self.problem}. Its output is in {log}")
                say(f"  {self.builder} gave no usable answer; trying once more")
                continue
            broken = 0
            changed = self.stage(start)
            if outcome["status"] == "needs_human":
                raise HandOver(outcome["question"].strip() or outcome["summary"])
            if outcome["status"] == "needs_dependency":
                current["attempts"] -= 1
                self.add_packages(outcome["dependencies"], current)
                current["feedback"] += f"\nThe last agent's notes: {outcome['notes']}"
                continue
            current["summary"] = outcome["summary"]
            current["notes"] += [outcome["notes"]] if outcome["notes"].strip() else []
            fixed = self.settle(outcome, current, item)
            if not changed and (fixed or not item.get("merge")):  # a merge may be right as git made it
                if item.get("findings") and not fixed:  # it disputed all of them
                    return False
                for finding in fixed:
                    finding.update(state="open", note="")
                failed("The agent said it was done, but changed nothing.")
                continue
            failure = self.left_markers(item)
            # Installing has the network and can read the main checkout, so what a builder wrote is reviewed before that.
            install_first = not failure and self.to_install(item) is not None
            if not install_first:
                say("  Running the checks")
                with self.refunded(current):
                    failure = failure or self.checked()
            self.drop_unstaged()
            if failure:
                failed("The checks failed.", failure)
                continue
            say("  Reviewing")
            try:
                results = self.code_review(item, ledger)
            except KeyboardInterrupt:
                current["attempts"] -= 1
                raise
            except (Stop, cross_review.Failure, OSError):
                if self.left() <= 1:
                    failed("The attempt ran out of time during review.")
                    continue
                current["attempts"] -= 1  # not the ticket's fault
                raise
            cross_review.record(ledger, results)
            for finding in ledger["findings"]:
                if finding["state"] == "open" and finding["severity"] == "minor":
                    finding.update(state="noted", note="minor; left for the user")
            left = [f for f in ledger["findings"] if f["state"] == "open"]
            given = {f["id"] for f in item.get("findings", [])}  # where they came from keeps track of those that wait for the user
            unsettled = [f for f in ledger["findings"] if f["state"] == "open" or f["state"] == "escalated" and f["id"] not in given]
            self.note(gates.CODE, "failed" if unsettled else "passed", item, findings=[
                {**{k: f[k] for k in ("severity", "location", "problem", "note")}, "state": "open"} for f in unsettled])
            if left:
                failed(f"Review found {len(left)} problem{'s' * (len(left) > 1)}.")
                if current["attempts"] < allowed or any(f["severity"] == "blocker" for f in left):
                    current["feedback"] = "Review found problems." if current["attempts"] < allowed else describe(left)
                    continue
                for finding in left:
                    finding.update(state="unresolved", note=f"still open after {allowed} attempts")
            if install_first:
                say("  Installing, and running the checks")
                with self.refunded(current):
                    failure = self.install_for(item) or self.checked()
                self.drop_unstaged()
                if failure:
                    failed("The checks failed.", failure)
                    continue
            return True

    @staticmethod
    @contextlib.contextmanager
    def refunded(current):
        """An attempt that is interrupted here is not used up, since nothing was learned about it."""
        try:
            yield
        except KeyboardInterrupt:
            current["attempts"] -= 1
            raise

    def record_run(self, current, log, began):
        """How much the ticket asked of the agent, to tell whether tickets are cut to the right size."""
        context, window = context_use(log) if self.builder == "claude" else (None, None)
        run = {"minutes": round((time.monotonic() - began) / 60), "context": context, "window": window, "lines": self.changed_lines()}
        current["runs"][-1].update(run)
        self.save()
        say(f"  {size_of(run)}")

    def commit(self, subject, current, trailers=(), amend=False):
        body = plain(current["summary"])
        footer = "\n".join([*trailers, *([f"Dependencies: {', '.join(current['packages'])}"] if current["packages"] else [])])
        git("commit", "-q", *(["--amend"] if amend else []), "-m", "\n\n".join(p for p in (subject, body, footer) if p), cwd=self.work)

    def keep(self, current, **extra):
        """What the pull request needs to know once the work is no longer current."""
        return {"summary": current["summary"], "notes": current["notes"], "packages": current["packages"],
                "attempts": current["attempts"], "findings": current["ledger"]["findings"],
                "runs": current.get("runs", []), **extra}

    def close_current(self):
        self.state["current"] = None
        self.save()
        (self.folder / "building").unlink(missing_ok=True)

    def deliver(self):
        """Tell the tracker about a handover. Kept until that works, so a failure is repeated on the next run."""
        if waiting := self.state.get("handover"):
            if self.tracker.kind == "github" and waiting["ticket"] not in self.claims.handles:
                if any(t["id"] == waiting["ticket"] and not t["closed"] for t in self.tracker.tickets()):
                    raise Busy(f"Retry the pending handover for #{waiting['ticket']} before changing tickets")
                say(f"Skipping obsolete handover for #{waiting['ticket']}")
                self.state["handover"] = None
                self.save()
                return
            again, waiting["tried"] = waiting.get("tried", False), True
            self.save()  # before the comment, because its answer may be lost
            self.tracker.hand_over(waiting["ticket"], waiting["text"], again)
            self.state["handover"] = None
            self.save()

    def do_ticket(self, ticket, limit):
        if self.tracker.kind == "github":
            self.claims.check_worktrees(self.id)
            check_prs(open_issue(self.tracker, ticket["id"]), own_pr(self.state), self.base, self.branch)
            (self.folder / "building").write_text(ticket["id"])
        say(f"{self.tracker.ref(ticket['id'])} {ticket['title']}")
        try:
            self.build(ticket, limit)
        except HandOver as reason:
            current = self.state["current"]
            branch = self.set_aside(ticket["id"])
            text = f"Ralph stopped on this ticket.\n\n{plain(str(reason))}"
            if current["history"]:
                text += "\n\nWhat was tried:\n" + "\n".join(f"{n}. {plain(h)}" for n, h in enumerate(current["history"], 1))
            text += f"\n\nThe unfinished work is on the local branch `{branch}`." if branch else ""
            text += f"\n\nTo have it tried again, answer here and remove the `{HUMAN}` label."
            text += f"\n\n<!-- ralph:handover:{secrets.token_hex(8)} -->"  # tells it from an earlier one on the same ticket
            self.handed.add(ticket["id"])
            self.state["tickets"][ticket["id"]] = self.keep(current, title=ticket["title"], outcome="human", reason=str(reason),
                                                              progress=current.get("progress", ""))
            self.state["handover"] = {"ticket": ticket["id"], "text": text}
            self.close_current()
            self.deliver()
            say(f"  Handed over: {str(reason).splitlines()[0]}")
            return
        current = self.state["current"]
        self.commit(f"{plain(ticket['title'])} ({self.tracker.ref(ticket['id'])})", current, [f"Ralph-Ticket: {ticket['id']}"])
        self.state["tickets"][ticket["id"]] = self.keep(current, title=ticket["title"], outcome="done")
        self.close_current()
        say("  Committed")

    def fix(self, title, feedback="", findings=()):
        """Build a follow-up fix. Returns the findings as settled, and why it was handed over, if it was."""
        number = self.state["fixes"] = self.state.get("fixes", 0) + 1
        # In the body, so that reviewers and every later attempt know what the change is for.
        reason = "\n\n".join(part for part in (feedback.strip(), describe(findings)) if part)
        return self.do_fix({
            "id": f"fix-{number}", "title": title, "fix": True, "findings": [dict(f) for f in findings],
            "body": f"The tickets of this spec are built. Fix what is described here, and nothing else:\n\n{reason}"})

    def do_fix(self, item):
        if item.get("merge"):
            return self.do_merge(item)
        title, given = item["title"], {f["id"] for f in item["findings"]}
        say(title)
        reason, committed = None, False
        try:
            if self.build(item):
                self.commit(title, self.state["current"], [f"Ralph-Fix: {item['id']}"])
                committed = True
                if self.state["finish"].get("head"):  # a CI fix, so the cross-review is not started over
                    self.state["finish"]["head"] = self.head()
                    self.state["finish"].get("review", {})["until"] = self.head()
        except HandOver as error:
            reason = str(error)
            branch = self.set_aside(item["id"])
            reason += f"\nThe unfinished fix is on the local branch `{branch}`." if branch else ""
        current = self.state["current"]
        kept = self.keep(current, title=title, reason=reason, committed=committed)
        kept["findings"] = [f for f in kept["findings"] if f["id"] not in given]  # those are reported by the cross-review
        self.state["finish"].setdefault("fixes", []).append(kept)
        self.close_current()
        return {f["id"]: f for f in current["ledger"]["findings"]}, reason

    # --- keeping up with the base branch ----------------------------------------

    def unfinished_merges(self):
        """Commits of merges that are still being worked on, newest first. They may hold conflict markers, so they are never pushed."""
        out = git("log", "--format=%H %(trailers:key=Ralph-Unfinished,valueonly,separator=%x2C)", f"{self.base}..HEAD", cwd=self.work)
        return [line.split()[0] for line in out.splitlines() if len(line.split()) > 1]

    def left_markers(self, item):
        """Conflict markers of this merge that are still in the files, or None."""
        if not (merge := item.get("merge")):
            return None

        def markers(at, name):
            text = git("cat-file", "blob", f"{at}:{name}", cwd=self.work, check=False) or ""
            return Counter(line.rstrip() for line in text.splitlines() if re.match(r"(<{7,}|\|{7,}|>{7,})( |$)|={7,}\s*$", line))
        # The outer ones name the merge's commits, so nothing else looks like them, wherever they are.
        found = set((git("grep", "--cached", "-l", "-E", f"^(<+ {merge['before']}|>+ {merge['base']})", cwd=self.work, check=False) or "").splitlines())
        # The others can be ordinary text, such as a line under a heading. So many can there be: what both sides started from, and what each added.
        start = git("merge-base", merge["before"], merge["base"], cwd=self.work)
        for name in merge["conflicts"]:
            old, ours, theirs = (markers(at, name) for at in (start, merge["before"], merge["base"]))
            if markers("", name) - (old + (ours - old) + (theirs - old)):
                found.add(name)
        return "There are still conflict markers in:\n" + "\n".join(sorted(found)) if found else None

    def update(self):
        """Merge the base branch in if it has moved. Returns "merged", "current" (nothing to merge), or "stuck" (the reason is kept)."""
        target, finish = self.base.removeprefix("origin/"), self.state["finish"]
        if self.base != target and not self.fetch(target, check=self.args.command in UNATTENDED):
            finish["stuck"] = {"conflict": False, "why": f"`{target}` could not be fetched, so it is unknown whether this still fits it."}
            say(f"  Could not fetch {target}")
            return "stuck"
        base = git("rev-parse", f"{self.base}^{{commit}}", cwd=self.work)
        self.confirm_consent(base)
        if git("merge-base", "--is-ancestor", base, "HEAD", cwd=self.work, check=False) is not None:
            finish.pop("stuck", None)
            return "current"
        if base in self.tried:  # and it did not work
            return "stuck"
        self.read_config()  # the merged code is held to the checks that come with it
        number = self.state["mergeCount"] = self.state.get("mergeCount", 0) + 1
        _, reason = self.do_fix({"id": f"merge-{number}", "title": f"Merge {target} into this branch", "fix": True, "findings": [], "body": "",
                                 "merge": {"before": self.head(), "base": base, "target": target, "conflicts": None}})
        return "stuck" if reason else "merged"

    def put_merge(self, item):
        """Commit the merge as git makes it, conflict markers included. What a builder changes after that is what gets reviewed."""
        merge = item["merge"]
        made = subprocess.run(["git", "-c", "merge.conflictStyle=diff3", "merge-tree", "--write-tree", "--name-only", "-z", merge["before"],
                               merge["base"]], cwd=self.work, capture_output=True, text=True, errors="replace")
        if made.returncode not in (0, 1) or not made.stdout:
            raise HandOver(f"git could not merge it: {cross_review.last_line(made.stderr)}")
        names, _, rest = made.stdout.partition("\0\0")
        tree, *conflicts = names.rstrip("\0").split("\0")
        merge["conflicts"] = conflicts if made.returncode else []
        if git("ls-tree", "--name-only", tree, "--", PROGRESS, cwd=self.work):
            raise HandOver(f"`{merge['target']}` now has a {PROGRESS}. Ralph uses that name for its builders' notes, so rename it there.")
        # After the names: groups of <number of paths>, <paths>, <kind>, <message>.
        messages = [line for part in rest.split("\0") for line in part.splitlines() if line.startswith("CONFLICT")]
        item["body"] = self.merge_text(merge, messages)
        self.save()
        if touched := [name for name in merge["conflicts"] if PROTECTED.match(name)]:
            raise HandOver(f"There are conflicts in {', '.join(touched)}, which only a person may change.")
        # Files that git ignores are the user's, and nothing could bring them back.
        added = git("diff", "--name-only", "--no-renames", "--diff-filter=A", "-z", merge["before"], tree, cwd=self.work).split("\0")
        if taken := [name for name in added if name and self.in_the_way(name)]:
            raise HandOver(f"`{merge['target']}` now has {', '.join(taken[:8])}, and the worktree has files of its own there, which git ignores. "
                           "Move them away.")
        commit = git("commit-tree", tree, "-p", merge["before"], "-p", merge["base"], "-m",
                     f"Unfinished: {item['title']}\n\nRalph-Merge: {merge['base']}\nRalph-Unfinished: yes", cwd=self.work)
        git("reset", "-q", "--hard", commit, cwd=self.work)

    def check_ignored(self, merge):
        """Before anything is committed or cleaned up: the worktree was clean, so what shows up now is what git no longer ignores."""
        if self.dirty():
            names = git("ls-files", "--others", "--exclude-standard", "--directory", cwd=self.work).splitlines()
            git("reset", "-q", "--hard", merge["before"], cwd=self.work)
            raise HandOver(f"With the changes in `{merge['target']}`, git no longer ignores {', '.join(names[:8])}, which the worktree has. "
                           "Move them away, or have them ignored again.")

    def in_the_way(self, name):
        """Whether something that is not in git is at this path, or is a file where the path needs a folder."""
        path = self.work / name
        if os.path.lexists(path):
            return True
        return any(os.path.lexists(p) and (p.is_symlink() or not p.is_dir()) and git(
            "ls-files", "--error-unmatch", "--", str(p.relative_to(self.work)), cwd=self.work, check=False) is None
            for p in path.parents if p != self.work and p.is_relative_to(self.work))

    def merge_text(self, merge, messages):
        """What the builder and the reviewers are told about it."""
        target, before, base = merge["target"], merge["before"], merge["base"]
        text = (f"The tickets of this spec are built. Meanwhile `{target}` got other changes, and they have just been merged into this branch. "
                "Make the two fit together, and change nothing else. Keep what the tickets asked for, and keep what the other changes do.")
        if merge["conflicts"]:
            text += (f"\n\nThere are conflicts. In the files, this branch's side is between `<<<<<<< {before}` and `|||||||`, what both sides "
                     f"started from follows until `=======`, and the side of `{target}` ends at `>>>>>>> {base}`. Leave no markers behind. A file "
                     "that one side deleted, moved or cannot be shown with markers is there as git left it: decide what is right, and say what "
                     "you decided in `notes`. If both sides cannot be kept, because they want different things, that needs a person.\n\n"
                     "Git's list:\n\n" + "\n".join(f"- {m}" for m in messages or merge["conflicts"]))
        if any(Path(name).name in MANIFESTS for name in merge["conflicts"]):
            text += ("\n\nThere are conflicts in what gets installed. Resolve those files too, lockfiles included: this is the exception to leaving "
                     "them alone. Packages that only the other side had are not installed yet. That happens after your change is reviewed, and then the "
                     "checks are run. So do not ask for packages that either side already lists, and answer `done` even if checks fail for the lack of them.")
        subjects = git("log", "-30", "--no-merges", "--format=- %s", f"{before}..{base}", "--", *merge["conflicts"], cwd=self.work)
        text += f"\n\nThe commits of `{target}`" + (" that touched those files" if merge["conflicts"] else "") + f", newest first:\n\n{subjects}"
        return text + "\n\nIn review, the change is shown from the files as git merged them, so removed conflict markers are part of it."

    def do_merge(self, item):
        """Merge, check, and have a builder resolve what does not fit. Without success the branch is as before.
        Returns the same as `fix`."""
        merge, finish, reason = item["merge"], self.state["finish"], None
        say(item["title"])
        self.tried.add(merge["base"])
        current = self.begin(item)
        self.save()
        self.deadline = time.monotonic() + self.limits["iterationMinutes"] * 60
        half = bool(self.unfinished_merges())
        # It may have been stopped just after finishing it.
        finished = not half and git("merge-base", "--is-ancestor", merge["base"], "HEAD", cwd=self.work, check=False) is not None
        try:
            if not finished:
                if not half:
                    merge["before"] = self.head()
                    self.put_merge(item)
                if not merge.get("placed"):  # also if it was stopped just before this
                    self.check_ignored(merge)
                    merge["placed"] = True
                    self.save()
                say(f"  Conflicts in {', '.join(merge['conflicts'])}" if merge["conflicts"] else "  No conflicts")
                if not merge.get("ready"):
                    # With conflicts in what is to be installed, that has to wait for the builder. See `build`.
                    failure = None if any(Path(n).name in MANIFESTS for n in merge["conflicts"]) else self.install_for(item)
                    if not merge["conflicts"] and not failure:
                        say("  Running the checks")
                        failure = self.checked()
                        self.drop_unstaged()
                    merge["failure"] = bool(failure)
                    if failure:
                        say("  It does not work as merged")
                        item["body"] += f"\n\nThis fails with the merge:\n\n{failure}"
                    merge["ready"] = True
                    self.save()
                if merge["conflicts"] or merge["failure"]:
                    self.build(item)
                self.commit(item["title"], current, [f"Ralph-Merge: {merge['base']}"], amend=True)
        except HandOver as error:
            reason = str(error)
            branch = self.set_aside(item["id"]) if self.unfinished_merges() else None
            reason += f"\nThe unfinished merge is on the local branch `{branch}`." if branch else ""
            git("reset", "-q", "--hard", merge["before"], cwd=self.work)
            if merge.get("installed"):
                git("clean", "-fdq", cwd=self.work)  # what the setup made, and only the merged code ignores
                try:
                    self.read_config(git("merge-base", merge["before"], merge["base"], cwd=self.work))  # what this code was built with
                    self.set_up(again=True)
                    self.drop_unstaged()
                except Stop as error:
                    reason += f"\nSetting up the worktree again for the code from before the merge failed too: {error}"
        if reason:
            say(f"  Not merged: {reason.splitlines()[0]}")
            finish["stuck"] = {"conflict": bool(merge["conflicts"]), "why": (
                f"This branch conflicts with `{merge['target']}` in {', '.join(merge['conflicts'])}. " if merge["conflicts"] else
                f"`{merge['target']}` has changed, and the changes could not be merged in. ") + reason}
        else:
            say("  Merged")
            finish.pop("stuck", None)
            self.state.setdefault("merges", []).append({**merge, "built": bool(current["attempts"])})
            if finish.get("head"):  # as for a CI fix, the cross-review is not started over
                finish["head"] = self.head()
                finish.get("review", {})["until"] = self.head()
        if current["attempts"]:
            dropped = {"notes": [], "findings": [], "packages": []} if reason else {}  # they are about code that is not on the branch
            finish.setdefault("fixes", []).append({**self.keep(current, title=item["title"], reason=reason), **dropped})
        self.close_current()
        return {}, reason

    def to_install(self, item):
        """The packages a merge ends up with, as git's record of their files, if the worktree was not yet set up for them. Otherwise None."""
        if not (merge := item.get("merge")) or not self.setup:
            return None
        names = git("diff", "--cached", "--name-only", "--no-renames", "-z", merge["before"], cwd=self.work).split("\0")
        wanted = [name for name in names if Path(name).name in MANIFESTS]
        state = "\n".join([*wanted, git("ls-files", "-s", "--", *wanted, cwd=self.work)]) if wanted else ""  # a removed file is only in the first
        return None if merge.get("installed", "") == state else state

    def install_for(self, item):
        """Set the worktree up again if needed. Returns what failed, or None."""
        if (state := self.to_install(item)) is None:
            return None
        merge = item["merge"]
        merge["installed"] = "unfinished"
        self.save()
        try:
            self.set_up(again=True)
        except Stop as error:
            return str(error)
        finally:
            self.drop_unstaged()
        merge["installed"] = state
        self.save()

    # --- the loop -------------------------------------------------------------

    def sort_out(self, tickets):
        """Return (tickets that can be built now, tickets that cannot, with the reason)."""
        self.reserve_tickets(tickets)
        done, ready, waiting = self.done(), [], []
        for ticket in tickets:
            if ticket["closed"] or ticket["id"] in done:
                continue
            blockers = [b["id"] for b in ticket["blockers"] if not b["closed"] and b["id"] not in done]
            if HUMAN in ticket["labels"] or ticket["id"] in self.handed:
                waiting.append((ticket, "needs a person"))
            elif blockers:
                waiting.append((ticket, "waits for " + ", ".join(self.tracker.ref(b) for b in blockers)))
            else:
                ready.append(ticket)
        current = self.state["current"]
        ready.sort(key=lambda t: not (current and t["id"] == current["id"]))  # finish what was started
        # A ticket that waits for a person, directly or not, may never be built.
        stuck = {t["id"] for t, why in waiting if why == "needs a person"}
        coming, open_ids = [t["id"] for t in ready], {t["id"] for t in tickets} - stuck
        for _ in waiting:
            coming += [t["id"] for t, _why in waiting if t["id"] not in coming and t["id"] in open_ids and all(
                b["closed"] or b["id"] in done or b["id"] in coming for b in t["blockers"])]
        self.coming = [(t["id"], t["title"]) for t in tickets if t["id"] in coming]
        return ready, waiting

    def resumed(self):
        """Say what earlier sessions left open, from their saved results. The run itself asks GitHub about the rest."""
        try:
            saved = gates.Resume(self.root, self.id, self.base)
            found = saved.local(saved.scope())
        except (gates.Failure, worktree.Failure, cross_review.Failure) as error:  # the run decides for itself what to repeat
            say(f"The saved results could not be compared with the worktree: {error}")
            return
        for gate in found:
            if not gate.fine and not saved.empty:
                say(f"Saved {gate.name}: {gate.result}. {gate.text}")
                for finding in gate.findings:
                    say(f"  {finding['id']} ({finding['severity']}) {finding['location']}: {finding['problem']}")

    def held_open(self):
        """What the saved results still have against the finished branch, apart from what this run reports of its own work. Sessions
        save theirs in the same place, and a review says nothing about an issue that was reworded after it."""
        try:
            saved = gates.Resume(self.root, self.id, self.base)
            found = saved.local(saved.scope())
        except (gates.Failure, worktree.Failure, cross_review.Failure) as error:
            return [f"The saved results could not be compared with the finished branch: {plain(str(error))}"]
        own = [f for work in self.works() for f in work["findings"]] + self.state["finish"].get("review", {}).get("findings", [])
        named = {(f["location"], f["problem"]) for f in own if f["state"] in ("unresolved", "escalated", "open")}
        left = []
        # A cross-review is not repeated for what came after it, such as a CI fix, and the description says so. One without a result is missing.
        later = self.state["finish"].get("reviewed") != self.head() and any(e["result"] in gates.RAN for e in saved.entries(gates.CROSS))
        for gate in found:
            left += [f"{gate.name} {f['id']} ({f['severity']}, {f['state']}) at {plain(f['location'])}: {plain(f['problem'])}"
                     for f in gate.findings if (f["location"], f["problem"]) not in named]
            missing = gate.result == "unavailable" or gate.result == "pending" and not (gate.name == gates.CROSS and later)
            if gate.name == gates.CROSS and self.state["finish"].get("review", {}).get("reason"):
                missing = False  # `needs_you` says that this run could not get one
            if missing or gate.reworded or gate.result == "failed" and not gate.findings:
                left.append(f"{gate.name}: {plain(gate.text)}")
        return left

    def run(self):
        known = bool(self.evidence.read()["entries"])
        self.prepare()
        if known:
            self.resumed()
        self.deliver()
        if (self.state["current"] or {}).get("item"):
            result = self.do_fix(self.state["current"]["item"])
            if "fixing" in self.state["finish"].get("review", {}):
                self.settle_round(*result)
        tickets = self.tracker.tickets()
        if not tickets:
            raise Stop("this spec has no tickets. Cut it up with dev:tickets first")
        ready, waiting = self.sort_out(tickets)
        limit = max(self.limits["attemptsPerTicket"], self.limits["iterationsPerTicket"] * len(ready + waiting))
        current = self.state["current"]
        if current and current["id"] not in [t["id"] for t in ready]:
            branch = self.set_aside(current["id"])
            say(f"Set aside unfinished work on {current['id']}" + (f" in {branch}" if branch else ""))
            self.close_current()
        if self.args.ticket:
            wanted = self.args.ticket.lstrip("#")
            chosen = next((t for t in ready if t["id"] == wanted), None)
            if not chosen:
                why = next((w for t, w in waiting if t["id"] == wanted), "it is done, or not part of this spec")
                raise Stop(f"{self.args.ticket} cannot be built now: {why}")
            if current and self.state["current"] and current["id"] != wanted:
                raise Stop(f"{current['id']} is unfinished; continue that first")
            self.do_ticket(chosen, limit)
            say(f"The branch {self.branch} is in {self.work}. Run without --ticket to do the rest and open the pull request")
            return 2 if self.handed else 0
        while ready:
            self.do_ticket(ready[0], limit)
            tickets = self.tracker.tickets()  # read again: a person may have changed something meanwhile
            ready, waiting = self.sort_out(tickets)
        for ticket, why in waiting:
            say(f"{self.tracker.ref(ticket['id'])} not built: {why}")
        if self.head() == git("merge-base", self.base, "HEAD", cwd=self.work):
            say("Nothing was built, so there is no pull request")
            return 2
        return self.finish(tickets, waiting)

    # --- finishing ------------------------------------------------------------

    def changed_files(self):
        start = git("merge-base", self.base, "HEAD", cwd=self.work)
        return git("diff", "--name-only", "-z", start, "HEAD", cwd=self.work).split("\0")

    def call_cross_review(self, *args):
        result = containment.run_guarded([sys.executable, str(SKILLS / "cross-review/scripts/cross_review.py"), *args, "--subject",
                                          f"ralph-{self.id}"], self.work, self.lock)
        try:
            return json.loads(result.stdout)
        except ValueError:
            return {"error": cross_review.last_line(result.stderr)}

    def settle_round(self, settled, reason):
        """Pass on what a fix did about the cross-review's findings, and move on to the next round."""
        review = self.state["finish"]["review"]
        for number in review.pop("fixing"):
            after = settled[number]
            if reason or after["state"] not in ("fixed", "rejected"):
                after = {"state": "escalated", "note": (reason or after["note"]).strip() or "not settled"}
            self.call_cross_review("settle", number, after["state"], "--note", after["note"])
        review["next"] = cross_review.MAX_ROUNDS + 1 if reason else review["next"] + 1
        self.save()

    def cross_review(self, tickets, waiting):
        done = self.done()
        text = self.spec + "".join(f"\n\n---\n\nTicket {t['id']}: {t['title']}\n\n{t['body']}" for t in tickets if t["id"] in done)
        if waiting:
            text += "\n\n---\n\nNot built yet, so not missing from this change: " + ", ".join(t["title"] for t, _ in waiting)
        scope = {**self.scope, **gates.scope_of(*(t for t in tickets if t["id"] in done))}  # the issues whose text the reviewer gets
        lockfiles = [part for name in self.changed_files() if Path(name).name in LOCKFILES for part in ("--exclude", name)]
        excluded = []
        review = self.state["finish"].setdefault("review", {"next": 1, "rounds": 0, "reason": None, "findings": []})
        call = self.call_cross_review
        with tempfile.NamedTemporaryFile("w", suffix=".md") as spec:
            spec.write(text)
            spec.flush()
            while (number := review["next"]) and number <= cross_review.MAX_ROUNDS:
                say(f"Cross-review, round {number}")
                author = self.state.get("author") or self.builder
                command = ["diff", "--base", self.base, "--spec", spec.name, "--author", author, "--author-model",
                           self.state["model"] or "unknown", "--scope", json.dumps(scope), *agy_builder.reviewer_options(author),
                           *(["--restart"] if number == 1 else [])]
                report = call(*command, *excluded)
                if "the limit is" in report.get("error", "") and lockfiles and not excluded:
                    excluded = lockfiles  # too big with them; the report says they were left out
                    report = call(*command, *excluded)
                result = report.get("results", [{"status": "not run", "reason": report.get("error")}])[0]
                if result["status"] != "reviewed":
                    if self.args.command in UNATTENDED and outage(RemoteError(result["reason"])):
                        raise RemoteError(result["reason"])
                    review["reason"] = result["reason"]
                    self.note(gates.CROSS, "unavailable", detail=result["reason"])
                    say(f"  Not run: {result['reason']}")
                    break
                # A resumed publisher must be able to verify the response, including Astra's reasoning effort.
                review.update(rounds=number, kind=report["kind"], why=report["why"], model=result["model"],
                              provider=result.get("provider"), effort=result.get("effort"), notes=report["notes"])
                review.setdefault("by_round", {})[str(number)] = {
                    "author_model": self.authors(), "reviewer": result["model"], "findings": len(result["findings"])}
                serious = [f for f in result["findings"] if f["severity"] != "minor"]
                for finding in result["findings"]:
                    if finding["severity"] == "minor":
                        call("settle", finding["id"], "escalated", "--note", "minor; left for the user")
                say(f"  {result['model']}: {len(serious)} to settle, {len(result['findings']) - len(serious)} minor")
                if not serious or number == cross_review.MAX_ROUNDS:
                    break
                review["fixing"] = [f["id"] for f in serious]
                self.settle_round(*self.fix(f"Address cross-review findings, round {number}", findings=serious))
        if review["next"]:  # not when it was done before
            review.update(next=None, head=self.head(), until=self.head())  # `until` moves on with the CI fixes
        ledger = call("status")
        review["findings"] = ledger.get("settled", []) + ledger.get("waiting", [])
        self.save()

    def works(self):
        done = self.done()
        return [w for i, w in self.state["tickets"].items() if i in done] + self.state["finish"].get("fixes", [])

    def authors(self):
        """A branch can contain tickets built at different Neon tiers."""
        models = dict.fromkeys(run["model"] for work in self.works() if work.get("committed", not work.get("reason"))
                               for run in work.get("runs", []) if run.get("completed"))
        return ", ".join(models) or self.state["model"] or "an unrecorded model"

    def tidy(self):
        """Check the notes and minor findings against the finished code. Without an answer, all of them stay."""
        finish, works = self.state["finish"], self.works()
        if len(works) < 2 or finish.get("tidied", {}).get("head") == self.head():
            return  # nothing came after a single piece of work
        finish.pop("tidied", None)  # that was about earlier code
        minor = [f for w in works for f in w["findings"] if f["state"] == "noted"]
        notes = [n for w in works for n in w["notes"]]
        if not minor and not notes:
            return
        say("Checking the notes against the finished code")
        known = {f"M{n}": f for n, f in enumerate(minor, 1)}
        prompt = (PROMPTS / "notes.md").read_text() + cross_review.fenced("The notes, oldest first", "\n\n---\n\n".join(notes) or "None.")
        prompt += cross_review.fenced("The findings", "\n".join(f"{i}: {f['location']}: {f['problem']}" for i, f in known.items()) or "None.")
        effort = self.effort("notes")
        model = self.model_for(effort)
        cross_review.TIMEOUT = REVIEW_SECONDS
        try:
            with tempfile.TemporaryDirectory(prefix="ralph-notes-") as tmp:
                copy, repo = cross_review.reviewer_workspace(self.builder, cross_review.copy_tracked(self.work, tmp))
                if repo:
                    prompt += f"\n\nThe repository is {cross_review.location(repo)}."
                answer, _ = cross_review.asker(self.builder)(prompt, model, copy, TIDIED, effort=effort)
            if not (isinstance(answer, dict) and all(isinstance(answer.get(k), list) and all(isinstance(v, str) for v in answer[k])
                                                     for k in ("notes", "outdated"))):
                raise cross_review.NotRun("the answer was not in the required form")
        except (cross_review.NotRun, cross_review.Failure, OSError) as error:
            say(f"  Not done, so all of them stay: {error}")
            return
        kept = [n.strip() for n in answer["notes"] if n.strip()]
        outdated = [[f["location"], f["problem"]] for i, f in known.items() if i in answer["outdated"]]
        finish["tidied"] = {"head": self.head(), "notes": kept, "outdated": outdated}
        self.save()

    def to_check(self):
        """What no test or review settles, so a person looks at it before merging. It is no reason to call the run unfinished."""
        files = [f for f in self.changed_files() if not TEST_FILE.search(f)]
        found = []
        for pattern, text in ((MIGRATION, "This changes the database. Read the migration before merging"),
                              (SCREEN, "Nobody has looked at the changed screens. Try them before merging")):
            if names := [f"`{plain(f.replace('`', chr(39)))}`" for f in files if pattern.search(f)]:
                found.append(f"{text}: {', '.join(names[:8])}" + (f" and {len(names) - 8} more" if len(names) > 8 else ""))
        return found

    def prove_checks(self):
        """Run the checks again if no saved result covers the finished branch. `held_open` reports what they answer."""
        try:
            unproven = gates.Resume(self.root, self.id, self.base).checks().result == "pending"
        except (gates.Failure, worktree.Failure, cross_review.Failure):
            return  # `held_open` reports that too
        if unproven:
            say("Running the checks, because no saved result covers the finished branch")
            self.deadline = float("inf")  # no builder's time is left to count
            self.checked()
            self.drop_unstaged()

    def finish(self, tickets, waiting):
        finish = self.state["finish"]
        if finish.get("head") != self.head():
            review = finish.get("review", {})
            unseen = not review.get("next") and review.get("until") not in (None, self.head())
            if unseen or not review.get("next") and not finish.get("accepting"):  # otherwise it goes on where it was
                if not finish.get("updating"):
                    finish = self.state["finish"] = {"updating": True}
                self.update()  # first, so that what is tried and reviewed is what will be merged
                finish["updating"] = False
                self.save()
            self.accept(tickets, waiting)
            self.cross_review(tickets, waiting)
            self.accept(tickets, waiting, last=True)
            finish["head"], finish["reviewed"] = self.head(), finish["review"].get("head", self.head())
            self.save()
        else:
            self.update()  # the base may have moved since, and then the checks no longer say that this fits it
        self.prove_checks()
        self.tidy()
        if git("remote", "get-url", "origin", cwd=self.root, check=False) is None or self.tracker.kind != "github" and \
                subprocess.run(["gh", "repo", "view"], cwd=self.root, capture_output=True).returncode:
            say(f"There is no GitHub repository to push to. The finished branch is {self.branch}, in {self.work}")
            finish["ci"] = "not run: there is no GitHub repository"
            self.open_gates = self.held_open()
        else:
            number = self.publish(tickets, waiting)
            self.follow_ci(number)
            finish["head"] = self.head()
            self.tidy()  # a CI fix may have changed something
            self.publish(tickets, waiting)  # now with the CI result
        self.save()
        problems = self.needs_you(waiting)
        for problem in problems:
            say(f"Needs you: {problem.splitlines()[0]}")
        for thing in self.to_check():
            say(f"Before merging: {thing}")
        return 2 if problems else 0

    def gh(self, *args, check=True, text=None):
        result = subprocess.run(["gh", *args], cwd=self.work, capture_output=True, text=True, input=text, timeout=180)
        if result.returncode and check:
            raise RemoteError(f"gh {args[0]} {args[1]}: {result.stderr.strip()}")
        return result.stdout

    def open_pull_request(self, pushed=False):
        """This branch's pull request as a list of none or one. Stops if a person has taken it over."""
        target = self.base.removeprefix("origin/")
        found = json.loads(self.gh("pr", "list", "--head", self.branch, "--state", "open", "--json",
                                   "number,body,url,isDraft,baseRefName"))
        outcome = "The branch was pushed but the PR was left alone" if pushed else "Nothing was pushed"
        if found and (len(found) > 1 or not found[0]["isDraft"] or found[0]["baseRefName"] != target):
            raise Stop(f"{found[0]['url']} is not a draft into {target}, so someone is using it. {outcome}. "
                       "Turn it back into a draft, or push the branch yourself")
        if found and self.tracker.kind == "github" and found[0]["url"] != own_pr(self.state):
            raise Busy(f"{found[0]['url']} is not this run's draft. {outcome}")
        return found

    def respect_closed(self):
        """A person who closed the draft does not want another one from the same work."""
        found = json.loads(self.gh("pr", "list", "--head", self.branch, "--state", "all", "--json", "url,state,headRefOid,isCrossRepository"))
        for pr in found:
            # Its address may never have been saved, because the reply or the state was lost. So its commits tell whose it is.
            if pr["state"] == "CLOSED" and not pr["isCrossRepository"] and git(
                    "merge-base", "--is-ancestor", pr["headRefOid"], "HEAD", cwd=self.work, check=False) is not None:
                raise Busy(f"{pr['url']} was closed without merging, so nothing was pushed. Reopen it to go on with it. To start over, delete "
                           f"the branch {self.branch} and its worktree")

    def opening(self, text):
        """The description of a new pull request."""
        return text

    def publish(self, tickets, waiting):
        """Push, then open the draft pull request or update the text ralph wrote in it. Never merges."""
        self.confirm_approval()
        target, found = self.base.removeprefix("origin/"), self.open_pull_request()
        if not found:
            self.respect_closed()
        git("push", "--quiet", "--set-upstream", "origin", f"{self.branch}:refs/heads/{self.branch}", cwd=self.work, timeout=self.remote_timeout)
        self.confirm_approval()  # a competing PR can merge during the push
        if self.tracker.kind == "github":
            current = self.open_pull_request(pushed=True)
            if found and not current:
                raise Busy("The draft closed during the push")
            found = current
        self.open_gates = self.held_open()  # each time, because the factory publishes without `finish`
        start, end = "<!-- ralph:start -->", "<!-- ralph:end -->"
        text = f"{start}\n{self.fitting(tickets, waiting)}\n{end}"
        if found:
            body = found[0]["body"].replace("\r\n", "\n")
            old = re.compile(re.escape(start) + ".*?" + re.escape(end), re.S)
            body = old.sub(lambda _: text, body, count=1) if old.search(body) else f"{body}\n\n{text}"
            self.gh("pr", "edit", str(found[0]["number"]), "--body-file", "-", text=body)
            number, url = found[0]["number"], found[0]["url"]
        else:
            if self.tracker.kind == "github":
                marker = f"<!-- ralph:draft:{secrets.token_hex(16)} -->"
                save_draft(self.folder, {"branch": self.branch, "base": target, "head": self.head(), "marker": marker})
                text += f"\n{marker}"
            url = self.gh("pr", "create", "--draft", "--base", target, "--head", self.branch,
                          "--title", plain(self.spec_title), "--body-file", "-", text=self.opening(text)).strip().splitlines()[-1]
            number = int(url.rstrip("/").rsplit("/", 1)[1])
        if self.tracker.kind == "github":
            save_draft(self.folder, {"url": url})
        self.state["finish"]["url"] = url
        self.state["pull_request"] = url  # finish is reset for another round of work
        self.save()
        say(f"Draft pull request: {url}")
        return number

    def ci_result(self, number):
        """Wait for CI on the current commit. Returns (state, failed checks)."""
        deadline = time.monotonic() + self.limits["iterationMinutes"] * 60
        expected = (self.work / ".github/workflows").is_dir()
        empty = errors = unsure = 0
        while time.monotonic() < deadline:
            try:  # in one request, so the checks belong to that commit
                answer = json.loads(self.gh("pr", "view", str(number), "--json", "headRefOid,mergeable,statusCheckRollup"))
                seen, checks = answer["headRefOid"] == self.head(), latest_checks(answer["statusCheckRollup"] or [])
                errors = 0
            except (Stop, ValueError, subprocess.TimeoutExpired):  # GitHub did not answer, which is not the same as having no checks
                if self.args.command in UNATTENDED:
                    raise  # the scheduler needs the cause to decide whether to retry
                errors += 1
                if errors > 5:
                    return "unknown", []
                time.sleep(POLL)
                continue
            if seen and answer.get("mergeable") == "CONFLICTING":  # GitHub does not start pull request workflows then
                return "conflict", []
            if seen and answer.get("mergeable") == "UNKNOWN" and unsure < PATIENCE:  # it is still working that out
                unsure += 1
                time.sleep(POLL)
                continue
            if seen and checks and not any(c["bucket"] == "pending" for c in checks):
                bad = [c for c in checks if c["bucket"] == "fail"]
                return ("failed" if bad else "passed"), bad
            if seen and not checks:
                empty += 1
                if empty > (6 if expected else 3):  # it can take a moment for them to appear
                    return "unclear" if answer.get("mergeable") == "UNKNOWN" else "none", []
            time.sleep(POLL)
        return "still running", []

    def follow_ci(self, number):
        rounds, finish = self.limits["ciFixRounds"], self.state["finish"]
        merges = outdated = 0
        while True:
            attempt = finish.setdefault("ciRounds", 0)  # kept, so running it again does not start over
            say("Waiting for CI")
            state, bad = self.ci_result(number)
            if state == "conflict":
                say(f"  The pull request conflicts with {self.base.removeprefix('origin/')}")
                result = self.update() if merges < MAX_MERGES else "stuck"
                if result == "merged":
                    merges += 1
                    self.push()
                    continue
                if result == "current" and outdated < PATIENCE:  # GitHub has not caught up yet
                    outdated += 1
                    time.sleep(POLL)
                    continue
            if state in ("none", "unclear") and (finish.get("stuck") or {}).get("conflict"):
                state = "conflict"  # GitHub did not say so, but that is why
            names = ", ".join(c["name"] for c in bad)
            self.state["finish"]["ci"] = {"passed": "passed", "none": NO_CI,
                                          "unclear": "unknown: there are no checks, and GitHub did not say whether the pull request has conflicts",
                                          "conflict": f"not run: the pull request conflicts with `{self.base.removeprefix('origin/')}`",
                                          "unknown": "unknown: GitHub could not be asked",
                                          "still running": "still running when ralph stopped waiting"}.get(state, f"failed: {names}")
            say(f"  CI: {self.state['finish']['ci']}")
            if state != "failed" or attempt >= rounds:
                return
            log = ""
            for check in bad:
                run = re.search(r"/actions/runs/(\d+)", check["link"] or "")
                output = self.gh("run", "view", run.group(1), "--log-failed", check=False) if run else ""
                log += f"{check['name']} failed: {check['link']}\n{tail(output, 6000)}\n\n"
            before = self.head()
            finish["ciRounds"] += 1
            _, reason = self.fix(f"Fix failing CI, round {attempt + 1}", feedback=log)
            if reason or self.head() == before:
                self.state["finish"]["ci"] += f"; not fixed: {reason or 'the agent changed nothing'}"
                return
            self.push()

    def push(self):
        self.confirm_approval()
        self.open_pull_request()  # someone may have taken it over since
        git("push", "--quiet", "origin", f"{self.branch}:refs/heads/{self.branch}", cwd=self.work, timeout=self.remote_timeout)

    # --- reporting ------------------------------------------------------------

    def needs_you(self, waiting):
        """Everything a person has to look at, one string each."""
        ref, state, finish = self.tracker.ref, self.state["tickets"], self.state["finish"]
        found = [plain(finish["stuck"]["why"])] if finish.get("stuck") else []
        for ticket, why in waiting:
            reason = state.get(ticket["id"], {}).get("reason") if why == "needs a person" else None
            found.append(f"{ref(ticket['id'])} {plain(ticket['title'])}: {why}" + (f". {plain(reason)}" if reason else ""))
        done = self.done()
        found += [f"{ref(i)}: {lost}" for i in sorted(done - set(state)) if (lost := self.without_record(i))]
        works = [(ref(i), t) for i, t in state.items() if i in done]
        works += [(f["title"], f) for f in finish.get("fixes", [])]
        for name, work in works:
            found += [f"{name}: {f['state']} {f['severity']} at {plain(f['location'])}: {plain(f['problem'])}"
                      for f in work["findings"] if f["state"] in ("unresolved", "escalated")]
        review = finish.get("review", {})
        if review.get("reason"):
            found.append(f"The cross-review was not run: {plain(review['reason'])}")
        found += [f"Cross-review {f['id']} ({f['severity']}, {f['state']}) at {plain(f['location'])}: {plain(f['problem'])}"
                  + (f" Note: {plain(f['note'])}" if f["note"] else "")
                  for f in review.get("findings", []) if f["state"] in ("open", "escalated") and f["severity"] != "minor"]
        if finish.get("ci", "passed") not in ("passed", NO_CI):
            found.append(f"CI {plain(finish['ci'])}")
        return found + self.open_gates + self.more_needs()

    def without_record(self, ticket):
        """What to say about a ticket that is on the branch while ralph's own record of it is gone."""
        commit = git("log", "-1", "--format=%H", f"--grep=^Ralph-Ticket: {re.escape(ticket)}$", f"{self.base}..HEAD", cwd=self.work)
        tree = git("rev-parse", f"{commit}^{{tree}}", cwd=self.work) if commit else None
        reviews = [e for e in self.evidence.read()["entries"] if e["gate"] == gates.CODE and e["tree"] == tree and e["result"] in gates.RAN]
        if not reviews:
            return "there is no record of its review, so review it before merging"
        left = gates.Resume.unresolved(reviews[-1], tip=True)
        return "; ".join(f"unresolved {f['severity']} at {plain(f['location'])}: {plain(f['problem'])}" for f in left)

    def fitting(self, tickets, waiting, size=60000):
        """The description, without its less important parts if GitHub would refuse the length."""
        text = self.description(tickets, waiting)
        if len(text) > size:
            text = ("This text was too long for GitHub, so summaries, notes and minor findings are left out.\n\n"
                    + self.description(tickets, waiting, brief=True))
        return text if len(text) <= size else text[:size] + "\n\n**Cut off here: still too long.**"

    def description(self, tickets, waiting, brief=False):
        github, done, state = self.tracker.kind == "github", self.done(), self.state["tickets"]
        finish, titles = self.state["finish"], {t["id"]: t["title"] for t in tickets}
        works, tidied = self.works(), finish.get("tidied", {})
        lines = ["## Tickets", ""]
        for ticket in [t for t in titles if t in done]:
            lines.append(f"- {'Closes ' if github else ''}{self.tracker.ref(ticket)}: {plain(titles[ticket])}")
            if not brief and (summary := state.get(ticket, {}).get("summary")):
                lines.append("  " + plain(summary).replace("\n", "\n  "))
        if github and not waiting and self.id not in done:
            lines += ["", f"Closes #{self.id}"]
        lines += ["", "## Needs you", ""] + ([f"- {p}".replace("\n", "\n  ") for p in self.needs_you(waiting) + self.to_check()] or ["Nothing."])
        lines += self.more_sections()
        review = finish.get("review", {})
        lines += ["", "## Review", "", f"- Built by {self.authors()}. Every commit by ralph passed "
                  "the checks and a review by two fresh agents using the same CLI."]
        if any(not merge["built"] for merge in self.state.get("merges", [])):
            lines[-1] = lines[-1].replace("Every commit by ralph", "Except for merges without conflicts, every commit by ralph")
        lines += [f"- {text}" for text in self.state.get("switched", [])]
        if foreign := self.commits()[1]:
            lines.append(f"- Not made by ralph, so without those reviews: {', '.join(foreign)}")
        if review.get("model"):
            lines.append(f"- {review['kind'].capitalize()} review by {review['model']}, {review['rounds']} round(s) ({plain(review['why'])}).")
            lines += [f"- {plain(note)}" for note in review["notes"]]
            if finish.get("reviewed") != self.head():
                lines.append("- CI fixes, or changes merged in for a conflict, came after that review, so it did not cover them.")
        for merge in self.state.get("merges", []):
            how = ("conflicts in " + ", ".join(f"`{plain(n.replace('`', chr(39)))}`" for n in merge["conflicts"]) + " resolved by the builder"
                   if merge["conflicts"] else "the builder made the checks pass again" if merge["built"] else "no conflicts, so only the checks were run")
            lines.append(f"- Merged in `{merge['target']}` at {merge['base'][:9]}: {how}.")
        rejected = [f for w in works for f in w["findings"] if f["state"] == "rejected"]
        rejected += [f for f in review.get("findings", []) if f["state"] == "rejected"]
        lines += [f"- The builder rejected: {plain(f['problem'])} Evidence: {plain(f['note'])}".replace("\n", " ") for f in rejected]
        minor = [f for w in works for f in w["findings"] if f["state"] == "noted"
                 and [f["location"], f["problem"]] not in tidied.get("outdated", [])]
        minor += [f for f in review.get("findings", []) if f["severity"] == "minor" and f["state"] == "escalated"]
        lines += [f"- Minor, not fixed, {plain(f['location'])}: {plain(f['problem'])}".replace("\n", " ") for f in minor if not brief]
        if finish.get("ci"):
            lines.append(f"- CI: {plain(finish['ci'])}")
        lines += ["- Checks: " + ", ".join(f"`{c}`" for c in self.checks)]
        added = [p for w in works for p in w["packages"]]
        manifests = [n for n in self.changed_files() if Path(n).name in MANIFESTS]
        if added or manifests:
            lines += ["", "## Dependencies", ""] + [f"- Added `{p}`" for p in added]
            lines += [f"- Changed: {', '.join(f'`{n}`' for n in manifests)}"] if manifests else []
            if not brief and (declared := [n for n in manifests if Path(n).name not in LOCKFILES]):
                start = git("merge-base", self.base, "HEAD", cwd=self.work)
                diff = git("diff", "-U0", "--no-ext-diff", "--no-color", start, "HEAD", "--", *declared, cwd=self.work)
                new = [line[1:] for line in diff.splitlines() if line.startswith("+") and not line.startswith("+++")]
                lines += ["", "Lines added to them:", "", *(f"    {line}" for line in new[:200])]
                lines += ["", f"{len(new) - 200} more added lines are not shown."] if len(new) > 200 else []
        if tidied:
            notes = [f"- {plain(n)}".replace("\n", "\n  ") for n in tidied["notes"]]
        else:  # each may be a list already
            notes = [part for w in works if w["notes"] for part in (f"### {plain(w['title'])}", "", *map(plain, w["notes"]), "")]
        if notes and not brief:
            lines += ["", "## Notes from the builder", "", *([] if tidied else [
                "Each was written when that part was finished, so later parts may have changed it.", ""]), *notes]
        return "\n".join(lines)

    def reserve_tickets(self, tickets):
        if self.tracker.kind == "github":
            self.confirm_issue()
            wanted = (self.args.ticket or "").lstrip("#")
            own = own_pr(self.state)
            selected = [t for t in tickets if not t["closed"] and (not wanted or wanted == t["id"])]
            self.claims.reserve(t["id"] for t in selected)
            self.claims.check_worktrees(self.id)
            raw = open_issue(self.tracker, self.id)
            branch = self.claims.draft_branch(raw, self.state.get("after_pr")) if own else None
            check_prs(raw, own, self.claims.base, branch)
            children = children_of(self.tracker, raw)
            live = {str(t["number"]): t for t in children or [raw]}
            if hasattr(self, "work"):
                check_built(self.done(), tickets)
            for ticket in selected:
                issue = ticket["id"]
                if issue not in live or live[issue]["state"] != "OPEN":
                    raise Busy(f"#{issue} closed or left this spec while checking ownership")
                check_prs(live[issue], own, self.claims.base, branch)
            self.lock = (self.lock[0], *self.claims.handles.values())

    def run_alone(self, claims=None):
        """`run`, unless another process is working on this spec."""
        # Factory already owns the worker's scratch folder. Standalone runs own their own.
        folder = scratch.job_folder(prefix="ralph-job-") if claims is None else contextlib.nullcontext(self.scratch)
        with folder as self.scratch:
            try:
                with self.alone(claims):
                    return self.run()
            except KeyboardInterrupt:
                if claims is None:
                    cross_review.stop_all()  # before removing the folder the agents write to
                raise

    @contextlib.contextmanager
    def alone(self, claims=None):
        """Work on this spec with no other process doing so, and keep what was learned."""
        owner = contextlib.nullcontext(claims) if claims is not None else Claims(self.root, self.args.base)
        with containment.only_one(self.folder / "lock") as lock, owner as self.claims:
            if lock is None:
                raise Stop("another run is working on this spec, or what a killed run started has not stopped yet")
            self.lock = (lock,)
            self.load()  # again, now that no other run can change it
            if self.tracker.kind == "github":
                self.claims.reserve([self.id])
                if self.args.base:
                    ensure_claim_base(self.claims, timeout=self.remote_timeout)
                if url := recover_draft(self.folder, self.tracker, self.state):
                    self.state["pull_request"] = url
                    save_draft(self.folder, {"url": url})
                self.reserve_tickets(self.tracker.tickets())
            try:
                yield
            finally:
                self.save()

    def show(self):
        state = self.state
        def runs(work):
            for count, run in enumerate(work.get("runs", []), 1):
                agent = f" ({run['model']}, {run['effort']})" if run.get("model") else ""
                print(f"  Run {count}: {size_of(run)}{agent}")

        for number, ticket in state["tickets"].items():
            print(f"{self.tracker.ref(number)} {ticket['title']}: {ticket['outcome']}, {ticket['attempts']} attempt(s)")
            runs(ticket)
            if ticket.get("progress"):  # not in the ticket's comment, because reviewers read those
                print("  The builder's last progress note:\n" + "\n".join(f"    {line}" for line in ticket["progress"].splitlines()))
        for fix in state["finish"].get("fixes", []):
            print(f"{fix['title']}: {fix['attempts']} attempt(s)")
            runs(fix)
        if current := state["current"]:
            print(f"In progress: {current['id']}, {current['attempts']} attempt(s)")
            runs(current)
        for number, result in state["finish"].get("review", {}).get("by_round", {}).items():
            print(f"Cross-review {number} of {result['author_model']} by {result['reviewer']}: {result['findings']} finding(s)")
        if state["finish"].get("url"):
            print(f"{state['finish']['url']} (CI: {state['finish'].get('ci', 'unknown')})")
        print(f"Logs: {self.folder}")
        if state["tickets"] or state["current"]:
            print()
            gates.Resume(self.root, self.id).show()


def limit_memory():
    """Scope the whole CLI run, including builders, checks and reviewers. Status needs no scope."""
    if os.environ.pop("DEV_RALPH_SCOPED", None):
        return
    limit = git("config", "--local", "--get", "dev.ralphMemoryMax", cwd=os.getcwd(), check=False)
    if limit is None:
        return
    if not re.fullmatch(r"[1-9][0-9]*[MG]", limit):
        raise Stop("dev.ralphMemoryMax must be a positive number with M or G, such as 7G")
    os.environ["DEV_RALPH_SCOPED"] = "1"
    os.execvp("systemd-run", ["systemd-run", "--user", "--scope", "--quiet", f"--property=MemoryMax={limit}",
                              "--", sys.executable, *sys.argv])


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("run", "status"):
        p = commands.add_parser(name)
        p.add_argument("spec", help="the spec's issue number, or its folder in .scratch/")
        if name == "run":
            p.add_argument("--ticket", help="build only this ticket, and stop before the pull request")
            p.add_argument("--builder", choices=["claude", "codex", "agy"],
                           help="default: claude or codex, the first whose sandbox works. agy only if named")
            p.add_argument("--model", help="the builder's model (default: opus, Codex's own default, or automatic Neon effort)")
            p.add_argument("--effort", choices=reasoning.LEVELS, help="override automatic builder effort for this run")
            p.add_argument("--base", help="the branch to build on (default: the default branch)")
            p.add_argument("--dangerously-skip-sandbox", action="store_true",
                           help="for disposable machines only: agents can reach everything you can")
    args = parser.parse_args()
    if problem := agy_builder.refused(args):
        parser.error(problem)

    def interrupt(*_):
        raise KeyboardInterrupt
    signal.signal(signal.SIGTERM, interrupt)
    try:
        if args.command == "run":
            limit_memory()
        ralph = Ralph(args)
        if args.command == "status":
            return ralph.show()
        code = ralph.run_alone()
    except (Busy, Stop, TrackerError, cross_review.Failure, gates.Failure, worktree.Failure, OSError, subprocess.TimeoutExpired) as error:
        sys.exit(f"ralph: {error}")
    except KeyboardInterrupt:
        print("ralph: interrupted. Run the same command to continue", file=sys.stderr)
        cross_review.stop_all()
        os._exit(130)  # without waiting for the threads that ran them
    sys.exit(code)


if __name__ == "__main__":
    main()
