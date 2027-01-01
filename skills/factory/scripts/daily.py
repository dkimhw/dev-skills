"""One unattended pass over the labelled issues, summed up in a comment on the repo's report issue."""
import contextlib
import fcntl
import functools
import json
import os
import re
import signal
import threading
import time

import agenda
import capacity
import scratch
from approval import AGENT, APPROVAL, MARK, SPEC, Approved, Missing, Untrusted, Withdrawn, login
from build import PR_MARK
from issue_claim import Busy
from ralph import PATIENCE, POLL, Stop, cross_review, git, outage, plain, sandbox_check, say
from schedule import Schedule
from rework import said
from tracker import HUMAN

REPORT_MARK = "<!-- dev-factory:report -->"
RUN_MARK = "<!-- dev-factory:run {} -->"
SECTIONS = ("Review", "Answer", "Next", "Rest")
MAX_REPORT = 60000
UNREAD = "Could not be read."
UNCOVERED = r"came after|did not cover|were not tried|without those reviews|not run:"  # how a description says what was not checked
RALPH_STOPPED = "Ralph stopped on this ticket."  # how ralph starts its hand-over comment


class Daily:
    def __init__(self, factory, trouble, public):
        self.factory, self.trouble, self.public = factory, trouble, public
        self.reports = factory.folder / "reports"
        self.reports.mkdir(exist_ok=True)
        self.hours = None  # (when no new work starts, when everything stops), for a scheduled run
        self.out_of_time = False
        self.missed = None  # a sentence on the nights the scheduler did not get to run

    def run(self):
        """Exit codes are the factory's. Whatever happens, the run is reported."""
        if self.factory.args.scheduled:
            self.today = agenda.now()
            self.read_hours()  # as last fetched; the run reads them again once it holds the repo and has fetched
            if self.today >= self.hours[1]:
                say(f"It is past {self.said_hours[1]}, so tonight's run is left out")
                return 0
            self.missed = Schedule(self.factory, self.base).tonight()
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
                self.save(f"{identity}.unfinished", RUN_MARK.format(identity) + "\n**Failed:** it was killed before it could report.\n"
                          + (f"\n{self.missed}\n" if self.missed else "")
                          + "".join(f"\n## {name}\n\nCould not be read: the run was killed before it got to this.\n" for name in SECTIONS))
                try:
                    with self.alarm():
                        scratch.check(allow_full=True)
                        capacity.budgets()
                        outcome, why = self.work()
                except KeyboardInterrupt:
                    cross_review.stop_all()
                    if not self.out_of_time:
                        self.report(identity, "Stopped early", "it was interrupted")
                        raise
                    outcome, why = "Stopped early", f"it reached {self.said_hours[1]}; the next run goes on with what was left"
                except scratch.Invalid as error:
                    say(f"  Stopped: {error}")
                    outcome, why = "Failed", error.report
                except Exception as error:  # an unforeseen failure is reported like any other
                    say(f"  Stopped: {error}")
                    outcome, why = "Stopped early" if outage(error) else "Failed", str(error) or type(error).__name__
            needs = self.report(identity, outcome, why)
        if held and outcome == "Finished" and needs is not None:
            return 2 if needs else 0
        return 1

    def read_hours(self):
        try:
            found = agenda.settings(self.factory.root, self.base())
        except Stop:
            found = agenda.TIMES  # the run itself says what is wrong
        self.hours = agenda.at(found["stop_new"], self.today), agenda.at(found["stop"], self.today)
        self.said_hours = found["stop_new"], found["stop"]

    @contextlib.contextmanager
    def alarm(self):
        """Interrupt the work, as a person would, when the time to stop comes."""
        if not self.hours:
            yield
            return
        done, main = threading.Event(), threading.get_ident()

        def watch():
            while not done.wait(POLL):
                if agenda.now() >= self.hours[1]:
                    self.out_of_time = True
                    signal.pthread_kill(main, signal.SIGTERM)
                    return
        watcher = threading.Thread(target=watch, daemon=True)
        watcher.start()
        try:
            yield
        finally:
            done.set()
            watcher.join()

    def too_late(self):
        """How the run ends if nothing new may start any more, or None."""
        if self.hours and agenda.now() >= self.hours[0]:
            return "Stopped early", f"it is past {self.said_hours[0]}, so nothing new was started"
        return None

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
        if late := self.too_late():
            return late
        if git("remote", "get-url", "origin", cwd=factory.root, check=False) is None:
            return "Failed", "there is no GitHub repository to work from"
        git("worktree", "prune", cwd=factory.root)
        git("fetch", "--quiet", "origin", cwd=factory.root, timeout=factory.remote_timeout)
        if self.hours:
            self.read_hours()
            if late := self.too_late():
                return late
        sandbox_check.check = functools.lru_cache(sandbox_check.check)
        agenda.settings(factory.root, self.base())  # a bad setting fails the run before it does anything
        self.last = None  # why the last thing that failed did
        self.failed = set()  # pull requests whose comments could not be acted on this time
        self.merged = set()
        self.passed = {}  # the comments each pull request has had a pass for
        taken, changed = set(), True
        while True:
            if found := self.upkeep():
                if late := self.too_late():
                    return late
                number, request, comments = found
                factory.stopped = None
                code = factory.try_work(number, self.too_late, (request, comments))
                if code is None:
                    changed = True
                    continue
                if comments:
                    self.passed.setdefault(request["url"], set()).update(c["id"] for c in comments)
                else:
                    self.merged.add(request["url"])  # GitHub can take a while to see a conflict is gone
                if code != 1:
                    self.last = None
                else:
                    self.failed.add(request["url"])  # a merge would only meet the same trouble
                    if outcome := self.ends_run(number):
                        return outcome
                changed = True
                continue
            if changed:  # the queue and what there is room for are read again after each issue
                queue, factory.room = self.queue(), self.room()
            if (number := next((n for n in queue if n not in taken), None)) is None:
                return "Finished", ""
            if late := self.too_late():
                return late
            factory.stopped = factory.step = None
            code = factory.try_work(number, self.too_late)
            if code is None:
                changed = True
                continue
            taken.add(number)
            changed = factory.step != "wait"
            if code == 1:
                if outcome := self.ends_run(number):
                    return outcome
            elif changed:  # an issue with nothing to do says nothing about the trouble
                self.last = None

    def ends_run(self, number):
        """After something stopped outside the issue: how the run ends, or None to go on."""
        kind, reason = self.factory.stopped
        if kind == "outage":
            return "Stopped early", f"#{number}: {reason}"
        if kind == "handed over":
            return None
        if reason == self.last:
            return "Failed", f"two in a row stopped for the same reason: {reason}"
        self.last = reason
        return None

    # --- comments on pull requests ------------------------------------------------------

    def built(self):
        """The factory's open pull requests that it knows the issue of, oldest first: (issue number, request)."""
        factory = self.factory
        issues, tracker = {}, self.tracker()
        for path in factory.folder.glob("[0-9]*.json"):
            factory.load(path.stem)
            if url := factory.state.get("url") or factory.draft_url(path.stem, tracker):
                issues[url] = path.stem
        return [(issues[request["url"]], request) for request in self.requests() if request["url"] in issues]

    def conflicting(self):
        """Those to merge the base into, including any whose merge an earlier run did not get to the end of."""
        for _ in range(PATIENCE):  # GitHub works this out only when asked, such as after the base has moved
            built = self.built()
            if all(request.get("mergeable") != "UNKNOWN" for _, request in built):
                break
            time.sleep(POLL)
        found = []
        for number, request in built:
            self.factory.load(number)
            unfinished = self.factory.state.get("merging") == request["url"]
            if (unfinished or request.get("mergeable") == "CONFLICTING") and not self.factory.state.get("rework"):
                found.append((number, request))
        return found

    def commented(self):
        """Each factory pull request with comments to act on: (issue number, request, comments), the longest waiting first."""
        factory = self.factory
        found = []
        for number, request in self.built():
            factory.load(number)
            try:
                tracker = self.tracker()
                comments, _ = said(tracker, request["number"])
            except self.trouble as error:
                if outage(error):
                    raise
                factory.held[request["url"]] = f"its comments could not be read: {error}"
                continue
            batch = factory.state.get("rework")
            comments = batch["comments"] if batch else [c for c in comments if c["id"] not in factory.state.get("handled", [])]
            if comments:
                found.append((number, request, comments))
        return sorted(found, key=lambda row: row[2][0]["at"])

    def upkeep(self):
        """The pull request pass that comes before any issue: (issue number, request, comments), or None.

        Comments come before conflicts, and no comments means a merge. A pull request gets another pass in the same run only for
        comments that the last one did not have.
        """
        held = self.factory.held
        for number, request, comments in self.commented():
            ids = {c["id"] for c in comments}
            if request["url"] not in held and request["url"] not in self.failed and not ids <= self.passed.get(request["url"], set()):
                return number, request, comments
        for number, request in self.conflicting():  # asked again, since a comment pass may have merged one
            if request["url"] not in held and request["url"] not in self.failed | self.merged:
                return number, request, []
        return None

    # --- what there is to do ------------------------------------------------------------

    def base(self):
        name = self.factory.args.base or cross_review.default_branch() or "main"
        remote = f"origin/{name}"
        return remote if git("rev-parse", "--verify", "-q", remote, cwd=self.factory.root, check=False) else name

    def open_issues(self):
        return self.every(1000, "issue", "list", "--state", "open", "--json", "number,body,labels,createdAt,blockedBy,parent")

    def queue(self):
        """What an earlier run left unfinished, in the order it was left, and then the rest in order."""
        found = agenda.ordered(self.factory.candidates(), self.open_issues(), self.factory.name("bug"), self.tracker().repo)
        left = {n: (self.factory.folder / f"{n}.running").stat().st_mtime for n in found if self.factory.worker_status(n) == "stopped"}
        return sorted(found, key=lambda n: (n not in left, left.get(n, 0)))

    def room(self):
        """Count what waits for the user."""
        factory = self.factory
        caps = agenda.settings(factory.root, self.base())
        requests = self.requests()
        urls = {request["url"] for request in requests}
        rows = {row["number"]: {label["name"] for label in row["labels"]} for row in self.open_issues()}
        building, drafts = [], []
        for number, labels in rows.items():
            factory.load(str(number))
            if factory.state.get("building") and factory.state.get("url") not in urls \
                    and factory.name(AGENT) in labels and factory.name(HUMAN) not in labels \
                    and not self.deferred(str(number), urls):
                building.append(number)
            draft = factory.state.get("draft")
            # A draft whose labels GitHub did not take waits all the same.
            if factory.name(APPROVAL) in labels or draft and not draft.get("published"):
                try:
                    factory.look(number)
                    if self.waits_for_approval():
                        drafts.append(number)
                except (Missing, *self.trouble) as error:
                    if outage(error):
                        raise
                    drafts.append(number)  # one that cannot be read may well be waiting
        return agenda.Room(caps, urls, building, drafts)

    def elsewhere(self, number):
        """Who else has the issue now, or None. What they have is not the factory's work waiting for the user."""
        try:
            self.factory.look(number)
            self.factory.check_ownership(None)
        except Busy as error:
            return str(error)
        except (Missing, *self.trouble) as error:
            if outage(error):
                raise
        return None

    def deferred(self, number, urls):
        """Whether an unfinished build holds no place of its own: its pull request is counted, or it is not to be resumed now."""
        factory = self.factory
        if self.elsewhere(number):
            return True
        try:
            factory.look(number)
            return factory.draft_url(number) in urls or bool(factory.unadopted())
        except (Missing, *self.trouble) as error:
            if outage(error):
                raise
            return False

    def every(self, limit, *args):
        """All that `gh` lists, however many there are."""
        while True:
            rows = json.loads(self.tracker().gh(*args, "--limit", str(limit)))
            if len(rows) < limit:
                return rows
            limit *= 2

    def requests(self):
        """The factory's own open pull requests, oldest first."""
        tracker = self.tracker()
        found = self.every(200, "pr", "list", "--state", "open", "--author", "@me", "--json",
                           "number,title,url,body,author,additions,deletions,isDraft,baseRefName,mergeable,headRefOid")
        return [request for request in sorted(found, key=lambda r: r["number"])
                if PR_MARK in request["body"] and login(request["author"]) == tracker.approver]

    # --- the report -----------------------------------------------------------------

    def report(self, identity, outcome, why):
        """Save it, then post every saved one. Returns whether something needs a person, or None if it could not be posted."""
        self.factory.reading = True
        text, needs = self.write(identity, outcome, why)
        self.factory.reading = False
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
        coming = set()
        self.factory.room = None
        try:
            sections["Next"], coming = self.coming()
        except (Stop, *self.trouble):
            sections["Next"] = [UNREAD]
        try:
            sections["Rest"] = self.rest(answered | covered | coming)
        except self.trouble:
            sections["Rest"] = [UNREAD]
        first = f"**{outcome}:** {why}" if why else f"**{outcome}.**"
        head = [RUN_MARK.format(identity), first, "", *([self.missed, ""] if self.missed else [])]
        room, left = MAX_REPORT - len("\n".join(head)), len(SECTIONS)
        # The shortest first, so that what it does not use goes to the longer ones.
        for name in sorted(SECTIONS, key=lambda n: len("\n".join(sections[n]))):
            sections[name] = fitting(sections[name] or ["Nothing."], room // left)
            room, left = room - len("\n".join(sections[name])), left - 1
        for name in SECTIONS:
            head += [f"## {name}", "", *sections[name], ""]
        return "\n".join(head), needs

    def review(self):
        """A line or more for each of the factory's pull requests, and the numbers of the issues they close."""
        lines, covered = [], set()
        commented = self.commented()
        waiting = {request["url"]: len(comments) for _, request, comments in commented}
        refused = {request["url"]: self.refusal(number, request) for number, request in
                   [(n, r) for n, r, _ in commented] + [(n, r) for n, r in self.conflicting()]}
        for request in self.requests():
            body = request["body"].replace("\r\n", "\n")
            closed = [int(n) for n in re.findall(r"\bCloses #(\d+)", body)]
            covered.update(closed)
            tickets = ", ".join(f"#{n}" for n in dict.fromkeys(closed))
            taken = "" if request["isDraft"] else ", no longer a draft"
            lines.append(f"- {request['url']} {plain(request['title'])}: {request['additions'] + request['deletions']} changed lines"
                         + (f", {tickets}" if tickets else "") + taken)
            if held := self.factory.held.get(request["url"]) or refused.get(request["url"]):
                lines.append(f"  Not touched: {plain(self.public(held))}")
            elif request.get("mergeable") == "CONFLICTING":
                lines.append("  Conflicts with its base")
            elif request["url"] in waiting:
                lines.append(f"  {waiting[request['url']]} comment(s) not acted on yet")
            check = re.search(r"^## Needs you\n+(.*?)(?=^## |<!-- ralph:end|\Z)", body, re.M | re.S)
            if check and check[1].strip() != "Nothing.":
                lines += [f"  {line}" for line in check[1].strip().splitlines()]
            lines += [f"  Not covered: {line.lstrip('- ')}" for line in body.splitlines() if re.search(UNCOVERED, line)]
            if self.moved(request, closed):
                lines.append("  It has commits pushed since the factory last wrote its description, so that says nothing about them")
        return lines, covered

    def refusal(self, number, request):
        """Why nothing may be done to this pull request, or None."""
        if held := self.factory.held.get(request["url"]):
            return held
        try:
            self.factory.look(number)
            return self.factory.no_rework(request)
        except (Missing, *self.trouble) as error:
            return str(error)

    def moved(self, request, closed):
        """Whether the head is no longer the one the factory finished."""
        for number in closed:
            path = self.factory.folder.parent / "dev-ralph" / str(number) / "state.json"
            with contextlib.suppress(OSError, ValueError, AttributeError):
                saved = json.loads(path.read_text())
                if saved.get("pull_request") == request["url"]:
                    head = saved.get("finish", {}).get("head")
                    return bool(head and request.get("headRefOid") and request["headRefOid"] != head)
        return False

    def coming(self):
        """What the next run would take, in order, if nothing is reviewed in between, and those numbers.

        Leaves `factory.room` as full as that would make it, so that what is left says why.
        """
        factory = self.factory
        queue, room = self.queue(), self.room()
        factory.room = room
        lines, numbers = [], set()
        lines += [f"- {request['url']}: act on {len(comments)} comment(s)" for number, request, comments in self.commented()
                  if not self.refusal(number, request)]
        lines += [f"- {request['url']}: merge the base into it" for number, request in self.conflicting() if not self.refusal(number, request)]
        for number in queue:
            if number in factory.busy:
                continue  # Rest says who has it
            try:
                factory.look(number)
                step, _ = factory.next_step()
                split = step == "build" and factory.to_split(factory.approved(AGENT))
            except (Missing, Withdrawn, Untrusted, *self.trouble):
                continue  # Rest says what is wrong with it
            if step not in ("draft", "publish", "build"):
                continue
            new = split or step == "draft" and not factory.state.get("draft")
            will = {"draft": "draft a spec" if new else "revise the draft", "publish": "publish the approved draft", "build": "build"}[step]
            if split:
                will = "draft a spec, since it is too big to build as one"
            if new:
                room.drafts.add(int(number))
            elif step != "draft":
                url = factory.state.get("url") or factory.draft_url(number)
                if room.build_held(int(number), url):
                    will += ", and leave the build until there is room"
                elif url not in room.requests:
                    room.building.add(int(number))
            if paused := (factory.state.get("paused") or {}).get("reason"):
                will += f". It stopped last time: {plain(self.public(paused))}"
            lines.append(f"- #{number} {plain(factory.issue['title'])}: {will}")
            numbers.add(int(number))
        return lines, numbers

    def answer(self):
        """Drafts waiting for approval and issues handed over. Returns their numbers too."""
        factory, numbers, lines = self.factory, set(), []
        for label in (APPROVAL, HUMAN):
            rows = self.every(500, "issue", "list", "--state", "open", "--label", factory.name(label), "--json", "number")
            for number in sorted({row["number"] for row in rows} - numbers):
                try:
                    factory.look(number)
                    title = f"- #{number} {plain(factory.issue['title'])}"
                    if label == HUMAN:
                        if not (said := self.question()):
                            continue  # a person labelled it, so nobody is waiting for an answer
                        lines.append(f"{title}: {said}")
                    elif self.waits_for_approval():
                        lines += self.draft_lines(number)
                    else:
                        continue
                except (Missing, *self.trouble) as error:
                    lines.append(f"- #{number}: could not be read. {plain(self.public(str(error)))[:300]}")
                numbers.add(number)
        for row in self.open_issues():
            number = row["number"]
            factory.load(str(number))
            draft = factory.state.get("draft")
            if number in numbers or not draft or draft.get("published") or factory.name(HUMAN) in {l["name"] for l in row["labels"]}:
                continue
            try:
                factory.look(number)
                if self.waits_for_approval():
                    lines += self.draft_lines(number)
                    numbers.add(number)
            except (Missing, *self.trouble) as error:
                lines.append(f"- #{number}: could not be read. {plain(self.public(str(error)))[:300]}")
                numbers.add(number)
        urls = {request["url"] for request in self.requests()}
        for path in sorted(factory.folder.glob("[0-9]*.json")):
            factory.load(path.stem)
            for asked in factory.state.get("asked", []):
                if asked["url"] in urls:
                    lines.append(f"- {asked['url']}: {plain(asked['question'])}")
        return numbers, lines

    def draft_lines(self, number):
        factory = self.factory
        return [f"- #{number} {plain(factory.issue['title'])}: a draft spec waits for your approval",
                *(f"  - {plain(q['question'])} Recommended: {plain(q['recommendation'])}" for q in factory.state["draft"].get("questions", []))]

    def waits_for_approval(self):
        """A posted draft with no newer approval."""
        draft = self.factory.state.get("draft") or {}
        if draft.get("published"):
            return False
        if "posted" not in draft:
            sent = f"{MARK}\n{draft.get('pending')}"
            return "comment" in draft or any(c["body"].replace("\r\n", "\n") == sent for c in self.factory.issue["comments"]["nodes"])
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
        rows = self.open_issues()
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
                    taken = factory.busy.get(str(row["number"]))
                    if not taken and factory.name(AGENT) in labels:  # which says more than, say, that a cap is full
                        taken = self.elsewhere(str(row["number"]))
                    why = taken or why
                    lines.append(f"- #{row['number']} {plain(factory.issue['title'])}: {plain(self.public(why))}")
                except (Missing, *self.trouble) as error:
                    lines.append(f"- #{row['number']}: could not be read. {plain(self.public(str(error)))[:300]}")
        return lines + ([f"- {unlabelled} with no label that asks for work"] if unlabelled else [])

    def tracker(self):
        """One that knows the repository, without reading any issue."""
        if not getattr(self, "_tracker", None):
            tracker = Approved(self.factory.root, "1")
            tracker.identify()
            self._tracker = tracker
        return self._tracker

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
        found = self.every(1000, "issue", "list", "--state", "open", "--json", "number,body,author")
        # Anyone can write the mark, so it counts only from someone who can write to the repo.
        if numbers := [row["number"] for row in found if REPORT_MARK in row["body"] and tracker.can_write(login(row["author"]))]:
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
