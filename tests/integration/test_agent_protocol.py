"""K/L: FIXVERI's real uAgents handlers, driven the way ASI:One drives them.

``build_agent`` registers its Agent Chat Protocol handlers with the real SDK; this test calls exactly those registered
callbacks (looked up by the SDK's schema digest) with a recording context, then runs the real browser job and fires
the registered result-push interval. Transport (mailbox, envelopes) is the SDK's job and is proven live in ASI:One.
"""

from __future__ import annotations

import asyncio
import logging
import secrets
import socket
from typing import Any

import pytest
from uagents import Model
from uagents_core.contrib.protocols.chat import (
    ChatAcknowledgement,
    ChatMessage,
    StartSessionContent,
    TextContent,
)
from uagents_core.identity import Identity

from app.agent.main import build_agent
from app.brand import PRODUCT

pytestmark = pytest.mark.browser


class RecordingContext:
    """The two Context members FIXVERI's handlers use: ``send`` and ``logger``."""

    def __init__(self) -> None:
        self.sent: list[tuple[str, Any]] = []
        self.logger = logging.getLogger("test.fixveri.ctx")

    async def send(self, destination: str, message: Any, **_: Any) -> None:
        self.sent.append((destination, message))


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _texts(ctx: RecordingContext) -> list[str]:
    return [m.text() for _, m in ctx.sent if isinstance(m, ChatMessage)]


def _acked_first(ctx: RecordingContext, user: str, msg: ChatMessage) -> bool:
    dest, first = ctx.sent[0]
    return dest == user and isinstance(first, ChatAcknowledgement) and first.acknowledged_msg_id == msg.msg_id


def test_mailbox_agent_keeps_its_server_and_binds_loopback_only(stack) -> None:
    """Regression: with mailbox=True and no REST route, uagents 0.26.1 drops the server task and the agent exits
    ~1 s after start (seen live). build_agent must leave a REST route so run_async keeps serving, and must bind
    loopback, since a mailbox agent needs no inbound network access."""
    import uagents.asgi

    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    try:
        agent = build_agent(stack.engine, name="fixveri-runtime-test", seed="fixveri-test-" + secrets.token_hex(24),
                            port=_free_port(), mailbox=True, inspector=False)
        assert agent._use_mailbox and agent._rest_handlers, "run_async would drop the server and exit at once"
        assert uagents.asgi.HOST == "127.0.0.1"
    finally:
        loop.close()
        asyncio.set_event_loop(None)


def test_registered_chat_handlers_ack_first_reply_and_push_the_report_once(stack) -> None:
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    try:
        agent = build_agent(stack.engine, name="fixveri-wiring-test", seed="fixveri-test-" + secrets.token_hex(24),
                            port=_free_port(), mailbox=False, notify_period_s=0.5)
        on_chat = agent._signed_message_handlers[Model.build_schema_digest(ChatMessage)]
        assert Model.build_schema_digest(ChatAcknowledgement) in agent._signed_message_handlers
        push = next(func for func, period in agent._protocol._interval_handlers if period == 0.5)
        user = Identity.from_seed("user-" + secrets.token_hex(24), 0).address
        ctx = RecordingContext()

        # A bare session start gets the welcome; every message is acknowledged first.
        start = ChatMessage(content=[StartSessionContent()])
        loop.run_until_complete(on_chat(ctx, user, start))
        assert _acked_first(ctx, user, start)
        assert any(PRODUCT in t for t in _texts(ctx))
        ctx.sent.clear()

        # ASI:One sends the first prompt together with a session start.
        demo = ChatMessage(content=[StartSessionContent(), TextContent(text="demo")])
        loop.run_until_complete(on_chat(ctx, user, demo))
        assert _acked_first(ctx, user, demo)
        assert any("**confirm**" in t for t in _texts(ctx)), _texts(ctx)
        ctx.sent.clear()

        confirm = ChatMessage(content=[TextContent(text="confirm")])
        loop.run_until_complete(on_chat(ctx, user, confirm))
        assert _acked_first(ctx, user, confirm)
        assert _texts(ctx), "confirm must get an immediate reply while the job runs"
        ctx.sent.clear()

        assert stack.run_next() is not None  # the real browser job on the synthetic shop

        loop.run_until_complete(push(ctx))
        pushed = [(dest, m.text()) for dest, m in ctx.sent if isinstance(m, ChatMessage)]
        assert pushed and all(dest == user for dest, _ in pushed), pushed
        report = next(t for _, t in pushed if f"{PRODUCT} report" in t)
        assert "C3" in report and "C5" in report and "FAIL" in report, report
        ctx.sent.clear()

        loop.run_until_complete(push(ctx))  # delivered once, never repeated
        assert ctx.sent == []
    finally:
        asyncio.set_event_loop(None)
        loop.close()
