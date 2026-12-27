"""What a daily run may take on: its settings and hours, the order of the queue, and the room left under its caps."""
import json
import os
import re
from datetime import datetime
from pathlib import Path

from ralph import CONFIG, Stop, git

CAPS = {"review_cap": 3, "draft_cap": 2}
TIMES = {"start": "00:15", "stop_new": "05:00", "stop": "06:00"}  # local, in this order, within one day


def settings(root, base):
    """The repo's caps and times, from the base branch, so that a run cannot change its own rules."""
    text = git("show", f"{base}:{CONFIG}", cwd=root, check=False) or "{}"
    try:
        given = json.loads(text).get("daily", {})
        if not isinstance(given, dict):
            raise TypeError
        found = {**CAPS, **TIMES, **{name: given[name] for name in {**CAPS, **TIMES} if name in given}}
    except (ValueError, AttributeError, TypeError):
        raise Stop(f"{CONFIG} is unreadable on {base}")
    for name in CAPS:
        if type(found[name]) is not int or found[name] < 0:
            raise Stop(f"`daily.{name}` in {CONFIG} on {base} must be a whole number of 0 or more")
    for name in TIMES:
        if not (isinstance(found[name], str) and re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", found[name])):
            raise Stop(f"`daily.{name}` in {CONFIG} on {base} must be a time such as \"05:00\"")
    if not found["start"] < found["stop_new"] < found["stop"]:
        raise Stop(f"`daily` in {CONFIG} on {base} needs start before stop_new before stop, within one day")
    return found


def now():
    """This machine's time. DEV_FACTORY_CLOCK names a file holding HH:MM, or a date and HH:MM, instead, for tests."""
    time = datetime.now()
    if path := os.environ.get("DEV_FACTORY_CLOCK"):
        *day, hhmm = Path(path).read_text().split()
        return at(hhmm, datetime.fromisoformat(day[0]) if day else time)
    return time


def at(hhmm, day):
    hour, minute = hhmm.split(":")
    return day.replace(hour=int(hour), minute=int(minute), second=0, microsecond=0)


def ordered(numbers, rows, bug, repo):
    """Bugs first; then by how many open issues each one directly blocks; then oldest.

    `rows` are the open issues as `gh issue list` gives them, `bug` the repo's label for one.
    """
    known = {row["number"]: row for row in rows}
    bugs, blocks = set(), {}
    for row in rows:
        if bug in {label["name"] for label in row["labels"]}:
            bugs.add(row["number"])
            if row["parent"] and f"/{repo}/issues/" in row["parent"]["url"]:
                bugs.add(row["parent"]["number"])
        for blocker in row["blockedBy"]["nodes"]:
            if f"/{repo}/issues/" in blocker["url"]:  # another repository's numbers are not ours
                blocks[blocker["number"]] = blocks.get(blocker["number"], 0) + 1

    def rank(number):
        n = int(number)
        return n not in bugs, -blocks.get(n, 0), known.get(n, {}).get("createdAt", ""), n

    return sorted(numbers, key=rank)


class Room:
    """What waits for the user now. Building and drafting stop when it reaches the caps."""

    def __init__(self, caps, requests, building, drafts):
        self.caps, self.requests = caps, set(requests)  # the addresses of the open pull requests
        self.building, self.drafts = set(building), set(drafts)  # numbers: unfinished without one; waiting for approval

    def build_held(self, number, url=None):
        """Why no build may start for this issue, or None. One that has a place keeps it."""
        taken, cap = len(self.requests) + len(self.building), self.caps["review_cap"]
        if number in self.building or url in self.requests or taken < cap:
            return None
        return f"the review cap is full ({taken} of {cap} pull requests and builds)"

    def draft_held(self, number):
        waiting, cap = len(self.drafts - {number}), self.caps["draft_cap"]
        return None if waiting < cap else f"drafts already wait for approval ({waiting} of {cap})"
