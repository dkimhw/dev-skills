"""Where ralph's tickets live: GitHub issues, or Markdown files in `.scratch/`.

A ticket is a dict: id, title, body, comments, closed, labels, blockers (each with id and closed).
"""
import json
import re
import subprocess
from pathlib import Path

HUMAN = "ready-for-human"
AGENT = "ready-for-agent"
TRUSTED = {"OWNER", "MEMBER", "COLLABORATOR"}


class TrackerError(Exception):
    pass


def label_names(root):
    """The repo's own names for the skills' labels, from docs/agents/triage-labels.md."""
    path = root / "docs/agents/triage-labels.md"
    rows = re.findall(r"^\|\s*`([^`]+)`\s*\|\s*`([^`]+)`\s*\|", path.read_text(), re.M) if path.exists() else []
    return dict(rows)


def latest_checks(rollup):
    """GitHub's check runs and commit statuses in one form, with only the last run of each."""
    found = {}
    for check in sorted(rollup, key=lambda c: c.get("startedAt") or ""):
        if check.get("__typename") == "StatusContext":
            name, link = check["context"], check.get("targetUrl")
            bucket = {"SUCCESS": "pass", "PENDING": "pending", "EXPECTED": "pending"}.get(check["state"], "fail")
        else:
            name, link = check["name"], check.get("detailsUrl")
            bucket = "pending" if check["status"] != "COMPLETED" else \
                "pass" if check["conclusion"] in ("SUCCESS", "NEUTRAL", "SKIPPED") else "fail"
        found[check.get("workflowName"), name] = {"name": name, "bucket": bucket, "link": link}
    return list(found.values())


def asks(body):
    """What a local file asks for, without what is only kept in it: status and blockers near the top, comments at the bottom."""
    wanted, heading, _ = re.sub(r"^## Comments[ \t]*$", "## Comments", body + "\n", flags=re.M).rpartition("\n## Comments\n")
    body = wanted if heading else body
    top, *rest = re.split(r"^(?=## )", body, maxsplit=1, flags=re.M)
    top = re.sub(r"^(Status|Blocked by):.*$", "", top, flags=re.M | re.I)
    return re.sub(r"\n\s*\n", "\n\n", "".join([top, *rest])).strip()


def open_tracker(root, spec):
    config = root / "docs/agents/issue-tracker.md"
    if config.exists() and re.search(r"^#.*local", config.read_text().split("\n", 1)[0], re.I):
        return Local(root, spec)
    return GitHub(root, spec)


def run_gh(root, *args, check=True, text=None):
    try:
        result = subprocess.run(["gh", *args], cwd=root, capture_output=True, text=True, timeout=120, input=text)
    except (OSError, subprocess.TimeoutExpired) as error:
        raise TrackerError(f"gh {args[0]} {args[1]}: {error}")
    if result.returncode and check:
        raise TrackerError(f"gh {args[0]} {args[1]}: {result.stderr.strip()}")
    return result.stdout


class GitHub:
    kind = "github"

    def __init__(self, root, spec):
        if not re.fullmatch(r"#?\d+", spec):
            raise TrackerError(f"'{spec}' is not an issue number")
        self.root, self.id, self.names = root, str(int(spec.lstrip("#"))), label_names(root)
        self.meaning = {name: known for known, name in self.names.items()}

    def known(self, label):
        """The skills' name for a label. A name the repo has replaced by another means nothing here."""
        return self.meaning.get(label) or (f"{label} (not used here)" if label in self.names else label)

    def gh(self, *args, check=True, text=None):
        return run_gh(self.root, *args, check=check, text=text)

    def linked(self, found, what):
        """Linked issues, refusing a partial list, because a missing one would look finished."""
        if found.get("totalCount", 0) > len(found["nodes"]):
            raise TrackerError(f"{what}: gh lists only {len(found['nodes'])} of {found['totalCount']} linked issues")
        return found["nodes"]

    def ownership(self, number):
        query = """query($owner: String!, $name: String!, $number: Int!) {
          repository(owner: $owner, name: $name) { issue(number: $number) {
            ...ownership
            subIssues(first: 100) { totalCount nodes { ...ownership } }
          } }
        }
        fragment ownership on Issue {
          number title url state
          reopens: timelineItems(last: 1, itemTypes: [REOPENED_EVENT]) { nodes { ... on ReopenedEvent { createdAt } } }
          closedByPullRequestsReferences(first: 100, includeClosedPrs: true) { totalCount nodes { number state url isDraft baseRefName headRefName mergeCommit { oid } mergedAt headRefOid isCrossRepository } }
        }"""
        answer = json.loads(self.gh("api", "graphql", "-F", "owner={owner}", "-F", "name={repo}", "-F", f"number={number}",
                                    "-f", f"query={query}"))
        return answer["data"]["repository"]["issue"]

    def issue(self, number):
        fields = "number,title,body,state,labels,blockedBy,comments,url"
        raw = json.loads(self.gh("issue", "view", str(number), "--json", fields))
        return {"id": str(raw["number"]), "title": raw["title"], "body": raw["body"], "closed": raw["state"] == "CLOSED",
                "labels": [self.known(label["name"]) for label in raw["labels"]],
                # One in another repository keeps its address as id, so it is never taken for a ticket here.
                "blockers": [{"id": str(b["number"]) if self.here(b, raw) else b["url"], "closed": b["state"] == "CLOSED"}
                             for b in self.linked(raw["blockedBy"], f"#{number}")],
                # Anyone can comment on a public repo, so only people who can write to it are passed on.
                "comments": [c["body"] for c in raw["comments"] if c.get("authorAssociation") in TRUSTED]}

    @staticmethod
    def here(issue, other):
        return issue["url"].rsplit("/", 1)[0].lower() == other["url"].rsplit("/", 1)[0].lower()

    def spec(self):
        return self.issue(self.id)

    def tickets(self):
        raw = json.loads(self.gh("issue", "view", self.id, "--json", "subIssues,url"))
        nodes = self.linked(raw["subIssues"], f"#{self.id}")
        if away := [node["url"] for node in nodes if not self.here(node, raw)]:
            raise TrackerError(f"these tickets are in another repository: {', '.join(away)}")
        return [self.issue(node["number"]) for node in nodes]

    def hand_over(self, ticket, text, again=False):
        """`again` if an earlier try may have got as far as the comment."""
        # Repeating these is harmless: the label may already exist.
        label = self.names.get(HUMAN, HUMAN)
        self.gh("label", "create", label, "--description", "Stopped; needs a person", check=False)
        self.gh("issue", "edit", ticket, "--add-label", label)
        if again and any(text.splitlines()[-1] in c["body"] for c in json.loads(
                self.gh("issue", "view", ticket, "--json", "comments"))["comments"]):
            return
        self.gh("issue", "comment", ticket, "--body-file", "-", text=text)

    @staticmethod
    def ref(ticket):
        return f"#{ticket}" if ticket.isdigit() else ticket


class Local:
    """`.scratch/<feature>/` in the main checkout, so progress is visible where the user works."""
    kind = "local"

    def __init__(self, root, spec):
        self.folder = root / ".scratch" / Path(spec.rstrip("/")).name
        self.id = self.folder.name
        if not (self.folder / "spec.md").exists():
            raise TrackerError(f"there is no {self.folder / 'spec.md'}")

    def spec(self):
        body = (self.folder / "spec.md").read_text()
        title = re.search(r"^# (.+)$", body, re.M)
        return {"id": self.id, "title": title.group(1) if title else self.id, "body": body, "asks": asks(body), "comments": []}

    def files(self):
        return {path.name.split("-")[0]: path for path in sorted((self.folder / "issues").glob("[0-9]*.md"))}

    def tickets(self):
        found = {}
        for number, path in self.files().items():
            body = path.read_text()
            field = lambda name: (re.search(rf"^{name}:\s*(.*)$", body, re.M | re.I) or [None, ""])[1].strip(" `*")
            title = re.search(r"^# (.+)$", body, re.M)
            found[number] = {"id": f"{self.id}-{number}", "title": title.group(1) if title else path.stem, "body": body, "asks": asks(body),
                             "closed": field("Status").lower() == "done", "labels": [field("Status")], "comments": [],
                             "blocked_by": [n.zfill(2) for n in re.findall(r"\d+", field("Blocked by"))]}
        for ticket in found.values():
            ticket["blockers"] = [{"id": f"{self.id}-{n}", "closed": n in found and found[n]["closed"]}
                                  for n in ticket.pop("blocked_by")]
        return list(found.values())

    def hand_over(self, ticket, text, again=False):
        path = self.files()[ticket.removeprefix(f"{self.id}-")]
        body = path.read_text()
        if again and text.splitlines()[-1] in body:  # the status was written with it, and may have been answered since
            return
        body, changed = re.subn(r"^Status:.*$", f"Status: {HUMAN}", body, count=1, flags=re.M | re.I)
        if not changed:
            body = f"Status: {HUMAN}\n{body}"
        if "## Comments" not in body:
            body = body.rstrip() + "\n\n## Comments"
        path.write_text(f"{body.rstrip()}\n\n{text}\n")

    @staticmethod
    def ref(ticket):
        return ticket
