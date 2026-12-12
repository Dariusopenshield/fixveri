"""Output redaction for anything SHIPCHECK shows to a person or puts in a repair prompt.

Contract (pure, deterministic, no I/O):

* ``redact_url(url)`` keeps only ``scheme://host[:port]path``. User info, query string and fragment are
  always dropped. Anything that is not an absolute URL with a host returns ``UNPARSEABLE_URL``.
* ``redact_text(text, max_len=300)`` returns a single bounded line: control characters removed,
  whitespace collapsed, URLs passed through ``redact_url``, secrets masked (``[redacted]``), e-mail
  addresses masked (``[email]``), phone-number-like digit sequences of 9+ digits masked (``[number]``),
  then truncated with an ellipsis so the result is never longer than ``max_len``.

Redaction is deliberately conservative: a false positive (an over-masked value) is acceptable, a
leaked secret is not. Identifiers produced by the store (``prefix_`` + 16 hex) are not masked.
"""

from __future__ import annotations

import re
import unicodedata
from urllib.parse import urlsplit

UNPARSEABLE_URL = "[unparseable URL]"
REDACTED = "[redacted]"
EMAIL = "[email]"
NUMBER = "[number]"
ELLIPSIS = "…"

_SCHEME_RE = re.compile(r"^[a-z][a-z0-9+.\-]*$")
# Absolute URLs embedded in free text; stops at whitespace, quotes, angle brackets and backticks.
_URL_IN_TEXT_RE = re.compile(r"\b[A-Za-z][A-Za-z0-9+.\-]{1,15}://[^\s<>\"'`]+")
_URL_TRAILING_PUNCT = ".,;:!?)]}"
_JWT_RE = re.compile(r"\beyJ[A-Za-z0-9_\-]+\.[A-Za-z0-9_\-]+(?:\.[A-Za-z0-9_\-]*)?")
_KEY_PREFIX_RE = re.compile(
    r"\b(?:sk|pk|rk)[-_][A-Za-z0-9_\-]{8,}"  # sk-..., sk_live_..., pk_test_..., rk_...
    r"|\bgh[pousr]_[A-Za-z0-9_]{8,}"  # GitHub tokens: ghp_, gho_, ghu_, ghs_, ghr_
    r"|\bgithub_pat_[A-Za-z0-9_]{8,}"
    r"|\bxox[abposre]-[A-Za-z0-9\-]{6,}"  # Slack tokens: xoxb-, xoxp-, ...
    r"|\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"  # AWS access key ids
)
_BEARER_RE = re.compile(r"(?i)\b(bearer)\s+[A-Za-z0-9._~+/=\-]{8,}")
# name=value / name:value secret assignments (a colon only when directly followed by the value).
_ASSIGNMENT_RE = re.compile(
    r"(?i)\b(password|passwd|pwd|secret|client[_\-]?secret|token|access[_\-]?token|auth[_\-]?token"
    r"|api[_\-]?key|apikey|session[_\-]?id)(\s*=\s*|:(?=\S))[^\s\"',;&]+"
)
_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9\-]+(?:\.[A-Za-z0-9\-]+)*\.[A-Za-z]{2,}")
_HEX_RE = re.compile(r"(?<![A-Za-z0-9])[0-9A-Fa-f]{24,}(?![A-Za-z0-9])")
_BASE64ISH_RE = re.compile(r"(?<![A-Za-z0-9+/_\-])[A-Za-z0-9+/_\-]{24,}={0,2}")
_PHONE_RE = re.compile(r"(?<![\w])\+?\d(?:[ ().\-]*\d){8,}(?![\w])")
# Query strings / fragments with key=value data in ANY URL form, including schemeless
# (www.example.com/x?code=1) and protocol-relative (//example.com/x?code=1) ones.
_QUERY_RE = re.compile(r"(?<=\S)[?#][^\s<>\"'`]*=[^\s<>\"'`]*")
# Identifiers the store generates: short lower-case prefix + "_" + 16-20 lower-case hex (provider key prefixes
# such as sk_/pk_ are masked earlier by _KEY_PREFIX_RE, so they never reach this exemption).
_STORE_ID_RE = re.compile(r"[a-z]{2,6}_[0-9a-f]{16,20}")
_WS_RE = re.compile(r"\s+")


def redact_url(url: str) -> str:
    """Return ``scheme://host[:port]path`` for an absolute URL, dropping user info, query and fragment.

    Scheme and host are lower-cased; an explicit port is kept (it is not secret and identifies the
    site). Returns ``UNPARSEABLE_URL`` for non-strings, empty input, whitespace or control characters
    inside the URL, a missing scheme or host, an invalid port, or any parser error.
    """
    if not isinstance(url, str):
        return UNPARSEABLE_URL
    candidate = url.strip()
    if not candidate or any(ch.isspace() or unicodedata.category(ch).startswith("C") for ch in candidate):
        return UNPARSEABLE_URL
    try:
        parts = urlsplit(candidate)
        scheme = parts.scheme.lower()
        host = parts.hostname  # lower-cased, user info and port removed
        port = parts.port  # raises ValueError for an invalid port
    except ValueError:
        return UNPARSEABLE_URL
    if not scheme or not _SCHEME_RE.match(scheme) or not host:
        return UNPARSEABLE_URL
    if ":" in host:  # IPv6 literal
        host = f"[{host}]"
    netloc = f"{host}:{port}" if port is not None else host
    return f"{scheme}://{netloc}{parts.path}"


def _replace_url(match: re.Match[str]) -> str:
    raw = match.group(0)
    trailing = ""
    while raw and raw[-1] in _URL_TRAILING_PUNCT:
        trailing = raw[-1] + trailing
        raw = raw[:-1]
    return redact_url(raw) + trailing


def _mask_base64ish(match: re.Match[str]) -> str:
    """Mask a long base64-like run when it is token-shaped: it contains a digit, or mixes upper and lower case.

    This covers lower-case+digit keys, upper-case+digit keys, UUID-shaped values and mixed-case letter runs.
    Plain lower-case paths and slugs (``/registration/confirmation``) and upper-case reason codes
    (``LEASE_EXPIRED_RETRIES_EXHAUSTED``) stay readable. Over-masking is acceptable; a leak is not.
    """
    token = match.group(0)
    if _STORE_ID_RE.fullmatch(token):  # our own identifiers (own_/job_/rpt_/art_ + 16-20 hex) stay readable
        return token
    has_digit = any(c.isdigit() for c in token)
    has_upper = any(c.isupper() for c in token)
    has_lower = any(c.islower() for c in token)
    return REDACTED if has_digit or (has_upper and has_lower) else token


def _strip_query(match: re.Match[str]) -> str:
    """Drop a query string or fragment that carries key=value data, wherever it appears."""
    return ""


def _strip_controls(text: str) -> str:
    out: list[str] = []
    for ch in text:
        if ch.isspace():
            out.append(" ")
        elif unicodedata.category(ch)[0] == "C":  # Cc, Cf (zero-width, bidi overrides), Cs, Co, Cn
            continue
        else:
            out.append(ch)
    return "".join(out)


def redact_text(text: str, max_len: int = 300) -> str:
    """Return ``text`` as one safe, bounded line (see module docstring for the exact rules).

    ``max_len`` must be at least 1; the result length never exceeds it. Non-string input is
    converted with ``str()``; ``None`` becomes an empty string.
    """
    if max_len < 1:
        raise ValueError("max_len must be >= 1")
    if text is None:
        return ""
    if not isinstance(text, str):
        text = str(text)
    out = _WS_RE.sub(" ", _strip_controls(text)).strip()
    out = _URL_IN_TEXT_RE.sub(_replace_url, out)
    out = _QUERY_RE.sub(_strip_query, out)
    out = _JWT_RE.sub(REDACTED, out)
    out = _KEY_PREFIX_RE.sub(REDACTED, out)
    out = _BEARER_RE.sub(lambda m: f"{m.group(1)} {REDACTED}", out)
    out = _ASSIGNMENT_RE.sub(lambda m: f"{m.group(1)}{m.group(2)}{REDACTED}", out)
    out = _EMAIL_RE.sub(EMAIL, out)
    out = _HEX_RE.sub(REDACTED, out)
    out = _BASE64ISH_RE.sub(_mask_base64ish, out)
    out = _PHONE_RE.sub(NUMBER, out)
    out = _WS_RE.sub(" ", out).strip()
    if len(out) > max_len:
        out = out[: max_len - 1].rstrip() + ELLIPSIS
    return out
