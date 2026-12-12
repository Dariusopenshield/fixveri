"""Chat delivery retries: a refused delivery (ASI:One answered 429 on 12 Dec 2026) is retried in order."""

from __future__ import annotations

import asyncio
import inspect
import itertools
import logging
import secrets
import socket
import threading
from collections.abc import Callable
from typing import Any

import pytest
import uagents.context
from uagents import Agent, Model
from uagents_core.contrib.protocols.chat import ChatAcknowledgement, ChatMessage, TextContent
from uagents_core.types import DeliveryStatus, MsgStatus

from app.agent.main import RETRY_DELAYS_S, SEND_TIMEOUT_DETAIL, Courier, _jitter, build_agent

USER = "agent1quserxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx"
OTHER = "agent1qotherxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx"


def _status(ok: bool, to: str, detail: str | None = None) -> MsgStatus:
    return MsgStatus(status=DeliveryStatus.DELIVERED if ok else DeliveryStatus.FAILED,
                     detail=detail or ("ok" if ok else "Message delivery failed"), destination=to, endpoint="")


class FlakyContext:
    """Refuses the first `failures` attempts per recipient (like a 429), then delivers."""

    def __init__(self, failures: dict[str, int] | None = None, *, raise_instead: bool = False,
                 yields: bool = False) -> None:
        self.failures = dict(failures or {})
        self.raise_instead = raise_instead
        self.yields = yields  # wait on the event loop mid-send, as a real HTTP request does
        self.attempts: list[tuple[str, Any]] = []
        self.delivered: list[tuple[str, Any]] = []

    async def send(self, to: str, msg: Any) -> MsgStatus:
        self.attempts.append((to, msg))
        if self.yields:
            await asyncio.sleep(0)
        if self.failures.get(to, 0) > 0:
            self.failures[to] -= 1
            if self.raise_instead:
                raise RuntimeError("transport error")
            return _status(False, to)
        self.delivered.append((to, msg))
        return _status(True, to)


class GatedContext(FlakyContext):
    """Like FlakyContext, but an attempt to send `held` waits until `gate` is set."""

    def __init__(self, failures: dict[str, int] | None = None, *, held: Any) -> None:
        super().__init__(failures)
        self.held = held
        self.gate = asyncio.Event()
        self.holding = asyncio.Event()

    async def send(self, to: str, msg: Any) -> MsgStatus:
        if msg == self.held:
            self.holding.set()
            await self.gate.wait()
        return await super().send(to, msg)


class TimingOutContext(FlakyContext):
    """Answers every attempt the way uagents does when it stops waiting for its dispenser."""

    async def send(self, to: str, msg: Any) -> MsgStatus:
        self.attempts.append((to, msg))
        return _status(False, to, SEND_TIMEOUT_DETAIL)


def _courier(jitter: Callable[[float], float] = lambda _d: 0.0) -> tuple[Courier, list[float]]:
    slept: list[float] = []

    async def fake_sleep(delay: float) -> None:
        slept.append(delay)
        await asyncio.sleep(0)

    return Courier(sleep=fake_sleep, jitter=jitter), slept


def test_drain_returns_when_a_finished_task_has_not_run_its_done_callback_yet() -> None:
    # Python 3.12: asyncio.gather over tasks that are all done completes without yielding to the event loop, so a
    # drain() that relied on the done-callbacks alone spun forever. It runs on a thread so that a regression fails.
    async def run() -> None:
        courier, _ = _courier()
        task = asyncio.create_task(asyncio.sleep(0))
        await asyncio.sleep(0.01)  # the task is done
        courier.tasks.add(task)
        task.add_done_callback(courier.tasks.discard)  # scheduled, not run yet
        await courier.drain()
        assert not courier.tasks

    outcome: list[BaseException | None] = []

    def target() -> None:
        try:
            asyncio.run(run())
            outcome.append(None)
        except BaseException as err:  # noqa: BLE001 - handed to the test thread below
            outcome.append(err)

    worker = threading.Thread(target=target, daemon=True)
    worker.start()
    worker.join(timeout=10)
    assert not worker.is_alive(), "drain() kept spinning"
    assert outcome == [None]


def test_a_delivered_message_is_sent_once_without_waiting() -> None:
    async def run() -> None:
        courier, slept = _courier()
        ctx = FlakyContext()
        await courier.send(ctx, USER, "hello")
        await courier.drain()
        assert ctx.attempts == [(USER, "hello")] and slept == [] and courier.lanes == {}

    asyncio.run(run())


def test_a_refused_message_is_retried_and_later_messages_keep_their_order(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO, logger="shipcheck.agent")

    async def run() -> None:
        courier, slept = _courier()
        ctx = FlakyContext({USER: 2})
        await courier.send(ctx, USER, "reply-1")  # refused inline, goes to the retry queue
        await courier.send(ctx, USER, "reply-2")  # queued behind it, never overtakes
        await courier.send(ctx, OTHER, "other")   # another chat is not held up
        assert ctx.delivered == [(OTHER, "other")]
        await courier.drain()
        assert [m for to, m in ctx.delivered if to == USER] == ["reply-1", "reply-2"]
        assert slept == list(RETRY_DELAYS_S[:2])
        assert courier.lanes == {}

    asyncio.run(run())
    late = [r.getMessage() for r in caplog.records if "on attempt" in r.getMessage()]
    assert late == [f"delivered to {USER[:20]} on attempt 3"]  # reply-1 only; reply-2 went through first time


def test_a_message_that_never_gets_through_is_given_up_and_the_queue_moves_on(
        caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO, logger="shipcheck.agent")

    async def run() -> None:
        courier, slept = _courier()
        ctx = FlakyContext({USER: len(RETRY_DELAYS_S) + 1})
        await courier.send(ctx, USER, "lost")
        await courier.send(ctx, USER, "next")
        await courier.drain()
        assert [m for _, m in ctx.attempts].count("lost") == len(RETRY_DELAYS_S) + 1
        assert ctx.delivered == [(USER, "next")]
        assert slept == list(RETRY_DELAYS_S)
        await courier.send(ctx, USER, "later")  # nothing waiting any more: back to inline delivery
        assert ctx.delivered[-1] == (USER, "later") and courier.lanes == {}

    asyncio.run(run())
    gave_up = [r.getMessage() for r in caplog.records if "gave up" in r.getMessage()]
    assert gave_up == [f"gave up on a message to {USER[:20]} after {len(RETRY_DELAYS_S) + 1} attempts"]


def test_a_raising_send_counts_as_a_failed_attempt() -> None:
    async def run() -> None:
        courier, _ = _courier()
        ctx = FlakyContext({USER: 1}, raise_instead=True)
        await courier.send(ctx, USER, "hi")
        await courier.drain()
        assert ctx.delivered == [(USER, "hi")] and len(ctx.attempts) == 2

    asyncio.run(run())


def test_a_timed_out_attempt_is_not_retried_because_uagents_still_sends_it() -> None:
    async def run() -> None:
        courier, slept = _courier()
        ctx = TimingOutContext()
        await courier.send(ctx, USER, "reply-1")
        await courier.send(ctx, USER, "reply-2")
        await courier.drain()
        assert [m for _, m in ctx.attempts] == ["reply-1", "reply-2"] and slept == [] and courier.lanes == {}

    asyncio.run(run())


def test_the_timeout_detail_matches_the_installed_sdk() -> None:
    assert f'"{SEND_TIMEOUT_DETAIL}"' in inspect.getsource(uagents.context)


def test_a_reply_and_a_report_sent_at_the_same_moment_are_both_delivered_once_in_order() -> None:
    # Review finding (12 Dec 2026): when both were refused while in flight, one was lost and the other sent twice.
    # The recipient is claimed before the first attempt, so the report waits behind the reply in one lane.
    async def run() -> None:
        courier, _ = _courier()
        ctx = FlakyContext({USER: 3}, yields=True)
        await asyncio.gather(courier.send(ctx, USER, "reply"), courier.send(ctx, USER, "report"))
        await courier.drain()
        assert [m for _, m in ctx.attempts] == ["reply", "reply", "reply", "reply", "report"]
        assert [m for _, m in ctx.delivered] == ["reply", "report"]
        assert courier.lanes == {} and not courier.tasks

    asyncio.run(run())


def test_a_reply_sent_while_another_is_in_flight_follows_it() -> None:
    async def run() -> None:
        courier, slept = _courier()
        ctx = FlakyContext(yields=True)
        await asyncio.gather(courier.send(ctx, USER, "report"), courier.send(ctx, USER, "reply"))
        await courier.drain()
        assert [m for _, m in ctx.delivered] == ["report", "reply"] and slept == [] and courier.lanes == {}

    asyncio.run(run())


def test_a_cancelled_first_attempt_releases_the_recipient() -> None:
    # uagents cancels a running handler when the agent stops, then still handles the messages queued for it.
    async def run() -> None:
        courier, _ = _courier()
        ctx = GatedContext(held="reply-1")  # the attempt to send reply-1 never finishes
        first = asyncio.create_task(courier.send(ctx, USER, "reply-1"))
        await ctx.holding.wait()
        await courier.send(ctx, USER, "reply-2")  # queued behind the attempt in flight
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        await courier.drain()
        await courier.send(ctx, USER, "reply-3")  # the recipient is free again: sent at once
        assert [m for _, m in ctx.delivered] == ["reply-2", "reply-3"] and courier.lanes == {}

        lone_ctx = GatedContext(held="lone")      # nothing queued behind it
        lone = asyncio.create_task(courier.send(lone_ctx, OTHER, "lone"))
        await lone_ctx.holding.wait()
        lone.cancel()
        with pytest.raises(asyncio.CancelledError):
            await lone
        assert courier.lanes == {} and not courier.tasks

    asyncio.run(run())


def test_each_queued_message_is_retried_through_the_context_it_was_sent_from() -> None:
    async def run() -> None:
        courier, _ = _courier()
        chat_ctx, push_ctx = FlakyContext({USER: 1}), FlakyContext()
        await courier.send(chat_ctx, USER, "reply")   # refused: the retry queue starts from the chat handler
        await courier.send(push_ctx, USER, "report")  # queued behind it from the result push
        await courier.drain()
        assert chat_ctx.delivered == [(USER, "reply")] and push_ctx.delivered == [(USER, "report")]

    asyncio.run(run())


def test_one_retry_lands_just_after_a_minute_and_the_last_within_about_two_minutes() -> None:
    # 12 Dec 2026: ASI:One accepted about one message per recipient a minute, and refusals did not push that back.
    assert RETRY_DELAYS_S == (5.0, 15.0, 42.0, 60.0)
    reached = list(itertools.accumulate(RETRY_DELAYS_S))
    assert sum(1 for t in reached if t < 60.0) <= 2          # with the inline attempt, three at most in the first minute
    assert any(60.0 < t <= 66.0 for t in reached)            # one just after the minute (jitter only adds time)
    assert reached[-1] >= 100.0 and reached[-1] * 1.15 <= 150.0  # the last within about two minutes, jitter included


def test_a_refused_acknowledgement_does_not_hold_up_the_reply() -> None:
    async def run() -> None:
        courier, slept = _courier()
        ctx = FlakyContext({USER: 1})
        await courier.send(ctx, USER, "ack", retry=False)   # refused: dropped, no retry queue
        assert ctx.attempts == [(USER, "ack")] and courier.lanes == {} and slept == []
        await courier.send(ctx, USER, "reply")              # goes straight through, no waiting
        await courier.drain()
        assert ctx.delivered == [(USER, "reply")] and slept == []

    asyncio.run(run())


def test_an_acknowledgement_is_skipped_while_replies_wait_for_a_retry() -> None:
    async def run() -> None:
        courier, slept = _courier()
        ctx = FlakyContext({USER: 1})
        await courier.send(ctx, USER, "reply-1")             # refused inline: replies now wait for a retry
        await courier.send(ctx, USER, "ack-2", retry=False)  # skipped: it would take the waiting reply's slot
        await courier.send(ctx, USER, "reply-2")             # queued behind reply-1
        await courier.drain()
        assert [m for _, m in ctx.delivered] == ["reply-1", "reply-2"]
        assert "ack-2" not in [m for _, m in ctx.attempts] and slept == [RETRY_DELAYS_S[0]]
        await courier.send(ctx, USER, "ack-3", retry=False)  # nothing waiting any more: sent at once
        assert ctx.delivered[-1] == (USER, "ack-3")

    asyncio.run(run())


def test_acknowledgements_resume_once_the_refused_reply_is_delivered() -> None:
    async def run() -> None:
        courier, _ = _courier()
        ctx = GatedContext({USER: 1}, held="reply-2")
        await courier.send(ctx, USER, "reply-1")            # refused inline: replies wait for a retry
        await courier.send(ctx, USER, "reply-2")            # queued behind it
        await ctx.holding.wait()                            # reply-1 got through on its retry; reply-2 is in flight
        await courier.send(ctx, USER, "ack", retry=False)   # no refusal outstanding any more: sent, not skipped
        ctx.gate.set()
        await courier.drain()
        assert [m for _, m in ctx.delivered] == ["reply-1", "ack", "reply-2"]

    asyncio.run(run())


def test_an_acknowledgement_is_sent_while_another_message_is_only_in_flight() -> None:
    async def run() -> None:
        courier, _ = _courier()
        ctx = FlakyContext(yields=True)
        await asyncio.gather(courier.send(ctx, USER, "report"), courier.send(ctx, USER, "ack", retry=False))
        assert sorted(m for _, m in ctx.delivered) == ["ack", "report"] and courier.lanes == {}

    asyncio.run(run())


def test_each_wait_adds_jitter_scaled_to_its_own_delay() -> None:
    async def run() -> None:
        courier, slept = _courier(jitter=lambda d: d / 10)
        ctx = FlakyContext({USER: len(RETRY_DELAYS_S)})
        await courier.send(ctx, USER, "hi")
        await courier.drain()
        assert slept == [d + d / 10 for d in RETRY_DELAYS_S] and ctx.delivered == [(USER, "hi")]

    asyncio.run(run())


@pytest.mark.parametrize("delay", [5.0, 60.0])
def test_default_jitter_is_up_to_fifteen_percent_of_each_delay(delay: float) -> None:
    values = [_jitter(delay) for _ in range(400)]
    assert all(0.0 <= v <= 0.15 * delay for v in values)
    assert min(values) < 0.05 * delay and max(values) > 0.10 * delay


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
        assert ctx.sent == ["x"] and slept == [] and courier.lanes == {}

    asyncio.run(run())


# --- the agent's own handlers, wired by build_agent ------------------------------------------------------------


class StubEngine:
    """The ChatEngine members build_agent's handlers use."""

    def __init__(self, notes: list[tuple[str, str, str]] | None = None) -> None:
        self.notes = list(notes or [])
        self.marked: list[str] = []
        self.watch: FlakyContext | None = None  # when set, record how many sends it had seen at each mark
        self.attempts_when_marked: list[int] = []

    def welcome(self) -> list[str]:
        return ["welcome"]

    def handle(self, sender: str, text: str, msg_id: str) -> list[str]:
        return [f"reply to {text}"]

    def pending_notifications(self) -> list[tuple[str, str, str]]:
        return [n for n in self.notes if n[0] not in self.marked]

    def mark_notified(self, job_id: str) -> None:
        self.marked.append(job_id)
        if self.watch is not None:
            self.attempts_when_marked.append(len(self.watch.attempts))


class AckRefusingContext(FlakyContext):
    """Refuses every acknowledgement and delivers everything else."""

    async def send(self, to: str, msg: Any) -> MsgStatus:
        self.attempts.append((to, msg))
        if isinstance(msg, ChatAcknowledgement):
            return _status(False, to)
        self.delivered.append((to, msg))
        return _status(True, to)


class FirstReplyRefusingContext(FlakyContext):
    """Delivers acknowledgements and refuses the first chat message."""

    async def send(self, to: str, msg: Any) -> MsgStatus:
        self.attempts.append((to, msg))
        if isinstance(msg, ChatMessage) and not any(isinstance(m, ChatMessage) for _, m in self.attempts[:-1]):
            return _status(False, to)
        self.delivered.append((to, msg))
        return _status(True, to)


async def _no_manifest(_self: Agent, *_args: Any, **_kwargs: Any) -> None:
    """Stands in for Agent.publish_manifest, which would POST the protocol manifest to agentverse.ai."""


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _wired(engine: StubEngine, courier: Courier,
           monkeypatch: pytest.MonkeyPatch) -> tuple[asyncio.AbstractEventLoop, Any, Any]:
    monkeypatch.setattr(Agent, "publish_manifest", _no_manifest)  # the tests never reach the network
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    agent = build_agent(engine, name="fixveri-courier-test", seed="fixveri-test-" + secrets.token_hex(24),  # type: ignore[arg-type]
                        port=_free_port(), mailbox=False, notify_period_s=0.5, courier=courier)
    on_chat = agent._signed_message_handlers[Model.build_schema_digest(ChatMessage)]
    push = next(func for func, period in agent._protocol._interval_handlers if period == 0.5)
    return loop, on_chat, push


def test_the_chat_handler_sends_the_reply_at_once_when_its_acknowledgement_is_refused(
        monkeypatch: pytest.MonkeyPatch) -> None:
    courier, slept = _courier()
    loop, on_chat, _ = _wired(StubEngine(), courier, monkeypatch)
    try:
        ctx = AckRefusingContext()
        loop.run_until_complete(on_chat(ctx, USER, ChatMessage(content=[TextContent(text="demo")])))
        assert [type(m) for _, m in ctx.attempts] == [ChatAcknowledgement, ChatMessage]  # one ack, then the reply
        assert [m.text() for _, m in ctx.delivered] == ["reply to demo"]
        assert courier.lanes == {} and slept == []  # the refused acknowledgement was neither queued nor retried
    finally:
        asyncio.set_event_loop(None)
        loop.close()


def test_the_chat_handler_retries_a_refused_reply(monkeypatch: pytest.MonkeyPatch) -> None:
    courier, slept = _courier()
    loop, on_chat, _ = _wired(StubEngine(), courier, monkeypatch)
    try:
        ctx = FirstReplyRefusingContext()
        loop.run_until_complete(on_chat(ctx, USER, ChatMessage(content=[TextContent(text="demo")])))
        loop.run_until_complete(courier.drain())
        assert [type(m) for _, m in ctx.attempts] == [ChatAcknowledgement, ChatMessage, ChatMessage]
        assert [m.text() for _, m in ctx.delivered if isinstance(m, ChatMessage)] == ["reply to demo"]
        assert slept == [RETRY_DELAYS_S[0]] and courier.lanes == {}
    finally:
        asyncio.set_event_loop(None)
        loop.close()


def test_a_refused_report_push_is_retried_and_the_job_marked_once(monkeypatch: pytest.MonkeyPatch) -> None:
    courier, slept = _courier()
    engine = StubEngine(notes=[("job_1", USER, "the report")])
    loop, _, push = _wired(engine, courier, monkeypatch)
    try:
        ctx = FlakyContext({USER: 1})
        engine.watch = ctx
        loop.run_until_complete(push(ctx))
        assert engine.marked == ["job_1"]  # marked once, and only after the report was attempted
        assert len(engine.attempts_when_marked) == 1 and engine.attempts_when_marked[0] >= 1
        loop.run_until_complete(courier.drain())
        assert [m.text() for _, m in ctx.delivered] == ["the report"] and slept == [RETRY_DELAYS_S[0]]
        loop.run_until_complete(push(ctx))  # never pushed again
        assert len(ctx.attempts) == 2
    finally:
        asyncio.set_event_loop(None)
        loop.close()
