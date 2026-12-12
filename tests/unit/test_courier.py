"""Chat delivery retries: a refused delivery (ASI:One answered 429 on 12 Dec 2026) is retried in order."""

from __future__ import annotations

import asyncio
from typing import Any

from uagents_core.types import DeliveryStatus, MsgStatus

from app.agent.main import RETRY_DELAYS_S, Courier

USER = "agent1quserxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx"
OTHER = "agent1qotherxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx"


def _status(ok: bool, to: str) -> MsgStatus:
    return MsgStatus(status=DeliveryStatus.DELIVERED if ok else DeliveryStatus.FAILED,
                     detail="ok" if ok else "Message delivery failed", destination=to, endpoint="")


class FlakyContext:
    """Refuses the first `failures` attempts per recipient (like a 429), then delivers."""

    def __init__(self, failures: dict[str, int] | None = None, *, raise_instead: bool = False) -> None:
        self.failures = dict(failures or {})
        self.raise_instead = raise_instead
        self.attempts: list[tuple[str, Any]] = []
        self.delivered: list[tuple[str, Any]] = []

    async def send(self, to: str, msg: Any) -> MsgStatus:
        self.attempts.append((to, msg))
        if self.failures.get(to, 0) > 0:
            self.failures[to] -= 1
            if self.raise_instead:
                raise RuntimeError("transport error")
            return _status(False, to)
        self.delivered.append((to, msg))
        return _status(True, to)


def _courier() -> tuple[Courier, list[float]]:
    slept: list[float] = []

    async def fake_sleep(delay: float) -> None:
        slept.append(delay)
        await asyncio.sleep(0)

    return Courier(sleep=fake_sleep), slept


def test_a_delivered_message_is_sent_once_without_waiting() -> None:
    async def run() -> None:
        courier, slept = _courier()
        ctx = FlakyContext()
        await courier.send(ctx, USER, "hello")
        await courier.drain()
        assert ctx.attempts == [(USER, "hello")] and slept == [] and courier.queues == {}

    asyncio.run(run())


def test_a_refused_message_is_retried_and_later_messages_keep_their_order() -> None:
    async def run() -> None:
        courier, slept = _courier()
        ctx = FlakyContext({USER: 2})
        await courier.send(ctx, USER, "ack")      # refused inline, goes to the retry queue
        await courier.send(ctx, USER, "reply")    # queued behind it, never overtakes
        await courier.send(ctx, OTHER, "other")   # another chat is not held up
        assert ctx.delivered == [(OTHER, "other")]
        await courier.drain()
        assert [m for to, m in ctx.delivered if to == USER] == ["ack", "reply"]
        assert slept == list(RETRY_DELAYS_S[:2])
        assert courier.queues == {}

    asyncio.run(run())


def test_a_message_that_never_gets_through_is_given_up_and_the_queue_moves_on() -> None:
    async def run() -> None:
        courier, slept = _courier()
        ctx = FlakyContext({USER: len(RETRY_DELAYS_S) + 1})
        await courier.send(ctx, USER, "lost")
        await courier.send(ctx, USER, "next")
        await courier.drain()
        assert [m for _, m in ctx.attempts].count("lost") == len(RETRY_DELAYS_S) + 1
        assert ctx.delivered == [(USER, "next")]
        assert slept == list(RETRY_DELAYS_S)
        await courier.send(ctx, USER, "later")  # the queue is gone: back to inline delivery
        assert ctx.delivered[-1] == (USER, "later") and courier.queues == {}

    asyncio.run(run())


def test_a_raising_send_counts_as_a_failed_attempt() -> None:
    async def run() -> None:
        courier, _ = _courier()
        ctx = FlakyContext({USER: 1}, raise_instead=True)
        await courier.send(ctx, USER, "hi")
        await courier.drain()
        assert ctx.delivered == [(USER, "hi")] and len(ctx.attempts) == 2

    asyncio.run(run())


def test_a_send_that_returns_nothing_counts_as_delivered() -> None:
    class SilentContext:
        def __init__(self) -> None:
            self.sent: list[Any] = []

        async def send(self, to: str, msg: Any) -> None:
            self.sent.append(msg)

    async def run() -> None:
        courier, slept = _courier()
        ctx = SilentContext()
        await courier.send(ctx, USER, "x")
        assert ctx.sent == ["x"] and slept == [] and courier.queues == {}

    asyncio.run(run())
