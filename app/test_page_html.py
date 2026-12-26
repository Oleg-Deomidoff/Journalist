# SPDX-License-Identifier: AGPL-3.0-only
"""journal.html — its preload block is what its files say now."""

from __future__ import annotations

from pathlib import Path

import gannet
from gannet.tools.page_preload import rewrite_preload_block

PAGE = Path(__file__).parent.parent / "http/static/journal.html"


def test_the_preload_block_is_up_to_date():
    text = PAGE.read_text()
    roots = (Path(gannet.__file__).parent / "js", PAGE.parent)  # the order journalist.service serves them in
    assert rewrite_preload_block(text, roots) == text, "stale: run make preload"
