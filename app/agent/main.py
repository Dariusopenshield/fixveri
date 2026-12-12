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


# Waits before each retry of a failed delivery: about 50 s in all, then the message is given up.
RETRY_DELAYS_S: tuple[float, ...] = (2.0, 5.0, 12.0, 30.0)


async def _attempt(ctx: Any, to: str, msg: Any) -> bool:
    """One delivery attempt. uagents reports an HTTP refusal (such as a 429) as a FAILED status, not an error."""
    try:
        status = await ctx.send(to, msg)
    except Exception:  # noqa: BLE001 - a raising send counts as a failed attempt
        log.exception("send to %s raised", to[:20])
        return False
    if getattr(status, "status", None) == DeliveryStatus.FAILED:
        log.warning("delivery to %s failed: %s", to[:20], getattr(status, "detail", ""))
        return False
    return True


class Courier:
    """Delivers chat messages in order per recipient, retrying failed deliveries with backoff.

    uagents makes a single delivery attempt per message, and ASI:One's receiving endpoint answers 429 when
    it is busy, so a reply could be lost for good (seen live on 12 Dec 2026). The first attempt stays inline,
    so the normal path is unchanged. After a failure, that message and any later ones to the same recipient
    go to a background queue that retries with backoff: order is kept, and one slow recipient never holds up
    other chats.
    """

    def __init__(self, delays: tuple[float, ...] = RETRY_DELAYS_S,
                 sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep) -> None:
        self.delays = delays
        self.sleep = sleep
        self.queues: dict[str, list[Any]] = {}
        self.tasks: set[asyncio.Task[None]] = set()

    async def send(self, ctx: Any, to: str, msg: Any) -> None:
        if to in self.queues:  # a retry is running for this recipient: keep the order
            self.queues[to].append(msg)
            return
        if await _attempt(ctx, to, msg):
            return
        self.queues[to] = [msg]
        task = asyncio.create_task(self._drain(ctx, to))
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)

    async def _drain(self, ctx: Any, to: str) -> None:
        queue = self.queues[to]
        already_failed = True  # the first queued message failed its inline attempt
        try:
            while queue:
                msg = queue[0]
                delivered = False if already_failed else await _attempt(ctx, to, msg)
                for delay in self.delays:
                    if delivered:
                        break
                    await self.sleep(delay)
                    delivered = await _attempt(ctx, to, msg)
                if not delivered:
                    log.warning("gave up on a message to %s after %d attempts", to[:20], len(self.delays) + 1)
                queue.pop(0)
                already_failed = False
        finally:
            self.queues.pop(to, None)

    async def drain(self) -> None:
        """Wait until every background retry has finished (used by tests and on shutdown)."""
        while self.tasks:
            await asyncio.gather(*list(self.tasks), return_exceptions=True)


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
    courier = Courier()

    @chat.on_message(ChatMessage)
    async def on_chat(ctx: Context, sender: str, msg: ChatMessage) -> None:
        # 1) Acknowledge first (ACP requirement), 2) handle off the event loop, 3) reply.
        await courier.send(ctx, sender, ChatAcknowledgement(acknowledged_msg_id=msg.msg_id))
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
            # The courier owns retries, so the result is marked as announced once it is handed over.
            await courier.send(ctx, principal, ChatMessage(content=[TextContent(text=text)]))
            await asyncio.to_thread(engine.mark_notified, job_id)

    return agent
