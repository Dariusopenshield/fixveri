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

import uagents.asgi as uagents_asgi
from uagents import Agent, Context, Model, Protocol
from uagents_core.contrib.protocols.chat import (
    ChatAcknowledgement,
    ChatMessage,
    StartSessionContent,
    TextContent,
    chat_protocol_spec,
)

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

    @chat.on_message(ChatMessage)
    async def on_chat(ctx: Context, sender: str, msg: ChatMessage) -> None:
        # 1) Acknowledge first (ACP requirement), 2) handle off the event loop, 3) reply.
        await ctx.send(sender, ChatAcknowledgement(acknowledged_msg_id=msg.msg_id))
        text = msg.text()
        if not text.strip() and any(isinstance(c, StartSessionContent) for c in msg.content):
            replies = engine.welcome()
        else:
            replies = await asyncio.to_thread(engine.handle, sender, text, str(msg.msg_id))
        for reply in replies:
            await ctx.send(sender, ChatMessage(content=[TextContent(text=reply)]))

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
            try:
                await ctx.send(principal, ChatMessage(content=[TextContent(text=text)]))
            except Exception:  # noqa: BLE001 - retried on the next interval
                log.exception("could not deliver result of %s", job_id)
                continue
            await asyncio.to_thread(engine.mark_notified, job_id)

    return agent
