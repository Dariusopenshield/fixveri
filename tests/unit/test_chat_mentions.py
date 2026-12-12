"""ASI:One puts the @mention that addressed the agent into the message text; commands must still match."""

from __future__ import annotations

import pytest

from app.agent.chat import strip_mentions
from app.brand import AGENT_HANDLE

ADDRESS = "agent1q2uzh2gfnkeauuspjdxx2er94ruadg7ptthvc055gpczg4p99z3x6hgp4j0"
HANDLE = AGENT_HANDLE or "fixveri"


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (f"@{ADDRESS} demo", "demo"),  # exactly what ASI:One delivered on 12 Dec 2026
        (f"@{HANDLE} demo", "demo"),
        (f"@{HANDLE.upper()}: confirm", "confirm"),
        (f"@{HANDLE}, prompt C5", "prompt C5"),
        (f"demo @{HANDLE}", "demo"),
        (f"@{HANDLE}", ""),
        (f"@{ADDRESS}\ncheck https://site.example", "check https://site.example"),
        (f"@{ADDRESS} @{HANDLE} fix demo", "fix demo"),
    ],
)
def test_mentions_of_this_agent_are_removed(raw: str, expected: str) -> None:
    assert strip_mentions(raw) == expected


@pytest.mark.parametrize(
    "raw",
    [
        "demo",
        "fix  demo",  # text without a mention is returned exactly as it came
        f"check https://example.com/@{HANDLE}",  # inside a URL, not a word of its own
        f"mail me at someone@{HANDLE}.com",  # inside an email address
        f"@{HANDLE}-bot demo",  # a different handle that merely starts with ours
        "@someone-else demo",  # other handles are not ours to remove
    ],
)
def test_other_text_is_left_untouched(raw: str) -> None:
    assert strip_mentions(raw) == raw
