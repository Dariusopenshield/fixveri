"""Through the real engine: an ASI:One-style @mention in front of each command still drives the demo flow."""

from __future__ import annotations

from app.brand import AGENT_HANDLE

ADDRESS = "agent1q2uzh2gfnkeauuspjdxx2er94ruadg7ptthvc055gpczg4p99z3x6hgp4j0"
PRINCIPAL = "agent1qmentiontestownerxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx"


def test_mentioned_demo_and_confirm_reach_the_commands(stack) -> None:
    eng = stack.engine
    plan = eng.handle(PRINCIPAL, f"@{ADDRESS} demo", "mention-1")
    assert plan and "Demo on a synthetic" in plan[0] and "confirm" in plan[0].lower()
    queued = eng.handle(PRINCIPAL, f"@{AGENT_HANDLE or 'fixveri'} confirm", "mention-2")
    assert queued and "Queued" in queued[0]
