"""Signed, expiring, owner-bound report links (HMAC-SHA256, stdlib only).

Token format: ``v1.<expires_at_epoch>.<signature>`` where ``signature`` is the unpadded url-safe
base64 of ``HMAC-SHA256(secret, msg)`` and ``msg`` length-prefixes a domain tag, the report id, the
owner id, the per-report nonce and the expiry. The token therefore only verifies for the exact
(report, owner, nonce) it was issued for, and only while ``now_epoch < expires_at_epoch``.
Rotating the report's nonce revokes every link issued before the rotation.

Fail closed: :func:`verify_report_link` never raises and returns False for anything it cannot
positively verify, including an empty secret. :func:`sign_report_link` raises ``ValueError``
instead of issuing a token with an empty secret or empty binding fields.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import re

_LINK_FORMAT = "v1"
_DOMAIN_TAG = b"shipcheck/report-link/v1"
_MAX_EXPIRY = 10**12 - 1  # 12 decimal digits, far beyond any realistic link lifetime
_MAX_LINK_LENGTH = 128
_EXPIRY_RE = re.compile(r"0|[1-9][0-9]{0,11}")
_SIGNATURE_RE = re.compile(r"[A-Za-z0-9_-]{43}")  # 32-byte MAC, url-safe base64, no padding


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _usable_secret(secret: object) -> bool:
    return isinstance(secret, str) and secret.strip() != ""


def _mac(secret: str, report_id: str, owner_id: str, nonce: str, expires_at_epoch: int) -> bytes:
    message = bytearray(_DOMAIN_TAG)
    for value in (report_id, owner_id, nonce, str(expires_at_epoch)):
        raw = value.encode("utf-8")
        message += len(raw).to_bytes(4, "big") + raw
    return hmac.new(secret.encode("utf-8"), bytes(message), hashlib.sha256).digest()


def sign_report_link(
    secret: str, *, report_id: str, owner_id: str, nonce: str, expires_at_epoch: int
) -> str:
    """Return a url-safe token (``[A-Za-z0-9._-]``, no padding) that embeds ``expires_at_epoch``.

    Raises ValueError for an empty or whitespace-only secret, empty ids/nonce, or an expiry that
    is not an int in ``0..999_999_999_999``.
    """
    if not _usable_secret(secret):
        raise ValueError("refusing to sign a report link with an empty secret")
    for name, value in (("report_id", report_id), ("owner_id", owner_id), ("nonce", nonce)):
        if not isinstance(value, str) or not value:
            raise ValueError(f"{name} must be a non-empty string")
    if (
        isinstance(expires_at_epoch, bool)
        or not isinstance(expires_at_epoch, int)
        or not 0 <= expires_at_epoch <= _MAX_EXPIRY
    ):
        raise ValueError("expires_at_epoch must be an int between 0 and 999999999999")
    signature = _mac(secret, report_id, owner_id, nonce, expires_at_epoch)
    return f"{_LINK_FORMAT}.{expires_at_epoch}.{_b64(signature)}"


def verify_report_link(
    secret: str, token: str, *, report_id: str, owner_id: str, nonce: str, now_epoch: int
) -> bool:
    """True only if ``token`` was signed with ``secret`` for exactly this report, owner and nonce
    and ``now_epoch < expires_at_epoch``.

    Uses a constant-time comparison (``hmac.compare_digest``). Returns False (never raises) on an
    empty secret, a tampered, truncated, re-encoded or otherwise malformed token, a different
    report/owner, a rotated nonce, an expired link or wrongly typed arguments.
    """
    if not _usable_secret(secret):
        return False
    if not isinstance(token, str) or not token or len(token) > _MAX_LINK_LENGTH:
        return False
    if not all(isinstance(value, str) and value for value in (report_id, owner_id, nonce)):
        return False
    if isinstance(now_epoch, bool) or not isinstance(now_epoch, int):
        return False
    parts = token.split(".")
    if len(parts) != 3 or parts[0] != _LINK_FORMAT:
        return False
    expiry_text, signature_text = parts[1], parts[2]
    if not _EXPIRY_RE.fullmatch(expiry_text) or not _SIGNATURE_RE.fullmatch(signature_text):
        return False
    expires_at_epoch = int(expiry_text)
    try:
        provided = base64.urlsafe_b64decode(signature_text + "=")
        expected = _mac(secret, report_id, owner_id, nonce, expires_at_epoch)
    except (binascii.Error, ValueError):  # bad base64, or text that cannot be UTF-8 encoded
        return False
    if _b64(provided) != signature_text:
        return False  # only the canonical encoding is accepted (no spare-bit malleability)
    signature_ok = hmac.compare_digest(provided, expected)
    return signature_ok and now_epoch < expires_at_epoch
