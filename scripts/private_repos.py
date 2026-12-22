#!/usr/bin/env python3
"""Clone or update your private strategy repos.

The public repo never names anyone's private repos. Each person lists their
own in ``private_repos.local`` at the repo root, a git-ignored file. Each line
gives a folder name and a git URL, and optionally a branch::

    # folder            url                                          [branch]
    private             git@github.com:you/your-strategies-repo.git
    private_bonds       git@github.com:you/another-private-repo.git  main

Every folder name must start with ``private`` and be a valid Python identifier
(letters, digits, underscores). Each repo is cloned to
``custom_strategies/<folder>/``, which is git-ignored, and the registry loads
it automatically.

Usage::

    python scripts/private_repos.py           # clone missing repos, pull the rest
    python scripts/private_repos.py --list    # show configured repos and their state

If any folder can't be cloned or pulled, the last line names the failed
folders and the exit code is 1.
"""
from __future__ import annotations

import argparse
import os
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CONFIG_FILE = os.path.join(ROOT, "private_repos.local")
MOUNT_DIR = os.path.join(ROOT, "custom_strategies")
PREFIX = "private"


def parse_config(path: str) -> list[tuple[str, str, str | None]]:
    """Return ``(folder, url, branch)`` for each entry; raise ValueError on a bad line."""
    entries: list[tuple[str, str, str | None]] = []
    seen: set[str] = set()
    try:
        # utf-8-sig also accepts the BOM PowerShell's -Encoding UTF8 writes.
        with open(path, encoding="utf-8-sig") as fh:
            lines = fh.readlines()
    except UnicodeDecodeError:
        raise ValueError(
            f"{path}: not UTF-8 text. PowerShell's '>' and Out-File write UTF-16; "
            "save it as UTF-8 instead, e.g. "
            "Set-Content private_repos.local \"private <url>\""
        ) from None
    for lineno, line in enumerate(lines, 1):
        line = line.split("#", 1)[0].strip()
        if not line:
            continue
        parts = line.split()
        if len(parts) not in (2, 3):
            raise ValueError(f"{path}:{lineno}: expected 'folder url [branch]'")
        folder, url = parts[0], parts[1]
        branch = parts[2] if len(parts) == 3 else None
        if not folder.startswith(PREFIX) or not folder.isidentifier():
            raise ValueError(
                f"{path}:{lineno}: folder {folder!r} must start with {PREFIX!r} "
                "and use only letters, digits and underscores"
            )
        if url.startswith("-"):
            raise ValueError(f"{path}:{lineno}: url {url!r} must not start with '-'")
        if branch is not None and branch.startswith("-"):
            raise ValueError(f"{path}:{lineno}: branch {branch!r} must not start with '-'")
        if folder in seen:
            raise ValueError(f"{path}:{lineno}: folder {folder!r} is listed twice")
        seen.add(folder)
        entries.append((folder, url, branch))
    return entries


def _git(args: list[str], cwd: str | None = None) -> int:
    # git writes straight to the terminal or log, but print() output waits in
    # Python's buffer when stdout is a file or pipe (CI, `> log`). Flush it
    # first, so each [folder] label comes before git's output for it.
    sys.stdout.flush()
    return subprocess.call(["git", *args], cwd=cwd)


def current_branch(dest: str) -> str | None:
    """The checked-out branch in *dest*, or None when HEAD is detached."""
    out = subprocess.run(
        ["git", "symbolic-ref", "--quiet", "--short", "HEAD"],
        cwd=dest, capture_output=True, encoding="utf-8", errors="replace", timeout=60,
    )
    if out.returncode != 0:
        return None
    return out.stdout.strip() or None


def sync(entries: list[tuple[str, str, str | None]]) -> int:
    failed: list[str] = []
    for folder, url, branch in entries:
        dest = os.path.join(MOUNT_DIR, folder)
        if os.path.isdir(os.path.join(dest, ".git")) or os.path.isfile(os.path.join(dest, ".git")):
            on = current_branch(dest)
            if on is None:
                print(f"[{folder}] HEAD is detached; check out a branch first "
                      f"(git -C \"{dest}\" checkout {branch or 'main'}). Skipping.")
                rc = 1
            elif branch and on != branch:
                print(f"[{folder}] on branch {on!r} but private_repos.local says "
                      f"{branch!r}; switch with 'git -C \"{dest}\" checkout {branch}' "
                      "or change the file. Skipping.")
                rc = 1
            else:
                print(f"[{folder}] pulling {on}")
                rc = _git(["pull", "--ff-only"], cwd=dest)
        elif os.path.exists(dest) and os.listdir(dest):
            print(f"[{folder}] {dest} exists and is not a git clone; skipping")
            rc = 1
        else:
            print(f"[{folder}] cloning")
            args = ["clone"]
            if branch:
                args += ["--branch", branch]
            rc = _git(args + ["--", url, dest])
        if rc != 0:
            failed.append(folder)
    if failed:
        print(f"failed: {', '.join(failed)}")
    return len(failed)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--list", action="store_true", help="show configured repos and whether each is cloned")
    args = ap.parse_args(argv)

    if not os.path.isfile(CONFIG_FILE):
        print(f"No {os.path.basename(CONFIG_FILE)} found. Create it at the repo root; "
              "see docs/external_strategies.md for the format.")
        return 1
    try:
        entries = parse_config(CONFIG_FILE)
    except ValueError as exc:
        print(exc)
        return 1

    if args.list:
        for folder, _url, branch in entries:
            state = "cloned" if os.path.exists(os.path.join(MOUNT_DIR, folder, ".git")) else "missing"
            print(f"{folder:24} {state:8} {branch or ''}")
        return 0
    return 1 if sync(entries) else 0


if __name__ == "__main__":
    sys.exit(main())
