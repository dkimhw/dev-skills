#!/usr/bin/env python3
"""Create, reuse, list and clean git worktrees at ../<repo>-worktrees/<issue>-<slug>.

`create` prints only the worktree's path on stdout; everything else goes to stderr.
"""
import argparse
import json
import os
import re
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

CONFIG = "docs/agents/factory.json"
NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")


class Failure(Exception):
    pass


def note(message):
    print(message, file=sys.stderr)


def git(*args, cwd, check=True):
    """Return stdout, or None if the command failed and check is off."""
    result = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True)
    if result.returncode == 0:
        return result.stdout.strip()
    if check:
        raise Failure(f"git {' '.join(args)} failed: {result.stderr.strip()}")
    return None


def worktrees(cwd):
    """Every worktree of the repo; the main one is always first."""
    rows = []
    for block in git("worktree", "list", "--porcelain", cwd=cwd).split("\n\n"):
        fields = dict((line.split(" ", 1) + [""])[:2] for line in block.splitlines())
        rows.append({
            "path": fields["worktree"],
            "branch": fields.get("branch", "").removeprefix("refs/heads/") or None,
            "head": fields.get("HEAD"),
            "locked": "locked" in fields,
        })
    return rows


def standard_root(main):
    main = Path(main)
    return main.parent / f"{main.name}-worktrees"


def default_base(main):
    """The remote's default branch, or the main worktree's branch if there is no remote."""
    remote = git("symbolic-ref", "--short", "refs/remotes/origin/HEAD", cwd=main, check=False)
    if remote:
        return remote
    for name in ("origin/main", "origin/master"):
        if git("rev-parse", "--verify", "-q", name, cwd=main, check=False):
            return name
    return git("symbolic-ref", "--short", "HEAD", cwd=main, check=False) or "HEAD"


# --- create -----------------------------------------------------------------


def setup_command(path, main):
    for place in (path, main):
        config = Path(place) / CONFIG
        if config.exists():
            try:
                return json.loads(config.read_text()).get("worktree", {}).get("setup")
            except (ValueError, AttributeError) as error:
                raise Failure(f"cannot read {config}: {error}")
    return None


def run_setup(path, main):
    """Run the repo's setup command once per worktree; retry it if it failed last time."""
    dot = Path(path) / ".git"
    gd = None
    if not ({"GIT_DIR", "GIT_WORK_TREE", "GIT_CEILING_DIRECTORIES"} & os.environ.keys()):
        if dot.is_dir():
            gd = dot.resolve()
        elif dot.is_file():
            line = dot.read_text(errors="replace").splitlines()[:1]
            if line and line[0].startswith("gitdir: "):
                gd = (Path(path) / line[0][8:].strip()).resolve()
    marker = (gd or Path(git("rev-parse", "--absolute-git-dir", cwd=path))) / "dev-setup-done"
    if marker.exists():
        return
    command = setup_command(path, main)
    if not command:
        return
    note(f"Running setup: {command}")
    env = dict(os.environ, DEV_MAIN_WORKTREE=str(main), DEV_WORKTREE=str(path))
    code = subprocess.run(command, shell=True, cwd=path, env=env, stdin=subprocess.DEVNULL, stdout=sys.stderr).returncode
    if code:
        raise Failure(f"setup failed with exit code {code} in {path}. "
                      f"The worktree is kept. Fix worktree.setup in {CONFIG}, then run create again.")
    marker.touch()


def add(name, base, cwd):
    if not NAME.fullmatch(name):
        raise Failure(f"'{name}' is not usable as a folder name: use letters, digits, '.', '_' and '-'")
    main = worktrees(cwd)[0]["path"]
    path = standard_root(main) / name
    if path.exists():
        raise Failure(f"{path} already exists and is not the worktree for this work. Move it or choose another slug.")
    if git("rev-parse", "--verify", "-q", f"refs/heads/{name}", cwd=main, check=False):
        note(f"Branch {name} already exists; checking it out.")
        git("worktree", "add", str(path), name, cwd=main)
    else:
        if not base:
            if git("remote", "get-url", "origin", cwd=main, check=False) and \
                    git("fetch", "--quiet", "origin", cwd=main, check=False) is None:
                note("Could not fetch from origin; using what is already here, which may be out of date.")
            base = default_base(main)
        note(f"Creating branch {name} from {base}.")
        git("worktree", "add", "--no-track", "-b", name, str(path), base, cwd=main)
    return str(path), main


def matches(row, issue, main, external=False):
    names = [row["branch"] or ""]
    # For ownership checks also recognise CLI namespaces and detached worktrees.
    # Only reuse worktrees named according to our original convention.
    if external:
        # A repo name or a release year on the main checkout is not an issue id.
        branch = names[0]
        if row["path"] != main:
            names.extend((branch.rsplit("/", 1)[-1], Path(row["path"]).name))
        elif branch.startswith(("codex/", "claude/")):
            names.append(branch.rsplit("/", 1)[-1])
        for leaf in names.copy():
            names.extend((leaf.removeprefix("issue-"), leaf.removeprefix("worktree-")))
    elif Path(row["path"]).parent == standard_root(main):
        names.append(Path(row["path"]).name)
    return any(n == issue or n.startswith(f"{issue}-") for n in names)


def create(issue, slug, base, cwd, setup=True, fresh=False):
    if not NAME.fullmatch(issue):
        raise Failure(f"'{issue}' is not usable as an issue id")
    rows = worktrees(cwd)
    main = rows[0]["path"]
    path = None
    if fresh and any(matches(row, issue, main, external=True) for row in rows):
        raise Failure(f"a worktree for {issue} appeared during setup")
    for row in rows[1:]:
        if matches(row, issue, main) and Path(row["path"]).exists():
            path = row["path"]
            note(f"Reusing the worktree for {issue}.")
            break
    if not path:
        if not slug:
            raise Failure(f"no worktree for {issue} yet; give a slug to create one")
        path, main = add(f"{issue}-{slug}", base, cwd)
    if setup:
        run_setup(path, main)
    return path


# --- list and clean ---------------------------------------------------------


def merged(row, main, base):
    """'yes', 'no', 'unstarted' (no work yet) or 'unknown'. Only 'yes' is safe to remove."""
    branch, head = row["branch"], row["head"]
    if not branch:
        return "unknown", "no branch"
    if git("merge-base", "--is-ancestor", head, base, cwd=main, check=False) is not None:
        # A new branch is also an ancestor of its base, so look at where it started.
        log = (git("reflog", "show", "--format=%H", f"refs/heads/{branch}", cwd=main, check=False) or "").split()
        if not log:
            return "unknown", "no history to tell merged from unstarted"
        return ("unstarted", "no commits yet") if log[-1] == head else ("yes", f"in {base}")
    # A squash merge leaves no trace in git, so ask GitHub.
    try:
        result = subprocess.run(
            ["gh", "pr", "list", "--head", branch, "--state", "merged", "--json", "number,headRefOid,baseRefName"],
            cwd=main, capture_output=True, text=True, timeout=30)
        prs = json.loads(result.stdout) if result.returncode == 0 else None
    except (OSError, ValueError, subprocess.TimeoutExpired):
        prs = None
    if prs is None:
        return "unknown", "not merged in git, and GitHub could not be asked about a squash merge"
    if not prs:
        return "no", "no merged pull request"
    for pr in prs:
        if pr["headRefOid"] == head and base in (pr["baseRefName"], f"origin/{pr['baseRefName']}"):
            return "yes", f"PR #{pr['number']}"
    return "unknown", f"PR #{prs[0]['number']} merged, but not this exact commit into {base}"


def inspect(cwd):
    rows = worktrees(cwd)
    main = rows[0]["path"]
    base = default_base(main)
    here = git("rev-parse", "--show-toplevel", cwd=cwd, check=False)

    def describe(row):
        path = Path(row["path"])
        row.update(main=row["path"] == main, current=row["path"] == here,
                   standard=path.parent == standard_root(main), ignored=[])
        if not path.exists():
            row["state"] = "missing"
        else:
            status = git("status", "--porcelain", "--ignored", cwd=path, check=False)
            lines = (status or "").splitlines()
            row["ignored"] = [line[3:] for line in lines if line.startswith("!! ")]
            changed = status is None or len(lines) > len(row["ignored"])
            row["state"] = "changed" if changed else "clean"
        row["merged"], row["why"] = ("-", "main worktree") if row["main"] else merged(row, main, base)
        row["removable"] = (row["state"] == "clean" and row["merged"] == "yes"
                            and not (row["main"] or row["current"] or row["locked"]))
        return row

    with ThreadPoolExecutor(8) as pool:
        return list(pool.map(describe, rows))


def show_list(rows):
    for row in rows:
        flags = [row["state"], f"merged: {row['merged']} ({row['why']})"]
        flags += ["locked"] if row["locked"] else []
        flags += [] if row["standard"] or row["main"] else ["outside the standard location"]
        print(f"{row['path']}\n    {row['branch'] or 'detached'} | {' | '.join(flags)}")


def clean(remove, cwd):
    rows = inspect(cwd)
    if not remove:
        offered = [r for r in rows if r["removable"]]
        if not offered:
            print("Nothing to clean: no worktree is both clean and merged.")
            return
        print("Clean and merged. Nothing has been removed.")
        for row in offered:
            print(f"{row['path']}\n    {row['branch']} | {row['why']}")
            if row["ignored"]:
                print(f"    ignored files that would be deleted: {', '.join(row['ignored'])}")
        return
    main = rows[0]["path"]
    by_path = {str(Path(r["path"]).resolve()): r for r in rows}
    chosen = []
    for path in remove:
        row = by_path.get(str(Path(cwd, path).resolve()))
        if not row:
            raise Failure(f"{path} is not a worktree of this repo. Nothing was removed.")
        if not row["removable"]:
            why = "main" if row["main"] else "in use here" if row["current"] else "locked" if row["locked"] else \
                f"{row['state']}, merged: {row['merged']} ({row['why']})"
            raise Failure(f"{path} is not safe to remove: {why}. Nothing was removed.")
        chosen.append(row)
    for row in chosen:
        git("worktree", "remove", row["path"], cwd=main)
        print(f"Removed {row['path']} (branch {row['branch']} kept)")


# --- Claude Code's own worktree hooks ----------------------------------------


def hook_create(event):
    cwd, name = event["cwd"], event["name"]
    main = worktrees(cwd)[0]["path"]
    path = str(standard_root(main) / name)
    if path not in [r["path"] for r in worktrees(cwd)]:
        path, main = add(name, None, cwd)
    run_setup(path, main)
    return path


def hook_remove(event):
    main = worktrees(event["cwd"])[0]["path"]
    # Without --force, git refuses if there is uncommitted work.
    git("worktree", "remove", event["worktree_path"], cwd=main)


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    p = commands.add_parser("create", help="create or reuse the worktree for an issue, and print its path")
    p.add_argument("issue")
    p.add_argument("slug", nargs="?", help="short name; needed only when creating")
    p.add_argument("--base", help="start point (default: the remote's default branch)")
    p.add_argument("--fresh", action="store_true", help="refuse to reuse a worktree")
    p.add_argument("--no-setup", action="store_true", help="skip worktree.setup; ralph runs it itself, contained")
    p = commands.add_parser("list", help="show every worktree of this repo")
    p.add_argument("--json", action="store_true")
    p = commands.add_parser("clean", help="show worktrees that are safe to remove")
    p.add_argument("--remove", nargs="+", metavar="PATH", help="remove these, after checking them again")
    commands.add_parser("hook-create", help="for Claude Code's WorktreeCreate hook")
    commands.add_parser("hook-remove", help="for Claude Code's WorktreeRemove hook")
    args = parser.parse_args()
    cwd = os.getcwd()
    try:
        if args.command == "create":
            print(create(args.issue, args.slug, args.base, cwd, not args.no_setup, args.fresh))
        elif args.command == "list":
            rows = inspect(cwd)
            print(json.dumps(rows, indent=2)) if args.json else show_list(rows)
        elif args.command == "clean":
            clean(args.remove, cwd)
        elif args.command == "hook-create":
            print(hook_create(json.load(sys.stdin)))
        else:
            hook_remove(json.load(sys.stdin))
    except Failure as error:
        sys.exit(f"worktree: {error}")


if __name__ == "__main__":
    main()
