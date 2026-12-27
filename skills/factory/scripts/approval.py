"""Reads issues from GitHub only as far as a person approved them.

An issue counts when the approver put the label on it and nobody else has edited it since. The text and
its history come in one answer from GitHub, so nothing can change between the check and the use.
"""
import json
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "ralph/scripts"))
import ralph  # noqa: E402,F401  (it adds the folder the next one is in)
import containment  # noqa: E402
from tracker import GitHub, TrackerError  # noqa: E402

SPEC, APPROVAL, AGENT = "ready-for-spec", "needs-approval", "ready-for-agent"
MARK = "<!-- dev:factory -->"  # in each of the factory's own comments, which are written with the user's login
ORIGINAL = "<!-- dev:factory:original -->"  # what follows is the request the spec replaced
WHOSE = """query($owner: String!, $name: String!) {
  viewer { login } repository(owner: $owner, name: $name) { nameWithOwner owner { __typename login } } }"""

QUERY = """query($owner: String!, $name: String!, $number: Int!, $before: String) {
  viewer { login }
  repository(owner: $owner, name: $name) { nameWithOwner owner { __typename login } issue(number: $number) {
    number title body url state createdAt author { login } parent { number }
    labels(first: 100) { nodes { name } }
    reopens: timelineItems(last: 1, itemTypes: [REOPENED_EVENT]) { nodes { ... on ReopenedEvent { createdAt } } }
    closedByPullRequestsReferences(first: 100, includeClosedPrs: true) { totalCount nodes { number state url isDraft baseRefName headRefName mergeCommit { oid } mergedAt headRefOid } }
    subIssues(first: 100) { totalCount nodes { number url state
      reopens: timelineItems(last: 1, itemTypes: [REOPENED_EVENT]) { nodes { ... on ReopenedEvent { createdAt } } }
      closedByPullRequestsReferences(first: 100, includeClosedPrs: true) { totalCount nodes { number state url isDraft baseRefName headRefName mergeCommit { oid } mergedAt headRefOid } }
    } }
    blockedBy(first: 100) { totalCount nodes { number url state } }
    userContentEdits(first: 100) { nodes { editedAt editor { login } } }
    comments(last: 100, before: $before) { pageInfo { hasPreviousPage startCursor } nodes { databaseId body createdAt lastEditedAt author { login } } }
    timelineItems(last: 100, itemTypes: [LABELED_EVENT, RENAMED_TITLE_EVENT, SUB_ISSUE_ADDED_EVENT, SUB_ISSUE_REMOVED_EVENT]) { nodes {
      __typename
      ... on LabeledEvent { createdAt actor { login } label { name } }
      ... on RenamedTitleEvent { createdAt actor { login } }
      ... on SubIssueAddedEvent { createdAt actor { login } subIssue { number } }
      ... on SubIssueRemovedEvent { createdAt actor { login } } } } } } }"""


class Untrusted(TrackerError):
    """Someone other than the approver had a hand in it. A person has to look."""


class Missing(TrackerError):
    """There is no issue with this number."""


class Withdrawn(TrackerError):
    """The approval is gone, or never was the approver's."""


def visible(text):
    """Text as a person sees it on GitHub. They approved that, and not what an author hid from them in it."""
    keep = r"^(?P<fence>```+|~~~+).*?^(?P=fence)|`[^`\n]+`"
    hidden = r"<!--.*?(?:-->|\Z)|^[ \t]*\[[^\]\n]*\]:[ \t]*(?:#|<>)[^\n]*$"
    text = re.sub(rf"(?P<keep>{keep})|{hidden}", lambda m: m.group("keep") or "", text, flags=re.S | re.M)
    return re.sub("[\u200b-\u200f\u202a-\u202e\u2060-\u2064\U000e0000-\U000e007f]", "", text).strip()


def login(person):
    return person["login"] if person else "a deleted account"


class Approved(GitHub):
    """Ralph's tracker, for an issue approved with `label`."""

    def __init__(self, root, number, label=AGENT):
        super().__init__(root, number)
        self.label, self.writers = label, {}

    def query(self, number, before=None):
        return json.loads(self.gh("api", "graphql", "-F", "owner={owner}", "-F", "name={repo}", "-F", f"number={number}",
                                  *(["-f", f"before={before}"] if before else []), "-f", f"query={QUERY}"))["data"]

    def fetch(self, number):
        try:
            answer = self.query(number)
        except TrackerError as error:
            if "Could not resolve to an Issue" in str(error):
                raise Missing(f"there is no issue #{number} here; it may be a pull request")
            raise
        raw = answer["repository"]["issue"]
        self.identify(answer)
        page = raw["comments"]
        while page["pageInfo"]["hasPreviousPage"]:  # all of them, because an old one may hold a decision
            page = self.query(number, page["pageInfo"]["startCursor"])["repository"]["issue"]["comments"]
            raw["comments"]["nodes"] = page["nodes"] + raw["comments"]["nodes"]
        raw["labels"] = [self.known(label["name"]) for label in raw["labels"]["nodes"]]
        return raw

    def identify(self, answer=None):
        """Which repository this is and whose word counts in it. Asks, unless an issue's answer already says."""
        answer = answer or json.loads(self.gh("api", "graphql", "-F", "owner={owner}", "-F", "name={repo}", "-f", f"query={WHOSE}"))["data"]
        repo = answer["repository"]
        # An organization cannot label anything itself, so there it is whoever runs the factory.
        self.approver = repo["owner"]["login"] if repo["owner"]["__typename"] == "User" else answer["viewer"]["login"]
        if answer["viewer"]["login"] != self.approver:  # or its own edits could not be told from someone else's
            raise TrackerError(f"only {self.approver}, who owns this repo, can run the factory in it")
        self.repo = repo["nameWithOwner"]

    def ownership(self, number):
        return self.fetch(number)


    def approved_at(self, raw):
        events = [e for e in raw["timelineItems"]["nodes"] if e["__typename"] == "LabeledEvent"
                  and self.known(e["label"]["name"]) == self.label]
        if self.label not in raw["labels"]:
            raise Withdrawn(f"#{raw['number']} is not labelled `{self.label}`")
        if not events or login(events[-1]["actor"]) != self.approver:
            who = login(events[-1]["actor"]) if events else "someone"
            raise Withdrawn(f"#{raw['number']} was labelled `{self.label}` by {who}, and only {self.approver} can approve work")
        return events[-1]["createdAt"]

    def unchanged(self, raw, since):
        """Stop if anyone else changed the title, the text or the list of tickets after the approval."""
        for nodes, field in ((raw["userContentEdits"]["nodes"], "editedAt"), (raw["timelineItems"]["nodes"], "createdAt")):
            if len(nodes) >= 100 and min(n[field] for n in nodes) >= since:  # GitHub gives the last 100, so there may be more
                raise Untrusted(f"#{raw['number']} was changed so often after it was approved that not every change can be checked. Read it, "
                                f"then remove the `{self.names.get(self.label, self.label)}` label and add it again")
        events = [(e["editedAt"], login(e["editor"]), "edited") for e in raw["userContentEdits"]["nodes"]]
        what = {"RenamedTitleEvent": "renamed", "SubIssueAddedEvent": "added a ticket to", "SubIssueRemovedEvent": "removed a ticket from"}
        events += [(e["createdAt"], login(e["actor"]), what[e["__typename"]])
                   for e in raw["timelineItems"]["nodes"] if e["__typename"] != "LabeledEvent"]
        events.append((raw["createdAt"], login(raw["author"]), "opened"))
        for when, who, what in sorted(events):
            if when >= since and who != self.approver:
                raise Untrusted(f"{who} {what} #{raw['number']} after it was approved. Read it. If it is still what you want, "
                                f"remove the `{self.names.get(self.label, self.label)}` label and add it again")

    def can_write(self, who):
        """The answer decides whose words an agent acts on, so it is asked, not taken from the comment."""
        if who not in self.writers:
            found = ""
            if re.fullmatch(r"[A-Za-z0-9-]+", who):
                try:
                    found = self.gh("api", f"repos/{self.repo}/collaborators/{who}/permission", "-q", ".permission")
                except TrackerError as error:
                    if "404" not in str(error):  # GitHub not answering is not the same as a no
                        raise
            self.writers[who] = found.strip() in ("admin", "maintain", "write")
        return self.writers[who]

    @staticmethod
    def heard(raw):
        """Which comments there are now, and in which version."""
        return {str(c["databaseId"]): c["lastEditedAt"] or c["createdAt"] for c in raw["comments"]["nodes"]}

    def said(self, raw, heard=()):
        """Comments by people with write access that are not in `heard`, without the factory's own."""
        now, heard = self.heard(raw), dict(heard)
        return [c for c in raw["comments"]["nodes"] if MARK not in c["body"] and heard.get(str(c["databaseId"])) != now[str(c["databaseId"])]
                and self.can_write(login(c["author"]))]

    def draft(self, number):
        """What the factory noted down about its draft for this issue."""
        path = containment.git_folder(self.root) / f"dev-factory/{number}.json"
        return (json.loads(path.read_text()).get("draft") or {}) if path.exists() else {}

    def plain_issue(self, raw):
        for what in ("subIssues", "blockedBy"):
            self.linked(raw[what], f"#{raw['number']}")
        # The invisible characters include those the factory uses to keep names and numbers from becoming links.
        # The marker alone proves nothing, since anyone can write it.
        body = raw["body"].split(ORIGINAL, 1)[0] if self.draft(raw["number"]).get("described") else raw["body"]
        return {"id": str(raw["number"]), "title": visible(raw["title"]), "body": visible(body),
                "closed": raw["state"] == "CLOSED", "labels": raw["labels"],
                "blockers": [{"id": str(b["number"]) if self.here(b, raw) else b["url"], "closed": b["state"] == "CLOSED"}
                             for b in raw["blockedBy"]["nodes"]],
                "comments": [visible(c["body"]) for c in self.said(raw)]}

    # --- what ralph asks for ---

    def spec(self):
        raw = self.fetch(self.id)
        self.unchanged(raw, self.approved_at(raw))
        return self.plain_issue(raw)

    def tickets(self):
        """The issue's tickets, or the issue itself if it has none."""
        raw = self.fetch(self.id)
        since = self.approved_at(raw)
        self.unchanged(raw, since)
        nodes, ours = self.linked(raw["subIssues"], f"#{self.id}"), self.draft(self.id).get("made", {}).values()
        late = {e["subIssue"]["number"] for e in raw["timelineItems"]["nodes"]
                if e["__typename"] == "SubIssueAddedEvent" and e["subIssue"] and e["createdAt"] >= since}
        if new := [f"#{n['number']}" for n in nodes if n["number"] in late and str(n["number"]) not in ours]:
            name = self.names.get(self.label, self.label)
            raise Untrusted(f"{', '.join(new)} became a ticket after the approval. To have it built too, remove the `{name}` label and add it again")
        if away := [node["url"] for node in nodes if not self.here(node, raw)]:
            raise TrackerError(f"these tickets are in another repository: {', '.join(away)}")
        self.single = not nodes
        if self.single:
            return [self.plain_issue(raw)]
        found = [self.fetch(node["number"]) for node in nodes]
        for ticket in found:
            self.unchanged(ticket, since)
        return [self.plain_issue(ticket) for ticket in found]

    def around(self):
        """The issue this one belongs to, as background, or nothing."""
        raw = self.fetch(self.id)
        if not raw["parent"]:
            return ""
        parent = self.fetch(raw["parent"]["number"])
        self.unchanged(parent, self.approved_at(raw))
        return f"# {parent['title']}\n\n{self.plain_issue(parent)['body']}"
