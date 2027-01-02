"""Ralph, as the factory runs it: on approved issues only, with a failing test before a bug fix, and with
acceptance scenarios the builder never sees."""
import contextlib
import hashlib
import json
import re
import shutil
import sys
import tempfile
import time
from pathlib import Path

SKILLS = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(SKILLS / "ralph/scripts"))
import ralph  # noqa: E402  (first: it adds the other script folders)
import containment  # noqa: E402
import cross_review  # noqa: E402
from approval import Approved, Withdrawn  # noqa: E402
from issue_claim import worktree  # noqa: E402
from tracker import HUMAN  # noqa: E402
from ralph import UNATTENDED, HandOver, Ralph, RemoteError, Stop, TimedOut, git, outage, plain, say, tail  # noqa: E402

PROMPTS = SKILLS / "factory/prompts"
ACCEPTANCE_ROUNDS = 2
TEST_FILE = re.compile(r"(^|/)(tests?|specs?|__tests__|testdata|fixtures|e2e)/|(^|/)test_[^/]*$|[._-](test|spec)s?\.[^/]+$", re.I)
CONFIG_FILE = re.compile(r"(^|/)([^/]*\.config\.[^/]+|\.[^/]*rc(\.[^/]+)?|package\.json|pyproject\.toml|conftest\.py|[^/]*\.(ini|cfg|toml))$")
TEXT = {"type": "string"}


def shape(**fields):
    return {"type": "object", "additionalProperties": False, "required": list(fields), "properties": fields}


def many(item):
    return {"type": "array", "items": item}


def choice(*names):
    return {"type": "string", "enum": list(names)}


REPRODUCTION = shape(status=choice("reproduced", "not_reproduced", "intended", "needs_human"), command=TEXT, explanation=TEXT)
SCENARIOS = shape(scenarios=many(shape(behaviour=TEXT, scenario=TEXT, expected=TEXT)))
TRIAL = shape(results=many(shape(id=TEXT, result=choice("passed", "failed", "not_run"), evidence=TEXT)))


def fits(value, schema):
    """Whether an agent's answer has the form it was asked for."""
    kind = schema["type"]
    if kind == "object":
        return isinstance(value, dict) and set(value) == set(schema["properties"]) and all(
            fits(value[name], part) for name, part in schema["properties"].items())
    if kind == "array":
        return isinstance(value, list) and all(fits(v, schema["items"]) for v in value)
    if kind == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if kind == "boolean":
        return isinstance(value, bool)
    return isinstance(value, str) and value in schema.get("enum", [value])


@contextlib.contextmanager
def checkout(root, commit):
    """The repo at that commit, in a folder that is gone afterwards."""
    with tempfile.TemporaryDirectory(prefix="factory-") as tmp:
        place = Path(tmp, "repo")
        try:
            # Git may have registered the checkout when cancellation interrupts add.
            git("worktree", "add", "-q", "--detach", str(place), commit, cwd=root)
            yield place
        finally:
            # Git requires two --force flags if add left its initialization lock.
            git("worktree", "remove", "--force", "--force", str(place), cwd=root, check=False)


@contextlib.contextmanager
def readable_by(cli, folder):
    """Where a read-only agent starts to read `folder`, and what to add to its prompt. agy gets a copy it cannot leave."""
    if cli != "agy":
        yield folder, ""
        return
    with tempfile.TemporaryDirectory(prefix="factory-agy-") as tmp:
        place, repo = cross_review.reviewer_workspace(cli, cross_review.copy_tracked(folder, tmp))
        yield place, f"\n\nThe copy of the repository is {cross_review.location(repo)}."


def ask(cli, model, prompt, schema, folder, good=lambda answer: True, *, effort=None):
    """One read-only agent, asked again once. Returns (answer, the model that gave it)."""
    model = model or ("opus" if cli == "claude" else None)
    with readable_by(cli, folder) as (place, where):
        for _attempt in range(2):
            try:
                answer, used = cross_review.asker(cli)(prompt + where, model, place, schema, effort=effort)
                if fits(answer, schema) and good(answer):
                    return answer, used
                reason = f"{cli} did not answer in the required form"
            except cross_review.NotRun as error:
                reason = str(error)
    raise RemoteError(f"{reason} (tried twice)")


def block(text):
    """Output as a code block on GitHub, whatever it contains."""
    return "\n".join("    " + line for line in text.replace("<!--", "<\u200b!--").splitlines()) or "    (no output)"


def digest(ticket, comments=False):
    """Stands for the text of a ticket. Ralph's own reports in the comments do not count as a change."""
    said = [c for c in ticket["comments"] if not c.startswith("Ralph stopped on this ticket.")] if comments else []
    return hashlib.sha256(json.dumps([ticket["title"], ticket["body"], said]).encode()).hexdigest()

PR_MARK = "<!-- dev-factory:pr -->"  # on every pull request the factory opens


class Build(Ralph):
    bug = False

    def open_tracker(self):
        return Approved(self.root, self.args.spec)

    @property
    def private(self):
        """Outside the repo and its git data, because the builder can read both. The home folder is hidden from it."""
        name = f"{self.root.name}-{hashlib.sha256(str(self.root).encode()).hexdigest()[:8]}"
        folder = Path.home() / ".local/state/dev-factory" / name / self.id
        folder.mkdir(parents=True, exist_ok=True, mode=0o700)
        return folder

    def read_config(self, at=None):
        super().read_config(at)
        for folder in self.readable:
            opened, private = Path(folder).expanduser().resolve(), self.private.resolve()
            if opened.is_relative_to(private) or private.is_relative_to(opened):
                raise Stop(f"`sandbox.readable` opens {folder}, where the acceptance scenarios are kept. Name smaller folders")

    fixed = None  # the model that the builder's first answer came from. An alias such as `opus` may stand for another one later
    settled = False  # whether the builder stays even if the worktree is clean, because it has answered or handed over

    @property
    def model(self):
        return self.fixed or super().model

    def ask_builder(self, *args, **more):
        self.reported_model = None
        answer = super().ask_builder(*args, **more)
        # A failed command may already have written work under the model named in its header.
        if not self.fixed and (answer is not None or self.reported_model and self.has_work(self.root, self.base, self.branch)):
            self.fixed, self.settled = self.state["model"] if answer is not None else self.reported_model, True
            self.chosen()
        return answer

    def set_aside(self, name):
        self.settled = True
        self.chosen()  # first, because afterwards the worktree no longer shows that the builder did anything
        return super().set_aside(name)

    @property
    def chosen_model(self):
        """The model its builder is started with, or None for Codex's own default."""
        if self.builder == "agy":
            return self.args.model  # pin the requested tier, never the last automatic choice
        return self.model or ("opus" if self.builder == "claude" else None)

    def chosen(self):
        """Called when a build is ready to start, when the other CLI took over, when the exact model is known, and before work is
        set aside. The factory replaces it, to record who builds."""

    def choose_builder(self):
        """It is asked again once a build starts. One that took over in the pre-flight stays, if the base still allows it."""
        if not self.spent or not self.may_switch_to(self.builder):
            super().choose_builder()

    @staticmethod
    def has_work(root, base, branch):
        """Whether the build has commits or unfinished changes, which are its builder's. Yes if git cannot tell."""
        if git("rev-list", "-n1", f"{base}..refs/heads/{branch}", cwd=root, check=False) != "":
            return True
        try:
            rows = worktree.worktrees(root)  # by branch, as the build finds it: the folder may have been moved
        except worktree.Failure:
            return True
        return any(git("status", "--porcelain", "--untracked-files=normal", cwd=row["path"], check=False) != ""
                   for row in rows if row["branch"] == branch and Path(row["path"]).is_dir())

    def fall_back(self, reason):
        """Only while nothing is built: a branch has one author, or it is unclear who may review it."""
        if self.settled or hasattr(self, "work") and self.has_work(self.root, self.base, self.branch):
            return False
        if not super().fall_back(reason):
            return False
        self.fixed = None  # it was the other CLI's
        self.chosen()
        return True

    def consult(self, prompt, schema, folder, good=lambda answer: True, *, phase="assess"):
        """`ask` with this run's builder, moving to the other CLI if it is out of usage."""
        if self.builder == "agy":  # another process may have fetched a newer base before this checkout was made
            self.confirm_consent(git("rev-parse", "HEAD", cwd=folder))
        try:
            effort = self.effort(phase)
            model = self.model_for(effort)
            return ask(self.builder, model, prompt, schema, folder, good, effort=effort)
        except RemoteError as error:
            if not self.fall_back(str(error)):
                raise
            return self.consult(prompt, schema, folder, good, phase=phase)

    def opening(self, text):
        return f"{PR_MARK}\n{text}"  # outside what is rewritten, so it stays

    def confirm_issue(self):
        """Nothing more: reading the issue raises if its approval is gone, and the factory looks for holds itself."""

    def confirm_approval(self):
        # Reading them raises if the approval is gone, or if anyone else changed something.
        tickets = self.tracker.tickets()
        if self.holds_spec and HUMAN in self.tracker.fetch(self.tracker.id)["labels"]:
            raise Withdrawn("its issue waits for you")
        self.reserve_tickets(tickets)
        self.as_built(tickets)
        if self.holds_spec and self.spec_changed():
            raise HandOver("The spec was changed after it was built, so nothing is pushed. Put the change in a new issue.")

    def open_pull_request(self, pushed=False):
        found = super().open_pull_request(pushed)
        if self.holds_spec and not found:
            raise Withdrawn("its pull request was closed")  # or publishing would open another
        return found

    holds_spec = False  # set while a finished pull request is reworked: then the spec must still be what was built

    def spec_changed(self):
        if self.tracker.single:
            now = self.tracker.around()
        else:
            spec = self.tracker.spec()
            now = f"# {spec['title']}\n\n{spec['body']}"
        return self.state.get("spec_text") not in (None, hashlib.sha256(now.encode()).hexdigest())

    def as_built(self, tickets):
        for ticket in tickets:
            built = self.state.get("texts", {}).get(ticket["id"])
            if ticket["id"] in self.done() and built and built != digest(ticket):
                raise HandOver(f"{self.tracker.ref(ticket['id'])} was changed after it was built, and what is built is not built again. Put the change "
                               "in a new ticket or issue. Or, to start over, close the pull request, and delete the branch "
                               f"`{self.branch}` and its worktree.")

    def prepare(self):
        if not git("for-each-ref", f"refs/heads/{self.state.get('branch') or self.id + '-*'}", cwd=self.root):
            # Started over. Said now, because a branch of the same name may be made without getting any further.
            self.state.update(branch=None, author=None, model=None)
            self.save()
        super().prepare()
        self.state["branch"] = self.branch  # once it is gone, the next build is a new one
        self.save()
        self.chosen()  # only now: what never got this far has nothing that ties it to a builder
        tickets = self.tracker.tickets()
        if self.tracker.single:  # it is its own ticket, so it is not repeated as the spec
            self.spec = self.tracker.around()
        approved = hashlib.sha256(self.spec.encode()).hexdigest()
        if not self.done():
            self.state["spec_text"] = approved  # so that rework can tell whether it is still what was built
        self.as_built(tickets)
        self.tickets = tickets
        if not self.holds_spec and not self.write_scenarios():
            (self.private / "scenarios.json").unlink(missing_ok=True)

    def sort_out(self, tickets):
        self.as_built(tickets)  # they are read again after each one that is built
        self.tickets = tickets
        return super().sort_out(tickets)

    # --- bugs: a failing test comes first ---------------------------------------

    def is_bug(self, item):
        return not item.get("fix") and (self.bug or "bug" in item["labels"])

    def repros(self, item=None):
        """The reproductions that matter now: of this ticket, and of the bugs already fixed on this branch."""
        wanted = self.done() | {(item or self.state["current"] or {}).get("id")}
        return [r for number, r in self.state.get("repros", {}).items() if number in wanted]

    def build(self, item, limit=None):
        known = self.state.get("repros", {}).get(item["id"])
        if known and (not self.is_bug(item) or known["for"] != digest(item, comments=True)):  # it says something else now
            self.set_aside(item["id"])
            del self.state["repros"][item["id"]]
            self.close_current()
            known = None
        if self.is_bug(item) and not known:
            self.reproduce(item)
        return super().build(item, limit)

    def commit(self, subject, current, trailers=(), amend=False):
        super().commit(subject, current, trailers, amend)
        if self.building:
            self.state.setdefault("texts", {})[self.building["id"]] = digest(self.building)

    building, tickets = None, ()

    def do_ticket(self, ticket, limit):
        self.building = ticket
        try:
            self.write_scenarios()  # anew if a ticket has changed since
            super().do_ticket(ticket, limit)
        finally:
            self.building = None

    def reproduce(self, item):
        """Get a test that fails because of the bug, and have a fresh agent confirm it. Nothing is fixed before that."""
        current = self.begin(item)
        tried = current.setdefault("reproducing", {"attempts": 0, "feedback": ""})
        allowed, broken = self.limits["attemptsPerTicket"], 0

        def failed(why):
            current["history"].append(why)
            tried["feedback"] = why
            say(f"  {why.splitlines()[0]}")

        while True:
            if tried["attempts"] >= allowed:
                raise HandOver(f"The bug could not be reproduced in {allowed} attempts, so nothing was fixed. The last problem:\n\n"
                               + tail(tried["feedback"], 1500))
            tried["attempts"] += 1
            self.deadline = time.monotonic() + self.limits["iterationMinutes"] * 60
            self.save()
            say(f"  Reproducing the bug, attempt {tried['attempts']} with {self.builder}")
            start, log = self.head(), self.folder / f"{time.strftime('%Y%m%d-%H%M%S')}-{item['id']}-reproduce.log"
            try:
                answer = self.ask_builder(self.reproduction_prompt(item, tried["feedback"]), log, REPRODUCTION,
                                          lambda a: fits(a, REPRODUCTION), item=item, attempt=tried["attempts"])
            except TimedOut as error:
                failed(f"The agent did not finish: {error}.")
                continue
            except KeyboardInterrupt:
                tried["attempts"] -= 1
                raise
            if answer is None:
                tried["attempts"] -= 1
                if self.fall_back(self.problem):
                    broken = 0
                    continue
                broken += 1
                if broken == 2:
                    raise RemoteError(f"{self.builder} failed twice: {self.problem}. Its output is in {log}")
                continue
            broken = 0
            self.stage(start)
            why = answer["explanation"].strip()
            if answer["status"] == "intended":
                raise HandOver(f"This looks like intended behaviour, so nothing was changed.\n\n{why}")
            if answer["status"] == "not_reproduced":
                raise HandOver(f"The bug could not be reproduced, so nothing was fixed.\n\n{why}")
            if answer["status"] == "needs_human":
                raise HandOver(why)
            changes = [line.split("\t", 1) for line in git("diff", "--cached", "--name-status", "--no-renames", cwd=self.work).splitlines()]
            command = answer["command"].strip()
            if not changes or not command or "\n" in command:
                failed("The agent said the bug is reproduced, but did not leave a test and one command, on one line, that runs it.")
                continue
            if wrong := [name for kind, name in changes if kind == "D" or not TEST_FILE.search(name)]:
                failed(f"Only tests may be added or changed at this point, but these were too: {', '.join(wrong)}. Undo that.")
                continue
            runs = [self.contained(command, limit=self.left()) for _ in range(2)]  # twice, so a flaky one is noticed
            self.drop_unstaged()
            if any(good for good, _ in runs):
                failed(f"`{command}` should fail while the bug is there, but it passed"
                       + (" once in two runs." if not all(good for good, _ in runs) else ".") + f"\n{runs[0][1]}")
                continue
            if stopped := [output for _, output in runs if re.fullmatch(r"it was stopped after .*", output.strip())]:
                failed(f"`{command}` did not finish, which is not the same as failing: {stopped[0]}.")
                continue
            say("  Confirming the bug")
            if problems := self.doubts(item, command, "\n\nThe second run:\n\n".join(output for _, output in runs), why):
                failed(f"A reviewer does not accept this as the reported bug.\n\n{problems}")
                continue
            files = [name for _, name in changes]
            self.state.setdefault("repros", {})[item["id"]] = {
                                   "command": command, "why": why, "start": start, "for": digest(item, comments=True), "before": tail(runs[0][1], 1500), "after": None, "files": files,
                                   "blobs": {name: git("rev-parse", f":{name}", cwd=self.work) for name in files},
                                   "added": {name: self.added(name) for name in files}}
            self.save()
            say(f"  Reproduced: {command}")
            return

    def reproduction_prompt(self, item, feedback):
        ways = (SKILLS / "diagnose/SKILL.md").read_text().split("### Ways to construct one", 1)[1].split("### Tighten", 1)[0]
        text = (PROMPTS / "reproduce.md").read_text() + "\n\n## Ways to construct a reproduction" + ways
        text += "\n\n## Checks this repo already has\n\n" + "\n".join(f"- `{c}`" for c in self.checks)
        text += cross_review.fenced("The bug report", self.material(item))
        if self.dirty():
            text += "\n\nAn earlier agent left its attempt in the worktree. Read it first, then keep, change or remove it."
        return text + (cross_review.fenced("Why the last attempt was not accepted", feedback) if feedback else "")

    def doubts(self, item, command, output, why):
        """What a fresh read-only agent has against the reproduction, or an empty string."""
        rules = "\n\n".join(((PROMPTS / "confirm-bug.md").read_text(), (cross_review.PROMPTS / "common.md").read_text()))
        prompt = cross_review.fenced("The bug report", super().material(item))
        prompt += cross_review.fenced("The test that was added", git("diff", "--cached", "--no-ext-diff", "--no-color", cwd=self.work))
        prompt += cross_review.fenced(f"The output of `{command}`", output) + cross_review.fenced("What its author says", why)
        with tempfile.TemporaryDirectory(prefix="factory-") as tmp:
            copy, repo = cross_review.reviewer_workspace(self.builder, cross_review.copy_tracked(self.work, tmp))
            model = self.model_for("high")
            result = cross_review.review("confirm-bug", rules + cross_review.access(True, repo) + prompt,
                                         (self.builder, model, "code-review", ""), "", copy)
        if result["status"] != "reviewed":
            if self.fall_back(result["reason"]):
                return self.doubts(item, command, output, why)
            self.state["current"]["reproducing"]["attempts"] -= 1  # not the bug's fault
            raise RemoteError(f"the bug could not be confirmed: {result['reason']}. The work is kept")
        serious = [dict(f, id=f"{n}.") for n, f in enumerate(result["findings"], 1) if f["severity"] != "minor"]
        return ralph.describe(serious)

    def added(self, name):
        diff = git("diff", "--cached", "-U0", "--no-ext-diff", "--no-color", "--", name, cwd=self.work, raw=True)
        return [line[1:] for line in diff.split("@@", 1)[-1].splitlines() if line.startswith("+")]

    def confirmed(self, repro, names):
        """Write a reproduction's files as they were when it was confirmed."""
        for name in names:
            path = self.work / name
            if path.is_symlink() or not path.parent.resolve().is_relative_to(self.work.resolve()):
                raise HandOver(f"The change replaces {name}, which reproduces the bug, with a link.")
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(git("cat-file", "blob", repro["blobs"][name], cwd=self.work, raw=True))

    def restore(self, repro):
        """Put the confirmed test back where the builder changed or removed it. Tests added beside it stay."""
        def intact(name):
            path = self.work / name
            lines = iter(path.read_text(errors="replace").splitlines() if path.is_file() else [])
            return all(line in lines for line in repro["added"][name])  # all of them, in this order
        lost = [name for name in repro["files"] if not intact(name)]
        self.confirmed(repro, lost)
        if lost:
            git("add", "--", *lost, cwd=self.work)

    def run_checks(self):
        for repro in self.repros() if self.state["current"] else []:
            self.restore(repro)
            self.confirmed(repro, repro["files"])  # for this one command, so nothing around the test can switch it off
            good, output = self.contained(repro["command"], limit=self.left())
            self.drop_unstaged()
            if not good:
                return f"The bug is still there. `{repro['command']}` failed:\n{output}"
            repro["after"] = tail(output, 1500)
            if self.toothless(repro):
                return (f"The test that reproduces the bug no longer catches it: with the fix taken out, `{repro['command']}` passes. Something "
                        f"around it, in {', '.join(repro['files'])}, a shared fixture or the test configuration, switches it off. Leave the test in force.")
        return super().run_checks()

    def toothless(self, repro):
        """Whether the test as it will be committed, with its fixtures and configuration, passes on the code from before the fix."""
        everything = [n for n in git("diff", "--cached", "--name-only", "--no-renames", "-z", repro["start"], cwd=self.work).split("\0") if n]
        changed = [n for n in everything if not TEST_FILE.search(n) and not CONFIG_FILE.search(n)]
        around = [n for n in everything if n not in changed and not (
            n in repro["blobs"] and git("rev-parse", f":{n}", cwd=self.work) == repro["blobs"][n])]
        if not around:
            return False
        if not changed:
            raise HandOver(f"The only changes are to tests and configuration ({', '.join(around)}), so it cannot be told apart from switching the "
                           "test off. A person has to judge it.")
        before = set(git("ls-tree", "-r", "--name-only", "-z", repro["start"], cwd=self.work).split("\0"))
        if old := [n for n in changed if n in before]:
            git("restore", f"--source={repro['start']}", "--worktree", "--", *old, cwd=self.work)
        for name in set(changed) - before:
            (self.work / name).unlink(missing_ok=True)
        good, _ = self.contained(repro["command"], limit=self.left())
        self.drop_unstaged()
        return good

    def material(self, item):
        text = super().material(item)
        for repro in self.repros(item) if item.get("fix") else [r for i, r in self.state.get("repros", {}).items() if i == item["id"]]:
            text += (f"\n\n---\n\nThe bug is reproduced by `{repro['command']}`, in {', '.join(repro['files'])}.\n\n"
                     f"{repro['why']}\n\nIts output before the fix:\n\n{repro['before']}")
        return text

    def prompt(self, item, current):
        text = super().prompt(item, current)
        for repro in self.repros():
            self.restore(repro)
        if self.is_bug(item):
            text += "\n\n" + (PROMPTS / "fix.md").read_text()
        return text

    # --- features: scenarios the builder never sees -------------------------------

    def write_scenarios(self):
        """Written from the approved text and the base branch, before anything is built from that text. False if there are only bugs."""
        tickets = [t for t in self.tickets if not t["closed"] and not self.is_bug(t)]
        if not tickets:
            return False
        text = f"{self.spec}\n\n" + "\n\n---\n\n".join(f"Ticket: {t['title']}\n\n{t['body']}" + "".join(
            f"\n\nComment:\n{c}" for c in t["comments"]) for t in tickets)
        version, path = hashlib.sha256(text.encode()).hexdigest(), self.private / "scenarios.json"
        if path.exists() and json.loads(path.read_text())["for"] == version:
            return True
        say("Writing acceptance scenarios")
        with checkout(self.root, self.base) as copy:
            answer, _ = self.consult((PROMPTS / "scenarios.md").read_text() +
                                     cross_review.fenced("The approved spec and tickets", text), SCENARIOS, copy,
                                     lambda a: a["scenarios"], phase="plan")
        found = [{"id": f"S{n}", **s} for n, s in enumerate(answer["scenarios"], 1)]
        temporary = path.with_suffix(".tmp")
        temporary.write_text(json.dumps({"for": version, "scenarios": found}, indent=2))
        temporary.replace(path)
        say(f"  {len(found)} scenarios, kept out of the builder's reach")
        return True

    def try_scenarios(self, waiting):
        """Have a fresh agent run them in a copy of the worktree. Returns one result per scenario."""
        self.state["finish"]["acceptance"]["for"] = self.scenarios_for()
        scenarios = json.loads((self.private / "scenarios.json").read_text())["scenarios"]
        prompt = (PROMPTS / "accept.md").read_text()
        if waiting:
            prompt += "\n\nThese parts are not built yet, so mark scenarios that need them `not_run`: " + ", ".join(
                t["title"] for t, _ in waiting)
        prompt += cross_review.fenced("The scenarios", json.dumps(scenarios, indent=2))
        self.deadline = time.monotonic() + self.limits["iterationMinutes"] * 60
        ids = {s["id"] for s in scenarios}

        def complete(answer):
            return fits(answer, TRIAL) and sorted(r["id"] for r in answer["results"]) == sorted(ids)

        with tempfile.TemporaryDirectory(prefix="factory-accept-") as tmp:
            copy = Path(tmp, "repo")
            # With what git ignores, such as installed packages. Without .git, so it is no way back into the repo.
            shutil.copytree(self.work, copy, symlinks=True, ignore=lambda folder, names: [".git"] if Path(folder) == self.work else [])
            failures = 0
            while True:
                try:  # the log holds the scenarios, so it is kept with them
                    answer = self.ask_builder(prompt, self.private / "accept.log", TRIAL, complete, copy, [self.work])
                except TimedOut as error:
                    raise Stop(f"the agent running them did not finish: {error}")
                if answer:
                    break
                if not self.fall_back(self.problem):
                    failures += 1
                    if failures == 2:
                        raise RemoteError(f"{self.builder} gave no usable answer: {self.problem}")
        known = {s["id"]: s for s in scenarios}
        return [{"id": r["id"], "behaviour": known[r["id"]]["behaviour"], "result": r["result"],
                 "evidence": r["evidence"] if r["result"] == "not_run" else ""} for r in sorted(
                     answer["results"], key=lambda r: int(r["id"][1:]))]

    def accept(self, tickets, waiting, last=False):
        finish = self.state["finish"]
        if not (self.private / "scenarios.json").exists() or (not last and "review" in finish and not finish["review"]["next"]):
            return  # only bugs, or taken up again after the cross-review
        state = finish.setdefault("acceptance", {"round": 1, "results": [], "reason": None, "head": None, "notes": [], "failures": 0})
        if state["head"] == self.head():
            return
        finish["accepting"] = True
        while True:
            say("Trying the acceptance scenarios" + (" once more, after the review's fixes" if last else ""))
            built_by = self.state["model"], self.state.get("author")
            try:
                state.update(results=self.try_scenarios(waiting), head=self.head(), reason=None)
            except Stop as error:
                if self.args.command in UNATTENDED and outage(error):
                    raise  # Keep the draft unpublished until acceptance can run.
                state["failures"] += 1
                if state["failures"] == 1:  # perhaps a usage limit; the next pass goes on from here
                    raise
                state.update(results=[], reason=str(error), head=self.head())
                say(f"  Not run: {error}")
                break
            finally:
                self.state["model"], self.state["author"] = built_by  # the one that built it, which decides who may review it
            failed = [r for r in state["results"] if r["result"] == "failed"]
            say(f"  {self.tally()}")
            self.save()
            if last or not failed or state["round"] > ACCEPTANCE_ROUNDS:
                break
            state["round"] += 1
            before = self.head()
            # Only the behaviour. The scenario itself stays hidden, or the fix would be made for it.
            findings = [{"id": f"F{n}", "severity": "should-fix", "location": "acceptance", "problem": f"This does not work: {r['behaviour']}",
                         "consequence": "The finished work does not do what was approved.", "evidence": "It was tried from the outside, and "
                         "failed. How it was tried is withheld; go by the spec.", "state": "open", "note": ""} for n, r in enumerate(failed, 1)]
            settled, reason = self.fix(f"Correct behaviour that failed acceptance, round {state['round'] - 1}", findings=findings)
            state["notes"] = [f"{f['problem']} The builder disagrees: {f['note']}" for f in settled.values() if f["state"] == "rejected"]
            if reason or self.head() == before:
                state["notes"] += [reason] if reason else []
                break
        finish["accepting"] = False
        self.save()

    def scenarios_for(self):
        path = self.private / "scenarios.json"
        return json.loads(path.read_text())["for"] if path.exists() else None

    def finish(self, tickets, waiting):
        finish, wanted = self.state["finish"], self.scenarios_for()
        if wanted is None:  # what they were for is no longer part of this
            finish.pop("acceptance", None)
        state = finish.get("acceptance")
        if state and (state["reason"] or state.get("for") != wanted):  # left out last time, or written anew since
            state.update(head=None, failures=0)
            finish.update(head=None, accepting=True)
        elif wanted and not state and finish.get("head"):  # it was finished before there were any
            finish.update(head=None, accepting=True)
        return super().finish(tickets, waiting)

    def tally(self):
        results = self.state["finish"]["acceptance"]["results"]
        count = {name: sum(r["result"] == name for r in results) for name in ("passed", "failed", "not_run")}
        return f"{count['passed']} of {len(results)} acceptance scenarios passed" + "".join(
            f", {count[name]} {text}" for name, text in (("failed", "failed"), ("not_run", "not run")) if count[name])

    # --- the pull request --------------------------------------------------------

    def more_needs(self):
        found, state = [], self.state["finish"].get("acceptance")
        if state:
            found += [f"Failed acceptance: {plain(r['behaviour'])}" for r in state["results"] if r["result"] == "failed"]
            found += [f"Not tried in acceptance: {plain(r['behaviour'])} ({plain(r['evidence'])})" for r in state["results"] if r["result"] == "not_run"]
            found += [f"Acceptance: {plain(note)}" for note in state["notes"]] if found else []
            if state["reason"]:
                found.append(f"The acceptance scenarios were not run: {plain(state['reason'])}")
        return found

    def more_sections(self):
        lines, state = [], self.state["finish"].get("acceptance")
        if self.state.get("reworked"):
            lines += ["", "## Review comments", "", "Commits for review comments came after the acceptance scenarios and the "
                      "cross-review, so neither covered them."]
        if state and state["results"]:
            lines += ["", "## Acceptance", "", f"{self.tally()}. They were written from the approved text before the build, by an agent "
                      "that built nothing, and the builder was told only which behaviour failed.", ""]
            lines += [f"- {r['result'].replace('_', ' ')}: {plain(r['behaviour'])}" + (f" ({plain(r['evidence'])})" if r["evidence"] else "")
                      for r in state["results"]]
            if state["head"] != self.head():
                lines += ["", "Later commits were not tried against them."]
        done = self.done()
        for number, repro in self.state.get("repros", {}).items():
            if number in done and repro["after"] is not None:
                lines += ["", f"## The bug in {self.tracker.ref(number)}", "", plain(repro["why"]), "", f"`{repro['command']}` before the fix:", "",
                          block(repro["before"]), "", "After it:", "", block(repro["after"])]
        return lines
