"""Upkeep of the factory's open pull requests: answering review comments, and merging the base in when they conflict."""
import contextlib
import hashlib
import json

import cross_review
from approval import AGENT, Untrusted, Withdrawn, login, visible
from build import PROMPTS, TEXT, checkout, choice, many, shape
from ralph import HandOver, git, plain, say
from tracker import HUMAN

OWN = "<!-- dev-factory:"  # how everything the factory writes on a pull request begins
REPLY_MARK = OWN + "reply {} -->"
TRIAGE = shape(comments=many(shape(id=TEXT, action=choice("change", "answer", "question"), reply=TEXT)), answered=many(TEXT))
QUERY = """query($owner: String!, $name: String!, $number: Int!, $c: String, $r: String, $t: String) {
  repository(owner: $owner, name: $name) { pullRequest(number: $number) {
    comments(first: 100, after: $c) { pageInfo { hasNextPage endCursor } nodes { databaseId body createdAt author { login __typename } } }
    reviews(first: 100, after: $r) { pageInfo { hasNextPage endCursor } nodes { databaseId body state createdAt author { login __typename } } }
    reviewThreads(first: 100, after: $t) { pageInfo { hasNextPage endCursor } nodes { id isResolved path line
      comments(first: 100) { pageInfo { hasNextPage endCursor } nodes { databaseId body state createdAt author { login __typename } } } } } } } }"""


MORE = """query($id: ID!, $after: String) { node(id: $id) { ... on PullRequestReviewThread {
  comments(first: 100, after: $after) { pageInfo { hasNextPage endCursor } nodes { databaseId body state createdAt author { login __typename } } } } } }"""


def rest_of(tracker, thread):
    """Read a thread of more than 100 comments to its end."""
    inside = thread["comments"]
    while inside["pageInfo"]["hasNextPage"]:
        page = json.loads(tracker.gh("api", "graphql", "-F", f"id={thread['id']}", "-f", f"after={inside['pageInfo']['endCursor']}",
                                     "-f", f"query={MORE}"))["data"]["node"]["comments"]
        inside = {"pageInfo": page["pageInfo"], "nodes": inside["nodes"] + page["nodes"]}
    thread["comments"] = inside


def pages(tracker, number):
    """Everything on the pull request: its comments, reviews and review threads, each read to the end."""
    found = {"comments": {}, "reviews": {}, "reviewThreads": {}}
    cursors = {}
    while True:
        data = json.loads(tracker.gh("api", "graphql", "-F", "owner={owner}", "-F", "name={repo}", "-F", f"number={number}",
                                     *(part for name, at in cursors.items() for part in ("-f", f"{name}={at}")),
                                     "-f", f"query={QUERY}"))["data"]["repository"]["pullRequest"]
        more = False
        for (name, nodes), cursor in zip(found.items(), ("c", "r", "t")):
            page = data[name]
            for node in page["nodes"]:
                nodes[node["databaseId"] if "databaseId" in node else node["comments"]["nodes"][0]["databaseId"]] = node
            if page["pageInfo"]["hasNextPage"]:
                cursors[cursor], more = page["pageInfo"]["endCursor"], True
        if not more:
            return [list(nodes.values()) for nodes in found.values()]


def said(tracker, number):
    """What people with write access wrote on a pull request, oldest first, and everything the factory wrote there."""
    comments, reviews, threads = pages(tracker, number)
    for thread in threads:
        rest_of(tracker, thread)
    for thread in threads:  # a review not yet submitted is shown to its author, whose login this is
        thread["comments"]["nodes"] = [c for c in thread["comments"]["nodes"] if c["state"] != "PENDING"]
    threads = [thread for thread in threads if thread["comments"]["nodes"]]
    rows = [(f"c{c['databaseId']}", c, "", None) for c in comments]
    rows += [(f"r{c['databaseId']}", c, "", None) for c in reviews if c["state"] != "PENDING"]
    for thread in threads:
        inside = thread["comments"]
        where = f"{thread['path']}:{thread['line']}" if thread["line"] else thread["path"]
        rows += [(f"t{c['databaseId']}", c, where, inside["nodes"][0]["databaseId"]) for c in inside["nodes"]]
    resolved = {f"t{c['databaseId']}" for thread in threads if thread["isResolved"] for c in thread["comments"]["nodes"]}
    found, ours = [], []
    for key, comment, where, reply_to in rows:
        body, author = comment["body"].strip(), comment["author"]
        # Only the factory's own login can speak for it: anyone can write its mark.
        if body.startswith(OWN) and login(author) == tracker.approver:
            ours.append(body)
        elif body and key not in resolved and author and author["__typename"] != "Bot" and tracker.can_write(login(author)):
            found.append({"id": key, "body": visible(body), "by": login(author), "at": comment["createdAt"],
                          "where": where, "reply_to": reply_to})
    return sorted(found, key=lambda c: c["at"]), ours


def fingerprint(text):
    return hashlib.sha256(text.encode()).hexdigest()


class Rework:
    """The part of the factory that reworks a pull request. It uses the factory's issue, state and builder."""

    def no_rework(self, request):
        """Why nothing may be pushed to this pull request or said on it, or None. Call after `look`."""
        if self.issue["state"] != "OPEN":
            return "its issue is closed"
        if HUMAN in self.issue["labels"]:
            return "its issue waits for you"
        try:
            self.approved(AGENT)
        except (Untrusted, Withdrawn) as error:
            return str(error)
        if not request["isDraft"]:
            return "it is no longer a draft, so it is yours"
        base = self.args.base
        if base and request["baseRefName"] != base.removeprefix("origin/"):
            return f"it goes into {request['baseRefName']}, not {base}"
        return None

    @contextlib.contextmanager
    def upkeep(self, request):
        """Ralph on this pull request's branch, or None if it is not the factory's to change; `held` then says why."""
        ralph = self.ralph()
        with ralph.alone():
            try:
                ralph.holds_spec = True
                ralph.prepare()
                why = self.taken_over(ralph, request)
            except HandOver as error:  # what was built is no longer what is approved
                why = str(error).splitlines()[0]
            if why:
                self.held[request["url"]] = why
            yield None if why else ralph

    def merge(self, request):
        """Merge the base into a pull request that conflicts with it, check it, and push. Nothing is forced."""
        with self.upkeep(request) as ralph:
            if not ralph:
                return 0
            unfinished = self.state.get("merging") == request["url"]
            self.state["merging"] = request["url"]  # until it is pushed and CI has answered
            self.save()
            try:
                self.finish_leftover(ralph, request["url"], None)
                if not unfinished:
                    ralph.state["finish"]["ciRounds"] = 0
                if ralph.update() == "stuck":
                    raise HandOver(f"{request['url']} conflicts with its base, and that could not be settled. "
                                   f"{ralph.state['finish']['stuck']['why']}")
            except HandOver:
                self.state["merging"] = None
                self.save()
                raise
            broken = None
            if unfinished or ralph.head() != git("rev-parse", f"origin/{ralph.branch}", cwd=ralph.work):
                broken = self.push_and_follow(ralph)
            self.state["merging"] = None
            self.save()
            if broken:
                raise HandOver(f"The base was merged into {request['url']}, but CI is {broken}.")
        return 0

    def rework(self, request, comments):
        """One pass over the comments. Interrupted, it goes on where it was, and repeats no push and no reply."""
        with self.upkeep(request) as ralph:
            if not ralph:
                return 0
            batch = self.state.get("rework")
            if batch and batch["url"] == request["url"]:
                self.drop_withdrawn(ralph, request, batch)
                if not batch["comments"]:
                    self.state["rework"] = None
                    self.save()
                    return 0
            if not batch or batch["url"] != request["url"]:
                batch = {"url": request["url"], "number": self.state.get("batches", 0) + 1, "comments": comments}
            self.state["rework"] = batch
            self.save()
            try:
                self.finish_leftover(ralph, batch["url"], self.fix_title(batch))
                if "triage" not in batch:
                    batch["triage"], batch["answered"] = self.triage(request, batch["comments"])
                    self.save()
                while True:  # it ends, because each new round has fewer comments
                    self.change_code(ralph, batch)
                    count = len(batch["comments"])
                    self.drop_withdrawn(ralph, request, batch)  # the builder takes long enough for one to be resolved
                    if len(batch["comments"]) == count:
                        break
            except HandOver:
                self.state["rework"] = None  # nothing was pushed, so the next pass starts over with all there is to read
                self.save()
                raise
            if not batch["comments"]:
                self.state["rework"] = None
                self.save()
                return 0
            broken = self.publish_rework(ralph, batch)
            if why := self.lost(ralph, request):  # triage and the builder take long enough for the user to step in
                self.held[request["url"]] = why
                say(f"  Not answered: {why}")
                return 0
            self.reply(request, batch)
        self.close_batch(request, batch)
        if broken:
            raise HandOver(f"The review comments on {request['url']} were acted on, pushed and answered, but CI is {broken}.")
        return 2 if self.state["asked"] else 0

    def lost(self, ralph, request):
        """Why nothing may be said on the pull request any more, asked of GitHub now, or None."""
        self.issue = self.tracker.fetch(self.number)
        now = json.loads(self.gh("pr", "view", request["url"], "--json", "state,isDraft,baseRefName"))
        if now["state"] != "OPEN":
            return "it is no longer open"
        if why := self.no_rework({**request, **now}):
            return why
        try:
            ralph.confirm_approval()  # the labels, the spec and every built ticket, as before a push
        except (HandOver, Untrusted, Withdrawn) as error:
            return str(error).splitlines()[0]
        ralph.fetch(ralph.branch, check=True)
        if git("merge-base", "--is-ancestor", f"origin/{ralph.branch}", "HEAD", cwd=ralph.work, check=False) is None:
            return "it has commits that the factory did not make"
        return None

    def drop_withdrawn(self, ralph, request, batch):
        """Comments resolved, deleted or no longer trusted since an interrupted pass read them are not acted on."""
        after = batch.get("after")
        if after and after != batch["before"] and git(
                "merge-base", "--is-ancestor", after, f"origin/{ralph.branch}", cwd=ralph.work, check=False) is not None:
            return  # it is on GitHub already, so what is left is to say so
        there = {c["id"] for c in said(self.tracker, request["number"])[0]}
        kept = [c for c in batch["comments"] if c["id"] in there]
        if len(kept) == len(batch["comments"]):
            return
        batch["comments"] = kept
        current = ralph.state["current"]
        if current and current["item"]["title"] == self.fix_title(batch):  # it was working from all of them
            ralph.set_aside(current["item"]["id"])
            ralph.close_current()
        if "before" in batch and ralph.head() != batch["before"]:  # not pushed: keep it aside, and do what is left anew
            branch = stem = f"ralph-unfinished/review-{self.number}-{batch['number']}"
            count = 1
            while git("rev-parse", "--verify", "-q", f"refs/heads/{branch}", cwd=ralph.work, check=False):
                count += 1
                branch = f"{stem}-{count}"
            git("branch", branch, "HEAD", cwd=ralph.work)
            git("reset", "-q", "--hard", batch["before"], cwd=ralph.work)
            ralph.state["finish"] = batch["finish"]
            ralph.save()
        for key in ("settled", "after", "before", "finish"):
            batch.pop(key, None)
        self.save()

    def close_batch(self, request, batch):
        new = [{"url": request["url"], "id": c["id"], "question": batch["triage"][c["id"]]["reply"]}
               for c in batch["comments"] if batch["triage"][c["id"]]["action"] == "question"]
        self.state["asked"] = [a for a in self.state.get("asked", []) if a["id"] not in batch["answered"]] + new
        self.state["handled"] = self.state.get("handled", []) + [c["id"] for c in batch["comments"]]
        self.state["batches"] = batch["number"]
        self.state["rework"] = None
        self.save()

    def taken_over(self, ralph, request):
        """Why this is no longer the factory's to change, or None. Ralph's own unpushed commits do not count."""
        if request["baseRefName"] != ralph.base.removeprefix("origin/"):
            return f"it goes into {request['baseRefName']}, so it is yours"
        ralph.fetch(ralph.branch, check=True)  # a failure here is trouble, not someone taking over
        if git("merge-base", "--is-ancestor", f"origin/{ralph.branch}", "HEAD", cwd=ralph.work, check=False) is None or ralph.commits()[1]:
            return "it has commits that the factory did not make"
        if ralph.state.get("spec_text") not in (None, fingerprint(ralph.spec)):
            return "the spec was changed after it was built; put the change in a new issue"
        current = ralph.state["current"]
        if not ralph.state["finish"].get("head") or current and not current.get("item"):
            return "its build is not finished"
        return None

    def finish_leftover(self, ralph, url, own):
        """A fix that an earlier run left unfinished, such as one for CI, comes first, unless it is the one titled `own`."""
        current = ralph.state["current"]
        if current and current["item"]["title"] != own:
            _, reason = ralph.do_fix(current["item"])
            if reason:
                raise HandOver(f"An unfinished fix on {url} could not be completed. {reason}")

    @staticmethod
    def fix_title(batch):
        return f"Address review comments, batch {batch['number']}"

    def triage(self, request, comments):
        """What each comment asks for, decided by a fresh read-only agent, and which earlier questions they answer."""
        def show(rows):
            return "\n\n---\n\n".join(f"Id: {c['id']}\nBy: {c['by']}" + (f"\nOn: {c['where']}" if c["where"] else "") + f"\n\n{c['body']}"
                                      for c in rows)
        ralph = self.builder
        work = ralph.spec + "".join(f"\n\n## {t['title']}\n\n{t['body']}" for t in ralph.tickets)
        earlier, ours = said(self.tracker, request["number"])
        prompt = (PROMPTS / "triage.md").read_text() + cross_review.fenced("The approved work", work)
        earlier = [c for c in earlier if c["id"] in self.state.get("handled", [])]
        if earlier:
            prompt += cross_review.fenced("Earlier comments, already dealt with", show(earlier))
            prompt += cross_review.fenced("What the factory wrote back", "\n\n---\n\n".join(ours))
        if asked := [a for a in self.state.get("asked", []) if a["url"] == request["url"]]:
            prompt += cross_review.fenced("Questions still open", "\n".join(f"{a['id']}: {a['question']}" for a in asked))
        prompt += cross_review.fenced("The comments", show(comments))
        ids = sorted(c["id"] for c in comments)
        with checkout(self.root, git("rev-parse", "HEAD", cwd=ralph.work)) as copy:
            answer, _ = self.ask(prompt, TRIAGE, copy, lambda a: sorted(c["id"] for c in a["comments"]) == ids)
        return {c["id"]: {"action": c["action"], "reply": c["reply"].strip()} for c in answer["comments"]}, answer["answered"]

    def change_code(self, ralph, batch):
        wanted = [c for c in batch["comments"] if batch["triage"][c["id"]]["action"] == "change"]
        if not wanted or "settled" in batch:
            return
        current = ralph.state["current"]
        before = batch.setdefault("before", ralph.head())
        batch.setdefault("finish", json.loads(json.dumps(ralph.state["finish"])))  # to go back to, if the change is dropped
        self.save()
        ralph.state["finish"]["ciRounds"] = 0  # each batch has its own attempts
        if current:  # this batch's own fix, interrupted
            settled, reason = ralph.do_fix(current["item"])
        else:
            findings = [{"id": c["id"], "severity": "should-fix", "location": c["where"] or "pull request", "problem": c["body"],
                         "consequence": "A reviewer of the pull request asked for this.", "evidence": batch["triage"][c["id"]]["reply"],
                         "state": "open", "note": ""} for c in wanted]
            settled, reason = ralph.fix(self.fix_title(batch), findings=findings)
        if reason:
            raise HandOver(f"The review comments on {batch['url']} could not be acted on. {reason}")
        if ralph.head() == before and any(f["state"] == "fixed" for f in settled.values()):
            raise HandOver(f"The review comments on {batch['url']} ask for a change, and the builder changed nothing.")
        batch["settled"] = {key: [f["state"], f["note"]] for key, f in settled.items()}
        batch["after"] = ralph.head()
        self.save()

    def publish_rework(self, ralph, batch):
        """Push what was changed and bring the description and CI up to date. Returns how CI is broken, or None."""
        if batch.get("after") in (None, batch.get("before")):
            return None
        ralph.state["reworked"] = batch["number"]
        return self.push_and_follow(ralph)

    def push_and_follow(self, ralph):
        """Push, bring the description and CI up to date, and return how CI is broken, or None."""
        tickets = ralph.tracker.tickets()
        waiting = ralph.sort_out(tickets)[1]
        number = ralph.publish(tickets, waiting)
        ralph.follow_ci(number)
        ralph.state["finish"]["head"] = ralph.head()
        ralph.publish(tickets, waiting)  # now with the CI result
        ci = str(ralph.state["finish"].get("ci", ""))
        return ci if ci.startswith("failed") or "conflicts" in ci else None

    def reply(self, request, batch):
        """One answer to each comment, unless GitHub already has it."""
        current, there = said(self.tracker, request["number"])
        still = {c["id"] for c in current}
        for comment in batch["comments"]:
            mark = REPLY_MARK.format(comment["id"])
            # One that was deleted or resolved meanwhile cannot, or need not, be answered.
            if comment["id"] not in still or any(text.startswith(mark) for text in there):
                continue
            found = batch["triage"][comment["id"]]
            state, note = batch.get("settled", {}).get(comment["id"], (None, ""))
            changed = batch.get("after", "")[:9]
            if found["action"] != "change":
                text = found["reply"]
            elif state in ("rejected", "escalated"):
                text = f"Not changed. {note}"
            elif state == "fixed":
                text = f"Changed in {changed}. {found['reply']}"
            else:
                text = f"Changed in {changed}, but a reviewer still has doubts, so please check it. {found['reply']}"
            if comment["reply_to"]:
                self.gh("api", f"repos/{self.tracker.repo}/pulls/{request['number']}/comments/{comment['reply_to']}/replies",
                        "-F", "body=@-", text=f"{mark}\n{plain(text)}")
            else:
                quoted = "> " + " ".join(comment["body"].split())[:200]
                self.gh("pr", "comment", str(request["number"]), "--body-file", "-", text=f"{mark}\n{plain(quoted)}\n\n{plain(text)}")
        say(f"  Answered {len(batch['comments'])} comment(s) on {request['url']}")
