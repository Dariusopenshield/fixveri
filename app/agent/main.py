"""uAgents wiring: Agent Chat Protocol (ACP) over an Agentverse mailbox (Directive K/L).

Uses only the interfaces verified in the installed SDK (uagents 0.26.1, uagents-core 0.4.12):
uagents_core.contrib.protocols.chat -> ChatMessage, ChatAcknowledgement, TextContent,
StartSessionContent, chat_protocol_spec (AgentChatProtocol 0.3.0); Protocol(spec=...);
agent.include(protocol, publish_manifest=True). Incoming envelopes are signature-verified by the SDK,
so `sender` is a verified agent address (our owner principal).
"""

from __future__ import annotations

import asyncio
import logging
import random
from collections.abc import Awaitable, Callable
from typing import Any

import uagents.asgi as uagents_asgi
from uagents import Agent, Context, Model, Protocol
from uagents_core.contrib.protocols.chat import (
    ChatAcknowledgement,
    ChatMessage,
    StartSessionContent,
    TextContent,
    chat_protocol_spec,
)
from uagents_core.types import DeliveryStatus

from app.agent.chat import ChatEngine
from app.brand import CATEGORY, PRODUCT, SLOGAN

log = logging.getLogger("shipcheck.agent")

# Agentverse rejects a profile description over 300 characters (AgentProfile validation), so keep it short.
AGENT_DESCRIPTION_LIMIT = 300
AGENT_DESCRIPTION = (
    f"{PRODUCT} ({CATEGORY}): {SLOGAN} Read-only, owner-authorised browser checks of your website "
    "(reachability, heading, mobile fit, call to action, destination), plain-English fixes, a copy-ready "
    "repair prompt and a before/after retest."
)

# A mailbox agent receives everything by polling Agentverse, so nothing on the network needs its HTTP port. uagents
# hard-codes 0.0.0.0; bind loopback instead (the one-time inspector registration uses http://127.0.0.1:<port> too).
LOCAL_BIND_HOST = "127.0.0.1"


class Health(Model):
    status: str
    product: str


def _bind_loopback_only() -> None:
    uagents_asgi.HOST = LOCAL_BIND_HOST  # read by ASGIServer.serve() when the server starts


# Waits before each retry of a refused reply, each plus up to 15% random jitter: retries land about 5 s, 20 s, 62 s
# and 2 minutes after the first refusal, and after the last one the reply is given up. ASI:One's refusals on
# 12 Dec 2026 fit about one accepted message per recipient a minute: a refusal came a second or two after the
# previous message to that user was accepted, the next acceptance about 60 s after that one, and refused attempts
# did not push it back. So one retry lands just after a minute; the early ones catch shorter throttles.
RETRY_DELAYS_S: tuple[float, ...] = (5.0, 15.0, 42.0, 60.0)


def _jitter(delay: float) -> float:
    return random.uniform(0.0, 0.15 * delay)


# What uagents 0.26.1 reports when it stops waiting for a send (after 30 s by default). Its dispenser still sends that
# envelope afterwards, so a retry would send the message twice.
SEND_TIMEOUT_DETAIL = "Timeout waiting for response"


async def _attempt(ctx: Any, to: str, msg: Any) -> bool:
    """One delivery attempt; False means refused, so a retry may follow.

    uagents reports an HTTP refusal (such as a 429) as a FAILED status, not an error. A timed-out attempt counts as
    sent: the SDK still sends the envelope after it stops waiting, so a retry could deliver the message twice.
    """
    try:
        status = await ctx.send(to, msg)
    except Exception:  # noqa: BLE001 - a raising send counts as a failed attempt
        log.exception("send to %s raised", to[:20])
        return False
    if getattr(status, "status", None) == DeliveryStatus.FAILED:
        detail = getattr(status, "detail", "")
        if detail == SEND_TIMEOUT_DETAIL:
            log.warning("delivery to %s timed out; not retried, because uagents still sends it", to[:20])
            return True
        log.warning("delivery to %s failed: %s", to[:20], detail)
        return False
    return True


class _Lane:
    """One recipient's replies being sent or retried, in order, each with the context it was sent from."""

    __slots__ = ("items", "throttled")

    def __init__(self) -> None:
        self.items: list[tuple[Any, Any]] = []
        self.throttled = False  # a refusal is outstanding: replies are waiting for a retry


class Courier:
    """Delivers chat replies in order per recipient, retrying refused ones with backoff.

    uagents makes a single delivery attempt per message, and ASI:One's receiving endpoint answers 429 when it
    throttles, so a reply could be lost for good (seen live on 12 Dec 2026). A reply to a recipient with nothing
    pending is attempted inline, so the normal path is unchanged; the recipient is claimed before that attempt, so
    a reply and a pushed report sent at the same moment queue behind each other instead of racing. After a refusal,
    that reply and any later ones to the same recipient are retried in order by a background task, so one user's
    retries never hold up replies to other users (uagents itself still sends one envelope at a time).
    Acknowledgements (retry=False) get one attempt and are never queued or retried, so a refused one cannot hold up
    a reply; while a recipient's replies wait for a retry, its acknowledgements are skipped, because each would take
    the slot the waiting reply needs. Retries live in memory: replies still waiting when the process stops are lost.
    """

    def __init__(self, delays: tuple[float, ...] = RETRY_DELAYS_S,
                 sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep,
                 jitter: Callable[[float], float] = _jitter) -> None:
        self.delays = delays
        self.sleep = sleep
        self.jitter = jitter
        self.lanes: dict[str, _Lane] = {}
        self.tasks: set[asyncio.Task[None]] = set()

    async def send(self, ctx: Any, to: str, msg: Any, *, retry: bool = True) -> None:
        lane = self.lanes.get(to)
        if not retry:  # an acknowledgement: one attempt, never queued or retried
            if lane is not None and lane.throttled:
                log.info("skipped an acknowledgement to %s while its replies wait for a retry", to[:20])
                return
            await _attempt(ctx, to, msg)
            return
        if lane is not None:  # a reply to this recipient is being sent or retried: keep the order
            lane.items.append((ctx, msg))
            return
        lane = self.lanes[to] = _Lane()  # claim the recipient before the first await
        lane.items.append((ctx, msg))
        try:
            delivered = await _attempt(ctx, to, msg)
        except asyncio.CancelledError:
            # uagents cancels a running handler when the agent stops, then still handles the messages queued for it:
            # this one is not retried (the SDK may still send it), but the recipient is released so later replies go.
            lane.items.pop(0)
            self._hand_over(to, lane, head_failed=False)
            raise
        if delivered:
            lane.items.pop(0)
        else:
            lane.throttled = True
        self._hand_over(to, lane, head_failed=not delivered)

    def _hand_over(self, to: str, lane: _Lane, *, head_failed: bool) -> None:
        """Release the recipient when nothing is left to send; otherwise a background task sends the rest in order."""
        if not lane.items:
            del self.lanes[to]
            return
        task = asyncio.create_task(self._drain(to, lane, head_failed=head_failed))
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)

    async def _drain(self, to: str, lane: _Lane, *, head_failed: bool) -> None:
        try:
            while lane.items:
                ctx, msg = lane.items[0]
                tries = 1
                delivered = False if head_failed else await _attempt(ctx, to, msg)
                for delay in self.delays:
                    if delivered:
                        break
                    lane.throttled = True
                    await self.sleep(delay + self.jitter(delay))
                    tries += 1
                    delivered = await _attempt(ctx, to, msg)
                if delivered and tries > 1:
                    log.info("delivered to %s on attempt %d", to[:20], tries)
                elif not delivered:
                    log.warning("gave up on a message to %s after %d attempts", to[:20], tries)
                lane.items.pop(0)
                lane.throttled = not delivered
                head_failed = False
        finally:
            if self.lanes.get(to) is lane:
                del self.lanes[to]

    async def drain(self) -> None:
        """Wait until every background retry has finished (tests use it; nothing calls it at shutdown)."""
        while self.tasks:
            await asyncio.gather(*list(self.tasks), return_exceptions=True)
            # gather completes without yielding when every task is already done, so a finished task whose
            # done-callback has not run yet would keep this loop spinning: remove finished tasks here.
            self.tasks.difference_update([t for t in self.tasks if t.done()])


def build_agent(
    engine: ChatEngine,
    *,
    name: str,
    seed: str,
    port: int,
    mailbox: bool = True,
    readme_path: str | None = None,
    handle: str | None = None,
    notify_period_s: float = 3.0,
    inspector: bool = False,
    courier: Courier | None = None,
) -> Agent:
    if not seed or len(seed) < 32:
        raise ValueError("AGENT_SEED must be a long random secret (it is the agent's identity)")
    agent = Agent(
        name=name,
        seed=seed,
        port=port,
        mailbox=mailbox,
        readme_path=readme_path,
        publish_agent_details=True,
        handle=handle,
        description=AGENT_DESCRIPTION,
        # The inspector adds /connect, /disconnect and /messages to the agent's HTTP port. /connect can
        # (re)register this agent under whichever Agentverse token is posted to it, and /messages exposes
        # recent envelopes, so they exist only during the one-time registration (AGENT_INSPECTOR=1).
        enable_agent_inspector=inspector,
    )
    chat = Protocol(spec=chat_protocol_spec)
    courier = courier or Courier()

    @chat.on_message(ChatMessage)
    async def on_chat(ctx: Context, sender: str, msg: ChatMessage) -> None:
        # 1) Acknowledge first (ACP requirement), 2) handle off the event loop, 3) reply.
        await courier.send(ctx, sender, ChatAcknowledgement(acknowledged_msg_id=msg.msg_id), retry=False)
        text = msg.text()
        if not text.strip() and any(isinstance(c, StartSessionContent) for c in msg.content):
            replies = engine.welcome()
        else:
            replies = await asyncio.to_thread(engine.handle, sender, text, str(msg.msg_id))
        for reply in replies:
            await courier.send(ctx, sender, ChatMessage(content=[TextContent(text=reply)]))

    @chat.on_message(ChatAcknowledgement)
    async def on_ack(ctx: Context, sender: str, msg: ChatAcknowledgement) -> None:
        ctx.logger.debug(f"ack for {msg.acknowledged_msg_id}")

    agent.include(chat, publish_manifest=True)

    # uagents 0.26.1 Agent.run_async() drops its server task when mailbox=True and no REST handler exists, and
    # MailboxClient.run() returns as soon as it has spawned its polling task, so the agent would shut down one
    # second after starting. One harmless read-only REST route keeps the server (and the agent) running.
    _bind_loopback_only()

    @agent.on_rest_get("/health", Health)
    async def health(_ctx: Context) -> Health:
        return Health(status="ok", product=PRODUCT)

    @agent.on_interval(period=notify_period_s)
    async def push_results(ctx: Context) -> None:
        items = await asyncio.to_thread(engine.pending_notifications)
        for job_id, principal, text in items:
            # The courier owns retries, so the result is marked as announced once it is handed over; a report the
            # courier gives up on, or that is still waiting for a retry when the process stops, is not pushed again.
            await courier.send(ctx, principal, ChatMessage(content=[TextContent(text=text)]))
            await asyncio.to_thread(engine.mark_notified, job_id)

    return agent
