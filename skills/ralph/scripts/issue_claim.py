"""GitHub issue reservations shared by all worktrees of one clone."""
import argparse
import contextlib
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import sys
import time

from tracker import GitHub, TrackerError

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "setup/scripts"))
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "worktree/scripts"))
import containment  # noqa: E402
import worktree  # noqa: E402

STALE_AFTER = 24 * 60 * 60


class Busy(Exception):
    """Wait for another owner. Not a failure of the issue or its builder."""


def number(value):
    if not re.fullmatch(r"#?[0-9]+", str(value)):
        raise ValueError(f"{value} is not a GitHub issue number")
    return str(int(str(value).lstrip("#")))


def spec_slug(title, after=None):
    slug = re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")[:40].strip("-") or "spec"
    return f"{slug}-after-{after}" if after else slug


def check_prs(raw, own=None, base=None, branch=None):
    issue, found = raw["number"], raw["closedByPullRequestsReferences"]
    if found["totalCount"] != len(found["nodes"]):
        raise Busy(f"#{issue} has an incomplete list of linked pull requests")
    for pr in found["nodes"]:
        if pr["state"] == "CLOSED":
            continue
        if pr["state"] == "MERGED" and pr.get("mergedAt"):
            # GitHub timestamps are UTC. A later reopening starts a new round of work.
            if any(event["createdAt"] > pr["mergedAt"] for event in raw["reopens"]["nodes"]):
                continue
        if (pr["state"] == "OPEN" and pr["url"] == own and pr["isDraft"]
                and pr["baseRefName"] == base.removeprefix("origin/")
                and branch and pr["headRefName"] == branch):
            continue
        raise Busy(f"#{issue} already has {pr['url']}")


def children_of(tracker, raw):
    children = tracker.linked(raw["subIssues"], f"#{raw['number']}")
    for child in children:
        if not tracker.here(child, raw):
            raise Busy(f"{child['url']} is in another repository")
    return children


def open_issue(tracker, issue):
    raw = tracker.ownership(issue)
    if raw["state"] != "OPEN":
        raise Busy(f"#{issue} is closed")
    return raw


def own_pr(state):
    return state.get("pull_request") or state.get("finish", {}).get("url")


def save_draft(folder, record):
    tmp = folder / "draft.tmp"
    tmp.write_text(json.dumps(record))
    tmp.replace(folder / "draft.json")


def recover_draft(folder, tracker, state):
    """Keep the PR identity independent of progress, even if create lost its reply."""
    path = folder / "draft.json"
    if not path.exists():
        return own_pr(state)
    record = json.loads(path.read_text())
    if record.get("url"):
        return record["url"]
    found = json.loads(tracker.gh("pr", "list", "--head", record["branch"], "--state", "open",
                                  "--json", "url,body,headRefName,headRefOid,isCrossRepository,isDraft,baseRefName"))
    if len(found) == 1:
        pr = found[0]
        if (pr["isDraft"] and not pr["isCrossRepository"] and pr["headRefName"] == record["branch"]
                and pr["baseRefName"] == record["base"] and pr["headRefOid"] == record["head"]
                and record["marker"] in pr["body"]):
            return pr["url"]


def merged_partial(built, children, own, branch, head, base):
    """Only our exact merged tip can account for all closed work on this branch."""
    if not own or not built or not any(t["state"] == "OPEN" for t in children):
        return None
    covered, merged = set(), None
    for ticket in children:
        issue = str(ticket["number"])
        if issue not in built:
            continue
        refs = ticket["closedByPullRequestsReferences"]
        if ticket["state"] != "CLOSED" or refs["totalCount"] != len(refs["nodes"]):
            return None
        for pr in refs["nodes"]:
            if (pr["url"] == own and pr["state"] == "MERGED" and pr.get("headRefOid") == head
                    and pr["headRefName"] == branch and pr["baseRefName"] == base.removeprefix("origin/")
                    and pr.get("mergeCommit")):
                covered.add(issue)
                merged = pr
    return merged if covered == built else None


def check_built(built, tickets):
    """The branch must not publish work on a ticket that has since disappeared or closed."""
    closed = {ticket["id"]: ticket["closed"] for ticket in tickets}
    for issue in built:
        if issue not in closed:
            raise Busy(f"#{issue} is no longer part of this spec. Review the branch before continuing")
        if closed[issue]:
            raise Busy(f"#{issue} is closed. Review the branch before continuing")


class Claims(contextlib.ExitStack):
    """Keep automatic claims until the worker and any surviving subprocesses exit."""

    def __init__(self, root, base=None):
        super().__init__()
        common = containment.git_folder(root)
        if not common:
            raise ValueError("not in a git repository")
        self.root = root
        self.base = base or worktree.default_base(root)
        if base and not base.startswith("origin/") and worktree.git(
                "rev-parse", "--verify", "-q", f"refs/remotes/origin/{base}", cwd=root, check=False):
            self.base = f"origin/{base}"
        self.folder = common / "dev-claims"
        self.handles = {}

    def lock(self, issue):
        self.folder.mkdir(mode=0o700, exist_ok=True)
        path = self.folder / number(issue)
        # Never unlink the inode being locked. Interactive reservations survive CLI exit.
        fd = os.open(path, os.O_CREAT | os.O_RDONLY, 0o600)
        self.callback(os.close, fd)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Busy(f"#{issue} is claimed by another run")
        self.handles[issue] = fd
        return path.with_suffix(".json")

    def reservation(self, issue, exclude=None):
        # A child pointer is only a hint. The parent's atomic record decides ownership.
        pointer = self.folder / f"{issue}.parent"
        owners = [issue]
        try:
            owners.append(number(pointer.read_text()))
        except FileNotFoundError:
            pass
        except ValueError:
            raise Busy(f"Check the damaged reservation pointer for #{issue}")
        for owner in owners:
            if owner == exclude:
                continue
            try:
                record = json.loads((self.folder / f"{owner}.json").read_text())
                if (not isinstance(record["children"], list) or not isinstance(record["expires"], (int, float))
                        or not isinstance(record["verifier"], str)):
                    raise ValueError()
            except FileNotFoundError:
                continue
            except (ValueError, KeyError, TypeError):
                raise Busy(f"Check the damaged reservation for #{owner}")
            if issue == owner or issue in record["children"]:
                return owner, record
        return None, None

    def inspect(self, issues):
        """Probe existing locks only. A worker still has to claim the issues itself."""
        for issue in issues:
            path = self.folder / number(issue)
            self.handles[issue] = None
            try:
                with path.open() as fd:
                    fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
                    owner, record = self.reservation(issue)
                    if record:
                        raise Busy(reason(issue, record, owner))
            except BlockingIOError:
                raise Busy(f"#{issue} is claimed by another run")
            except FileNotFoundError:
                continue

    def reserve(self, issues, exclude=None):
        for issue in issues:
            if issue not in self.handles:
                self.lock(issue)
                owner, record = self.reservation(issue, exclude)
                if record:
                    raise Busy(reason(issue, record, owner))

    def check_worktrees(self, spec, resume=None):
        """Return tickets built in this spec's checkout. Detect work under a different parent too."""
        try:
            rows = worktree.worktrees(self.root)
            base = self.base
            self.checkout = None
            others = []
            for row in rows:
                # A bare repo has no HEAD here. An unborn branch has an all-zero id.
                # Still match the name, but never log or adopt an unborn checkout.
                has_commit = bool(row["head"] and row["head"].strip("0"))
                if row != rows[0]:
                    self.check_unfinished(row, spec)
                for issue in self.handles:
                    if not worktree.matches(row, issue, rows[0]["path"], external=True):
                        continue
                    if not Path(row["path"]).is_dir():
                        raise Busy(f"#{issue} has a missing worktree")
                    if has_commit and not self.checkout:
                        if issue == spec and self.ours(row, spec, base):
                            self.checkout = row
                            break
                        if (resume == issue and row != rows[0] and not row["locked"] and row["branch"]
                                and worktree.matches(row, issue, rows[0]["path"]) and not owner_file(row["path"]).exists()):
                            self.checkout = row
                            break
                    reason = f"#{issue} has a separate worktree on {row['branch'] or 'a detached HEAD'}"
                    if issue == spec and (self.folder.parent / "dev-ralph" / spec / "state.json").exists():
                        reason += f". For a verified idle pre-upgrade Ralph checkout, see resume-legacy {spec}"
                    raise Busy(reason)
                else:
                    if has_commit:
                        others.append(row["head"])
            # Interactive parent work can outlive its lease, just like a Ralph checkout.
            mine = interactive_file(self.checkout) if self.checkout else None
            for marker in (self.folder.parent / "worktrees").glob("*/dev-implement"):
                try:
                    bound = marker.read_text().split()[1:]
                except FileNotFoundError:
                    continue
                if marker == mine:
                    if bound[:1] != [resume]:
                        raise Busy("This worktree belongs to another issue")
                    continue
                for issue in self.handles.keys() & set(bound):
                    raise Busy(f"#{issue} belongs to another interactive worktree")
            for issue in self.committed(others, base) & self.handles.keys():
                raise Busy(f"#{issue} was already built in a different worktree")
            return self.committed([self.checkout["head"]], base) if self.checkout else set()
        except worktree.Failure as error:
            raise OSError(str(error)) from error

    def check_unfinished(self, row, spec):
        # An interrupted builder can leave edits without a Ralph-Ticket commit.
        parent = (row["branch"] or "").partition("-")[0]
        if Path(row["path"]).is_dir():
            try:
                parent = owner_file(row["path"]).read_text().partition(" ")[0]
            except FileNotFoundError:
                pass
        if not parent.isdigit() or parent == spec:
            return
        folder = self.folder.parent / "dev-ralph" / parent
        try:
            state = json.loads((folder / "state.json").read_text())
        except (FileNotFoundError, ValueError):
            # A damaged or lost progress file must not expose uncommitted edits.
            try:
                state = {"current": {"id": (folder / "building").read_text()}}
            except FileNotFoundError:
                return
        current = state.get("current") if isinstance(state, dict) else None
        if isinstance(current, dict) and current.get("id") in self.handles:
            raise Busy(f"#{current['id']} is unfinished in the worktree for #{parent}")

    def committed(self, heads, base):
        if not heads or not base:
            return set()
        base_sha = containment.git_ref(self.root, base)
        if base_sha:
            heads = [h for h in heads if h != base_sha]
            if not heads:
                return set()
        return set(worktree.git("log", "--format=%(trailers:key=Ralph-Ticket,valueonly)",
                                *heads, "--not", base, "--", cwd=self.root).split())

    def draft_branch(self, spec, after=None):
        if self.checkout:
            return self.checkout["branch"]
        # Worktree cleanup leaves branches behind. Only accept the exact branch prepare() will reuse.
        name = f"{spec['number']}-{spec_slug(spec['title'], after)}"
        head = worktree.git("rev-parse", "--verify", "-q", f"refs/heads/{name}", cwd=self.root, check=False)
        tickets = {str(t["number"]) for t in spec["subIssues"]["nodes"] or [spec]}
        if head and self.committed([head], self.base) & tickets:
            return name

    def ours(self, row, spec, base):
        if row["locked"] or Path(row["path"]).parent != worktree.standard_root(self.root) or not row["branch"]:
            return False
        record = owner_file(row["path"])
        if record.exists():
            return record.read_text() == f"{spec} {row['branch']}"
        # A legacy checkout needs a local Ralph commit at the tip and a ticket in this spec.
        # A reset after a handover may have restored a commit made in this same checkout.
        history = worktree.git("reflog", "show", "--format=%H %gs", "HEAD", cwd=row["path"])
        for entry in history.splitlines():
            head, _, action = entry.partition(" ")
            if head == row["head"] and action.startswith(("commit:", "commit (amend):", "commit (merge):")):
                break
            if not action.startswith("reset:"):
                return False
        else:
            return False
        tip = worktree.git("log", "-1", "--format=%(trailers:key=Ralph-Ticket,valueonly)"
                           "%(trailers:key=Ralph-Fix,valueonly)%(trailers:key=Ralph-Merge,valueonly)",
                           f"{base}..{row['head']}", cwd=self.root)
        return bool(tip and self.committed([row["head"]], base) & self.handles.keys())


def owner_file(path):
    # The per-worktree git directory disappears with the checkout, even if its path is reused.
    gd = containment.git_dir(path)
    return (gd or Path(worktree.git("rev-parse", "--absolute-git-dir", cwd=path))) / "dev-ralph-owner"


def interactive_file(row):
    return owner_file(row["path"]).with_name("dev-implement")


def reason(issue, record, owner):
    stale = " (stale, check before taking over)" if time.time() >= record["expires"] else ""
    parent = f" on #{owner}" if owner != issue else ""
    return f"#{issue} is claimed by an interactive session{parent}{stale}"


def verifier(token):
    # Builders may read the shared Git directory. Never put a usable token there.
    return hashlib.sha256(token.encode()).hexdigest()


def resume_legacy(issue, base):
    """Explicitly bind a verified idle checkout that predates ownership markers."""
    root = Path(worktree.worktrees(Path.cwd())[0]["path"])
    with Claims(root, base) as claims:
        folder = claims.folder.parent / "dev-ralph" / issue
        path = folder / "state.json"
        if not path.exists():
            raise Busy(f"no recorded Ralph work on #{issue}")
        with containment.only_one(folder / "lock", seconds=0) as lock:
            if lock is None:
                raise Busy("another Ralph run is active")
            claims.reserve([issue])
            tracker = GitHub(root, issue)
            raw = open_issue(tracker, issue)
            check_prs(raw)
            children = children_of(tracker, raw)
            tickets = [t for t in children or [raw] if t["state"] == "OPEN"]
            claims.reserve(str(t["number"]) for t in tickets)
            for ticket in tickets:
                check_prs(ticket)
            state = json.loads(path.read_text())
            current = (state.get("current") or {}).get("id")
            recorded = {i for i, t in state["tickets"].items() if t["outcome"] == "human"}
            if current:
                recorded = {current}
            if not recorded.intersection(str(t["number"]) for t in tickets):
                raise Busy(f"no recorded interruption or handover for an open ticket of #{issue}")
            claims.check_worktrees(issue, resume=issue)
            row = claims.checkout
            branch = f"{issue}-{spec_slug(raw['title'])}"
            expected = worktree.standard_root(root) / branch
            if (not row or row["branch"] != branch or Path(row["path"]) != expected or Path.cwd() != expected
                    or owner_file(expected).exists() or interactive_file(row).exists()
                    or worktree.git("merge-base", "--is-ancestor", row["head"], claims.base, cwd=root, check=False) is None):
                raise Busy(f"expected a pre-upgrade Ralph worktree without commits at {expected}")
            owner_file(expected).write_text(f"{issue} {branch}")


def check_interactive_prs(issues, row, requested):
    """Only the live token holder can register a draft, after pushing this checkout."""
    if requested and not row:
        raise Busy("Bind the claim to its worktree before recording a draft")
    path = interactive_file(row).with_name("dev-implement-draft") if row else None
    saved = json.loads(path.read_text()) if path and path.exists() else {}
    url = requested or saved.get("url")
    branch = row["branch"] if row else None
    base = saved.get("base")
    if requested:
        linked = [pr for issue in issues for pr in issue["closedByPullRequestsReferences"]["nodes"]]
        draft = next((pr for pr in linked if pr["url"] == requested), None)
        if (not draft or draft["state"] != "OPEN" or not draft["isDraft"] or draft["isCrossRepository"]
                or draft["headRefName"] != branch or draft["headRefOid"] != row["head"]):
            raise Busy(f"{requested} is not a linked draft at this worktree's commit")
        base = draft["baseRefName"]
    for raw in issues:
        check_prs(raw, url, base, branch)
    if requested:
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"url": url, "base": base}))
        tmp.replace(path)


def interactive(args):
    with Claims(Path.cwd()) as claims:
        issue = number(args.issue)
        path = claims.lock(issue)
        owner, record = claims.reservation(issue)
        if args.command == "status":
            print(reason(issue, record, owner) if record else f"#{issue} is free")
            return
        if owner and owner != issue:
            raise Busy(reason(issue, record, owner))
        if args.command == "claim":
            if record and not (args.take_over and time.time() >= record["expires"]):
                raise Busy(reason(issue, record, owner))
            token = secrets.token_hex(16)
        else:
            if args.command == "release-stale":
                if not record or time.time() < record["expires"]:
                    raise Busy(f"#{issue} has no stale claim")
            elif not record or not secrets.compare_digest(record["verifier"], verifier(args.token)):
                raise Busy(f"#{issue} is not claimed by this session")
            claims.reserve(record["children"], exclude=issue)
            if args.command in ("release", "release-stale"):
                path.unlink()
                for child in record["children"]:
                    (claims.folder / f"{child}.parent").unlink(missing_ok=True)
                return
            token = args.token
        tracker = GitHub(Path.cwd(), issue)
        raw = open_issue(tracker, issue)
        children = [child for child in children_of(tracker, raw) if child["state"] == "OPEN"]
        numbers = sorted(str(child["number"]) for child in children)
        if args.command == "renew" and numbers != record["children"]:
            raise Busy(f"#{issue}'s open tickets changed. Check the spec before claiming again")
        if args.command == "claim":
            if record:
                claims.reserve(record["children"], exclude=issue)
            claims.reserve(numbers)
        claims.check_worktrees(None, resume=issue if args.command == "renew" or args.resume else None)
        if args.command == "claim" and args.resume and not claims.checkout:
            raise Busy("no idle matching worktree to resume")
        checkout = None
        if claims.checkout:
            row = claims.checkout
            checkout = [row["path"], row["branch"]]
            marker = interactive_file(row)
        if args.command == "renew":
            if record["checkout"] and (checkout != record["checkout"] or not marker.exists()
                                       or marker.read_text().split()[:1] != [verifier(token)]):
                raise Busy(f"#{issue} changed worktrees")
            if checkout and not record["checkout"] and not Path.cwd().is_relative_to(checkout[0]):
                raise Busy(f"Renew #{issue} from its worktree")
            if args.draft and not record["checkout"]:
                raise Busy("Bind the claim to its worktree before recording a draft")
        check_interactive_prs([raw, *children], claims.checkout, args.draft if args.command == "renew" else None)
        if checkout:
            previous = marker.read_text().split()[1:] if marker.exists() else []
            children = sorted(set(previous + numbers) - {issue})
            marker.with_suffix(".tmp").write_text(" ".join([verifier(token), issue, *children]))
            marker.with_suffix(".tmp").replace(marker)
        if args.command == "claim":
            for child in numbers:
                pointer = claims.folder / f"{child}.parent"
                pointer.with_suffix(".tmp").write_text(issue)
                pointer.with_suffix(".tmp").replace(pointer)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"verifier": verifier(token), "expires": time.time() + STALE_AFTER,
                                   "children": numbers, "checkout": checkout}))
        tmp.replace(path)
        if args.command == "claim":
            print(token)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    legacy = commands.add_parser("resume-legacy", help="bind a confirmed idle pre-upgrade Ralph worktree")
    legacy.add_argument("issue")
    legacy.add_argument("--base")
    for name in ("claim", "renew", "release", "release-stale", "status"):
        command = commands.add_parser(name)
        command.add_argument("issue")
        if name == "claim":
            command.add_argument("--resume", action="store_true", help="use a confirmed idle matching worktree")
            command.add_argument("--take-over", action="store_true", help="replace a confirmed abandoned claim after 24 hours")
        if name in ("renew", "release"):
            command.add_argument("token")
        if name == "renew":
            command.add_argument("--draft", metavar="URL", help="record this worktree's newly published linked draft")
    try:
        args = parser.parse_args()
        if args.command == "resume-legacy":
            resume_legacy(number(args.issue), args.base)
        else:
            interactive(args)
    except (Busy, TrackerError, ValueError, OSError, worktree.Failure) as error:
        sys.exit(f"issue claim: {error}")


if __name__ == "__main__":
    main()
