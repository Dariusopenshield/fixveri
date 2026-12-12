#!/usr/bin/env bash
# SHIPCHECK AI server provisioning. Ubuntu 24.04, run as root. Idempotent: safe to re-run.
#
# Result:
#   users     shipcheck (service, no login) and shipcheck-runner (browser only, no login, no network
#             except the egress proxy on 127.0.0.2:3129, enforced by deploy/egress-firewall.sh)
#   inbound   only 22, 80, 443 (ufw). The uAgent's own HTTP port (8001) and the API (8000) stay private.
#   tools     uv (system Python 3.12), Caddy (automatic HTTPS)
set -euo pipefail

export DEBIAN_FRONTEND=noninteractive
apt-get update -y
apt-get install -y --no-install-recommends ca-certificates curl git ufw sudo iptables python3 python3-venv \
  debian-keyring debian-archive-keyring apt-transport-https gnupg rsync

id shipcheck >/dev/null 2>&1 || useradd --system --home-dir /var/lib/shipcheck --shell /usr/sbin/nologin shipcheck
id shipcheck-runner >/dev/null 2>&1 || \
  useradd --system --home-dir /var/lib/shipcheck-runner --create-home --shell /usr/sbin/nologin shipcheck-runner
install -d -o shipcheck -g shipcheck -m 0700 /var/lib/shipcheck
install -d -o shipcheck-runner -g shipcheck-runner -m 0700 /var/lib/shipcheck-runner
install -d -o root -g root -m 0755 /opt/shipcheck /opt/ms-playwright
install -d -o root -g root -m 0700 /etc/shipcheck

if ! command -v uv >/dev/null 2>&1; then
  curl -LsSf https://astral.sh/uv/install.sh | env UV_INSTALL_DIR=/usr/local/bin UV_NO_MODIFY_PATH=1 sh
fi

if ! command -v caddy >/dev/null 2>&1; then
  curl -1sLf 'https://dl.cloudsmith.io/public/caddy/stable/gpg.key' \
    | gpg --dearmor --yes -o /usr/share/keyrings/caddy-stable-archive-keyring.gpg
  curl -1sLf 'https://dl.cloudsmith.io/public/caddy/stable/debian.deb.txt' > /etc/apt/sources.list.d/caddy-stable.list
  apt-get update -y
  apt-get install -y caddy
fi

ufw default deny incoming
ufw default allow outgoing
ufw allow 22/tcp
ufw allow 80/tcp
ufw allow 443/tcp
ufw --force enable

echo "provision: OK"
