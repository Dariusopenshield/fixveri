#!/usr/bin/env bash
# Install or upgrade the app from /opt/shipcheck (already synced). Run as root. Idempotent.
#   SHIPCHECK_HOST=<public host> bash /opt/shipcheck/deploy/install_app.sh
set -euo pipefail
: "${SHIPCHECK_HOST:?set SHIPCHECK_HOST to the public host name}"
cd /opt/shipcheck

UV_PYTHON_PREFERENCE=only-system UV_LINK_MODE=copy uv sync --frozen --no-dev
PLAYWRIGHT_BROWSERS_PATH=/opt/ms-playwright .venv/bin/python -m playwright install --with-deps chromium

chown -R root:root /opt/shipcheck /opt/ms-playwright
chmod -R a+rX,go-w /opt/shipcheck /opt/ms-playwright
install -m 0755 deploy/runner-exec /opt/shipcheck/deploy/runner-exec
install -m 0755 deploy/egress-firewall.sh /opt/shipcheck/deploy/egress-firewall.sh
install -m 0440 deploy/sudoers-shipcheck /etc/sudoers.d/shipcheck
visudo -cf /etc/sudoers.d/shipcheck
install -m 0644 deploy/shipcheck.service /etc/systemd/system/shipcheck.service

mkdir -p /etc/caddy
sed "s|{\$SHIPCHECK_HOST}|${SHIPCHECK_HOST}|" deploy/Caddyfile.template > /etc/caddy/Caddyfile
caddy validate --config /etc/caddy/Caddyfile --adapter caddyfile

test -f /etc/shipcheck/shipcheck.env || { echo "missing /etc/shipcheck/shipcheck.env" >&2; exit 2; }
chmod 0600 /etc/shipcheck/shipcheck.env

systemctl daemon-reload
systemctl enable --now shipcheck.service
systemctl restart shipcheck.service
systemctl reload caddy || systemctl restart caddy
echo "install_app: OK"
