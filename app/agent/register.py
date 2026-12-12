"""One-time Agentverse mailbox registration, without the browser Inspector.

The Agent Inspector's "Connect -> Mailbox" button POSTs {"user_token", "agent_type": "mailbox"} to the running
agent's local /connect endpoint; the agent then proves its identity to Agentverse and publishes its profile
(name, handle, README, protocols). This script makes exactly that call on the server, with an Agentverse API
key read from the environment. The key is never printed or logged.

    AGENTVERSE_API_KEY=... uv run python -m app.agent.register            # agent must already be running
    uv run python -m app.agent.register --port 8001 --check                # only show the agent's info
"""

from __future__ import annotations

import argparse
import json
import os
import sys

import httpx


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Register the running FIXVERI agent's mailbox on Agentverse")
    parser.add_argument("--port", type=int, default=int(os.environ.get("AGENT_PORT", "8001")))
    parser.add_argument("--check", action="store_true", help="only print the running agent's public info")
    args = parser.parse_args(argv)
    base = f"http://127.0.0.1:{args.port}"

    info = httpx.get(f"{base}/agent_info", timeout=10).json()
    print(json.dumps({k: info.get(k) for k in ("address", "agent_type", "protocols", "port")}, indent=2))
    if args.check:
        return 0
    if info.get("agent_type") != "mailbox":
        print("refusing: the running agent is not a mailbox agent", file=sys.stderr)
        return 2

    token = os.environ.get("AGENTVERSE_API_KEY", "").strip()
    if not token:
        print("AGENTVERSE_API_KEY is not set", file=sys.stderr)
        return 2
    resp = httpx.post(f"{base}/connect", json={"user_token": token, "agent_type": "mailbox"}, timeout=60)
    del token
    try:
        body = resp.json()
    except ValueError:
        body = {"success": False, "detail": f"HTTP {resp.status_code}"}
    print(json.dumps({"http_status": resp.status_code, "success": body.get("success"),
                      "detail": body.get("detail")}, indent=2))
    return 0 if resp.status_code == 200 and body.get("success") else 1


if __name__ == "__main__":
    raise SystemExit(main())
