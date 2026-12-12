#!/usr/bin/env bash
# Network-level egress enforcement for the browser (Directive F / R08). Runs as root before the service.
# Every packet the confined runner user sends is rejected, except TCP to the egress proxy on
# 127.0.0.2:3129. The proxy (running as the service user) applies the per-job host allowlist, the
# public-IP check and DNS pinning. Covers IPv4 and IPv6. Idempotent.
set -euo pipefail
RUNNER_UID="$(id -u shipcheck-runner)"
PROXY_ADDR=127.0.0.2
PROXY_PORT=3129

for ipt in iptables ip6tables; do
  $ipt -N SHIPCHECK_RUNNER 2>/dev/null || $ipt -F SHIPCHECK_RUNNER
  $ipt -C OUTPUT -m owner --uid-owner "$RUNNER_UID" -j SHIPCHECK_RUNNER 2>/dev/null \
    || $ipt -I OUTPUT 1 -m owner --uid-owner "$RUNNER_UID" -j SHIPCHECK_RUNNER
done

iptables -A SHIPCHECK_RUNNER -o lo -p tcp -d "$PROXY_ADDR" --dport "$PROXY_PORT" -j ACCEPT
iptables -A SHIPCHECK_RUNNER -p tcp -j REJECT --reject-with tcp-reset
iptables -A SHIPCHECK_RUNNER -j REJECT --reject-with icmp-port-unreachable
ip6tables -A SHIPCHECK_RUNNER -p tcp -j REJECT --reject-with tcp-reset
ip6tables -A SHIPCHECK_RUNNER -j REJECT

# Make sure nothing else listens on the proxy address (a 0.0.0.0 listener would answer on 127.0.0.2 too,
# which is why the firewall pins the single proxy PORT rather than the whole address).
echo "egress-firewall: runner uid ${RUNNER_UID} confined to ${PROXY_ADDR}:${PROXY_PORT}"
