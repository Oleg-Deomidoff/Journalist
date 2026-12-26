# SPDX-License-Identifier: AGPL-3.0-only
"""rename_spam_level.py — run once, the service stopped: channels.db3's level spam becomes noise."""

from __future__ import annotations

from journalist.channels import ChannelsDB
from journalist.source import NOISE_LEVEL


def main() -> None:
    with ChannelsDB().writing() as db:
        renamed = db.execute("UPDATE levels SET id = ?, title = 'Noise' WHERE id = 'spam'", (NOISE_LEVEL,)).rowcount
        if renamed != 1:
            raise ValueError(f"{renamed} levels named spam, not 1")
        moved = db.execute("UPDATE channels SET level = ? WHERE level = 'spam'", (NOISE_LEVEL,)).rowcount
    print(f"level spam is noise now, {moved} channels moved")


if __name__ == "__main__":
    main()
