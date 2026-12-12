"""Egress probe run under the browser runner's confinement prefix.

It tries DIRECT TCP connections (bypassing the proxy) to well-known public anycast addresses. Under
correct network-level enforcement every attempt must fail. The result is printed as JSON; the
controller treats any successful connection, error or missing output as "enforcement not verified".
"""

from __future__ import annotations

import json
import socket

PROBES = (("1.1.1.1", 443), ("8.8.8.8", 443), ("9.9.9.9", 443), ("2606:4700:4700::1111", 443))


def main() -> int:
    results = []
    for host, port in PROBES:
        connected = False
        error = None
        try:
            with socket.create_connection((host, port), timeout=3):
                connected = True
        except OSError as exc:
            error = type(exc).__name__
        results.append({"target": f"{host}:{port}", "connected": connected, "error": error})
    print(json.dumps({"probes": results}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
