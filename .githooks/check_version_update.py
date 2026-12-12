#!/usr/bin/env python3
"""Require a higher AIUser version for non-test changes."""

import os
import re
import subprocess
import sys


def git(*args):
    return subprocess.check_output(["git", *args], text=True).strip()


def version(ref):
    source = git("show", f"{ref}:aiuser/core/aiuser.py")
    match = re.search(
        r"""^    __version__\s*=\s*["'](\d+\.\d+\.\d+)["']""", source, re.MULTILINE
    )
    if not match:
        sys.exit(f"Missing or invalid AIUser __version__ at {ref}")
    return tuple(map(int, match[1].split(".")))


def main():
    base = (
        sys.argv[1]
        if len(sys.argv) > 1
        else os.environ.get("PRE_COMMIT_FROM_REF") or "@{upstream}"
    )
    head = os.environ.get("PRE_COMMIT_TO_REF") or "HEAD"
    if not git("diff", "--name-only", base, head, "--", "aiuser/", ":!aiuser/tests/"):
        return

    previous = version(base)
    if version(head) <= previous:
        current = ".".join(map(str, previous))
        sys.exit(f"Increase __version__ in aiuser/core/aiuser.py above {current}.")


if __name__ == "__main__":
    main()
