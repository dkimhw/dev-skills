"""One unattended pass over the labelled issues, summed up in a comment on the repo's report issue."""
import fcntl
import functools
import json
import os
import re
import time

from approval import AGENT, APPROVAL, MARK, SPEC, Approved, Missing, Withdrawn, login
from build import PR_MARK
from ralph import git, plain, sandbox_check, say
from tracker import HUMAN

REPORT_MARK = "<!-- dev-factory:report -->"
RUN_MARK = "<!-- dev-factory:run {} -->"
SECTIONS = ("Review", "Answer", "Rest")
MAX_REPORT = 60000
UNREAD = "Could not be read."
RALPH_STOPPED = "Ralph stopped on this ticket."  # how ralph starts its hand-over comment


class Daily:
    def __init__(self, factory, trouble, public):
        self.factory, self.trouble, self.public = factory, trouble, public
        self.reports = factory.folder / "reports"
        self.reports.mkdir(exist_ok=True)

    def run(self):
        """Exit codes are the factory's. Whatever happens, the run is reported."""
        identity = f"{time.strftime('%Y%m%dT%H%M%S')}-{time.time_ns() % 10**9:09}-{os.getpid()}"
        with open(self.factory.folder / "lock", "w") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                outcome, why, held = "Stopped early", "another factory run or watch holds this repo", False
            else:
                held = True
                self.take_over_unfinished()
                # So that a run that is killed is still reported, by the next one.
                self.save(f"{identity}.unfinished", RUN_MARK.format(identity) + "\n**Failed:** it was killed before it could report.\n")
                try:
                    outcome, why = self.work()
                except KeyboardInterrupt:
                    self.report(identity, "Stopped early", "it was interrupted")
                    raise
                except Exception as error:  # an unforeseen failure is reported like any other
                    say(f"  Stopped: {error}")
                    outcome, why = "Failed", str(error) or type(error).__name__
            needs = self.report(identity, outcome, why)
        if held and outcome == "Finished" and needs is not None:
            return 2 if needs else 0
        return 1

    def take_over_unfinished(self):
        """Only the holder of the repo lock writes these, so any that are there when it is taken are from dead runs."""
        for path in self.reports.glob("*.unfinished"):
            path.replace(path.with_suffix(".md"))

    def save(self, name, text):
        temporary = self.reports / f"{name}.tmp"
        temporary.write_text(text)
        temporary.replace(self.reports / name)

    # --- the work -------------------------------------------------------------------

    def work(self):
        """Returns how the run ended, and why."""
        factory = self.factory
        if git("remote", "get-url", "origin", cwd=factory.root, check=False) is None:
            return "Failed", "there is no GitHub repository to work from"
        git("worktree", "prune", cwd=factory.root)
        git("fetch", "--quiet", "origin", cwd=factory.root, timeout=factory.remote_timeout)
        sandbox_check.check = functools.lru_cache(sandbox_check.check)
        last = None
        for number in factory.candidates():
            factory.stopped = factory.step = None
            if factory.work_on(number) != 1:
                if factory.step != "wait":  # an issue with nothing to do says nothing about the trouble
                    last = None
                continue
            kind, reason = factory.stopped
            if kind == "outage":
                return "Stopped early", f"#{number}: {reason}"
            if kind == "handed over":
                continue
            if reason == last:
                return "Failed", f"two issues in a row stopped for the same reason: {reason}"
            last = reason
        return "Finished", ""

    # --- the report -----------------------------------------------------------------

    def report(self, identity, outcome, why):
        """Save it, then post every saved one. Returns whether something needs a person, or None if it could not be posted."""
        text, needs = self.write(identity, outcome, why)
        self.save(f"{identity}.md", text)
        (self.reports / f"{identity}.unfinished").unlink(missing_ok=True)
        try:
            self.post()
        except self.trouble as error:
            say(f"  The report could not be posted, so it is saved for the next run: {error}")
            return None
        return needs

    def write(self, identity, outcome, why):
        why = plain(self.public(why).split("\n")[0])[:500]
        sections, answered, covered, needs = {}, set(), set(), False
        try:
            answered, sections["Answer"] = self.answer()
            needs = bool(sections["Answer"])
        except self.trouble:
            sections["Answer"], needs = [UNREAD], True  # something may be waiting
        try:
            sections["Review"], covered = self.review()
        except self.trouble:
            sections["Review"] = [UNREAD]
        try:
            sections["Rest"] = self.rest(answered | covered)
        except self.trouble:
            sections["Rest"] = [UNREAD]
        first = f"**{outcome}:** {why}" if why else f"**{outcome}.**"
        head = [RUN_MARK.format(identity), first, ""]
        room, left = MAX_REPORT - len("\n".join(head)), len(SECTIONS)
        # The shortest first, so that what it does not use goes to the longer ones.
        for name in sorted(SECTIONS, key=lambda n: len("\n".join(sections[n]))):
            sections[name] = fitting(sections[name] or ["Nothing."], room // left)
            room, left = room - len("\n".join(sections[name])), left - 1
        for name in SECTIONS:
            head += [f"## {name}", "", *sections[name], ""]
        return "\n".join(head), needs

    def review(self):
        """The factory's own open pull requests, oldest first, and the numbers of the issues they close."""
        tracker = self.tracker()
        found = json.loads(tracker.gh("pr", "list", "--state", "open", "--author", "@me", "--limit", "200", "--json",
                                      "number,title,url,body,author,additions,deletions,isDraft"))
        lines, covered = [], set()
        for request in sorted(found, key=lambda r: r["number"]):
            body = request["body"].replace("\r\n", "\n")
            if PR_MARK not in body or login(request["author"]) != tracker.approver:
                continue
            closed = [int(n) for n in re.findall(r"\bCloses #(\d+)", body)]
            covered.update(closed)
            tickets = ", ".join(f"#{n}" for n in dict.fromkeys(closed))
            taken = "" if request["isDraft"] else ", no longer a draft"
            lines.append(f"- {request['url']} {plain(request['title'])}: {request['additions'] + request['deletions']} changed lines"
                         + (f", {tickets}" if tickets else "") + taken)
            check = re.search(r"^## Needs you\n+(.*?)(?=^## |<!-- ralph:end|\Z)", body, re.M | re.S)
            if check and check[1].strip() != "Nothing.":
                lines += [f"  {line}" for line in check[1].strip().splitlines()]
        return lines, covered

    def answer(self):
        """Drafts waiting for approval and issues handed over. Returns their numbers too."""
        factory, numbers, lines = self.factory, set(), []
        for label in (APPROVAL, HUMAN):
            rows = json.loads(self.tracker().gh("issue", "list", "--state", "open", "--label", factory.name(label),
                                                "--limit", "500", "--json", "number"))
            for number in sorted({row["number"] for row in rows} - numbers):
                try:
                    factory.look(number)
                    title = f"- #{number} {plain(factory.issue['title'])}"
                    if label == HUMAN:
                        if not (said := self.question()):
                            continue  # a person labelled it, so nobody is waiting for an answer
                        lines.append(f"{title}: {said}")
                    elif self.waits_for_approval():
                        lines.append(f"{title}: a draft spec waits for your approval")
                        for question in factory.state["draft"].get("questions", []):
                            lines.append(f"  - {plain(question['question'])} Recommended: {plain(question['recommendation'])}")
                    else:
                        continue
                except (Missing, *self.trouble) as error:
                    lines.append(f"- #{number}: could not be read. {plain(self.public(str(error)))[:300]}")
                numbers.add(number)
        return numbers, lines

    def waits_for_approval(self):
        """A posted draft with no newer approval."""
        draft = self.factory.state.get("draft") or {}
        if draft.get("published") or "posted" not in draft:
            return False
        try:
            return self.factory.approved(AGENT) <= draft["posted"]
        except (Withdrawn, *self.trouble):
            return True

    def question(self):
        """What the factory or ralph said when handing the issue over, or None if neither did."""
        for comment in reversed(self.factory.issue["comments"]["nodes"]):
            body = comment["body"].replace("\r\n", "\n")
            ours = MARK in body and "**Factory:**" not in body and "# Draft " not in body
            if (ours or body.startswith(RALPH_STOPPED)) and self.factory.tracker.can_write(login(comment["author"])):
                parts = [p for p in body.replace(MARK, "").strip().split("\n\n") if p]
                return plain(" ".join(" ".join(parts[1:2] or parts).split()))[:500]
        return None

    def rest(self, listed):
        """Every other open issue, once, under why it was left."""
        factory = self.factory
        rows = json.loads(self.tracker().gh("issue", "list", "--state", "open", "--limit", "1000", "--json", "number,body,labels"))
        asking = {factory.name(label) for label in (SPEC, AGENT, APPROVAL)}
        unlabelled, lines = 0, []
        for row in sorted(rows, key=lambda r: r["number"]):
            if row["number"] in listed or REPORT_MARK in row["body"]:
                continue
            labels = {label["name"] for label in row["labels"]}
            if factory.name(HUMAN) in labels:
                lines.append(f"- #{row['number']}: labelled `{factory.name(HUMAN)}`")
            elif not asking & labels:
                unlabelled += 1
            else:
                try:
                    factory.look(row["number"])
                    paused = (factory.state.get("paused") or {}).get("reason")
                    why = f"stopped, and will be tried again: {paused}" if paused else factory.status(str(row["number"]))[1]
                    lines.append(f"- #{row['number']} {plain(factory.issue['title'])}: {plain(self.public(why))}")
                except (Missing, *self.trouble) as error:
                    lines.append(f"- #{row['number']}: could not be read. {plain(self.public(str(error)))[:300]}")
        return lines + ([f"- {unlabelled} with no label that asks for work"] if unlabelled else [])

    def tracker(self):
        """One that knows the repository, without reading any issue."""
        tracker = Approved(self.factory.root, "1")
        tracker.identify()
        return tracker

    # --- the report issue -----------------------------------------------------------

    def post(self):
        """Every saved report, oldest first, each once. Its own lock, so that a run that found the repo held can report."""
        with open(self.factory.folder / "report-lock", "w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            tracker = self.tracker()
            number = self.report_issue(tracker)
            there = json.loads(tracker.gh("issue", "view", number, "--json", "comments"))["comments"]
            for path in sorted(self.reports.glob("*.md")):
                mark = RUN_MARK.format(path.stem)
                if not any(mark in comment["body"] for comment in there):
                    tracker.gh("issue", "comment", number, "--body-file", "-", text=path.read_text())
                path.unlink()

    def report_issue(self, tracker):
        found = json.loads(tracker.gh("issue", "list", "--state", "open", "--author", "@me", "--limit", "1000", "--json", "number,body"))
        if numbers := [row["number"] for row in found if REPORT_MARK in row["body"]]:
            return str(min(numbers))
        url = tracker.gh("issue", "create", "--title", "Factory: daily report", "--body-file", "-",
                         text=f"{REPORT_MARK}\nEach daily run of the factory adds a comment here. Close this issue to start a new one.")
        return url.strip().splitlines()[-1].rsplit("/", 1)[1]


def fitting(lines, room):
    """The lines that fit, and a count of those that don't."""
    kept, used = [], 0
    for line in lines:
        used += len(line) + 1
        if used > room - 100:
            return kept + [f"- {len(lines) - len(kept)} more lines are left out"]
        kept.append(line)
    return kept
