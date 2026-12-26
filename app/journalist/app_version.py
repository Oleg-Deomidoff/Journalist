# SPDX-License-Identifier: AGPL-3.0-only
"""Which Journalist this is: the release's number and the commit it runs from."""

import os
import subprocess
from functools import cache
from pathlib import Path

APP_VERSION = "0.1.0"  # the release this code is or follows: `make release MSG="v0.1.0: …"`
CHECKOUT_PATH = Path(__file__).resolve().parents[2]


@cache
def read_commit() -> str:
    """The short hash; "-dirty" after it: files changed since. "": neither an image's nor a checkout.
    Read once, at the start: a commit made later is not the code that runs."""
    if commit := os.environ.get("JOURNALIST_COMMIT"):  # the image's build wrote it: no .git in there
        return commit
    if not (CHECKOUT_PATH / ".git").exists():
        return ""
    git = ["git", "-C", str(CHECKOUT_PATH), "describe", "--always", "--dirty", "--exclude=*"]
    return subprocess.run(git, capture_output=True, text=True, check=True).stdout.strip()


def compose_version_line() -> str:
    commit = read_commit()
    return f"Version {APP_VERSION}, commit {commit}" if commit else f"Version {APP_VERSION}"
