"""URL scope policy: which target URLs and hosts SHIPCHECK may open (Directive F, fail closed).

Contract
--------
* :func:`validate_target_url` is the only way an owner-supplied URL becomes a navigation target. It
  returns ONE canonical URL string or raises :class:`PolicyViolation` with a stable ``code``. The
  canonical URL (not the raw input) is what must be handed to the browser, so the host that was
  approved is exactly the host that is fetched (no parser differential).
* Anything this module cannot interpret unambiguously is rejected: whitespace, control or invisible
  characters, backslashes, userinfo, IP literals in any notation a browser accepts (including the
  obfuscated IPv4 forms ``2130706433``, ``0x7f000001``, ``0177.0.0.1`` and ``127.1``), IDNA deviation
  characters, numeric top-level labels and query strings.
* :func:`is_public_ip` is the address gate the egress proxy applies AFTER DNS resolution. It only
  returns True for a canonically written address that is globally routable; every other input,
  including ambiguous notations, returns False.
* :func:`normalize_url_for_compare` never raises; it is a comparison helper, not a gate.
"""

from __future__ import annotations

import ipaddress
import re
import unicodedata
from collections.abc import Iterable
from dataclasses import dataclass
from encodings import idna as _idna
from enum import StrEnum
from urllib.parse import quote, urlsplit

from app.domain.models import RunMode

MAX_URL_LENGTH = 2048
MAX_HOST_LENGTH = 253
LIVE_PORT = 443
FIXTURE_DEFAULT_PORT = 80

# Entry in ``fixture_hosts`` that enables the per-demo fixture host pattern.
DEMO_FIXTURE_HOSTS = "demo-*.fixture.test"
DEMO_HOST_RE = re.compile(r"demo-[a-z0-9]{6,32}\.fixture\.test")

# LIVE targets must never be (or sit under) these special-use / private-use names.
RESERVED_SUFFIXES: tuple[str, ...] = (
    "localhost",
    "local",
    "internal",
    "lan",
    "home",
    "corp",
    "test",
    "example",
    "invalid",
    # Additional fail-closed names: infrastructure, overlay and common private pseudo-TLDs.
    "arpa",
    "onion",
    "alt",
    "localdomain",
    "intranet",
    "private",
)


class ViolationCode(StrEnum):
    """Stable machine-readable reasons carried by :class:`PolicyViolation`."""

    SCHEME = "SCHEME"
    USERINFO = "USERINFO"
    PORT = "PORT"
    IP_LITERAL = "IP_LITERAL"
    BAD_HOST = "BAD_HOST"
    RESERVED_NAME = "RESERVED_NAME"
    QUERY_NOT_ALLOWED = "QUERY_NOT_ALLOWED"
    TOO_LONG = "TOO_LONG"
    NOT_FIXTURE_HOST = "NOT_FIXTURE_HOST"
    # Input that is not a well-formed absolute URL (non-string, whitespace, control characters,
    # backslashes, missing "//" authority).
    BAD_URL = "BAD_URL"


class PolicyViolation(Exception):
    """A URL or host is outside policy.

    ``code`` is a plain ``str`` from :class:`ViolationCode`. ``detail`` is a short explanation that
    never echoes credentials or query strings.
    """

    def __init__(self, code: str, detail: str = "") -> None:
        self.code = str(code)
        self.detail = detail
        super().__init__(f"{self.code}: {detail}" if detail else self.code)

    def __reduce__(self) -> tuple[type[PolicyViolation], tuple[str, str]]:
        return (type(self), (self.code, self.detail))


# ----------------------------------------------------------------------------------------------
# Hosts
# ----------------------------------------------------------------------------------------------

# IDNA label separators besides "." (ideographic and fullwidth full stops).
_IDNA_DOTS = re.compile("[。．｡]")
# Characters that IDNA2003 (stdlib) and the browser's UTS-46 non-transitional processing map
# differently: reject instead of silently picking one interpretation.
_IDNA_DEVIATIONS = frozenset("ßς‌‍")
_LABEL_RE = re.compile(r"(?!-)[a-z0-9_-]{1,63}(?<!-)")
_ACE_PREFIX = "xn--"


def normalize_host(host: str) -> str:
    """Return the canonical ASCII form of a host name.

    Lower-cases, strips ONE trailing dot, maps IDNA dot variants to ".", and IDNA-encodes unicode
    labels to punycode (``xn--``). Every label must be 1-63 characters of ``[a-z0-9_-]`` and must not
    start or end with "-"; ``xn--`` labels must be valid canonical punycode. Raises
    ``PolicyViolation('BAD_HOST')`` for empty input, empty labels, invalid labels, IDNA deviation
    characters (use the ``xn--`` form instead) or a result longer than 253 characters.
    IP literals are NOT rejected here; see :func:`is_ip_literal`.
    """
    if not isinstance(host, str) or not host:
        raise PolicyViolation(ViolationCode.BAD_HOST, "empty host")
    if len(host) > 4 * MAX_HOST_LENGTH:
        raise PolicyViolation(ViolationCode.BAD_HOST, "host is too long")
    text = _IDNA_DOTS.sub(".", host)
    if text.endswith("."):
        text = text[:-1]
    if not text:
        raise PolicyViolation(ViolationCode.BAD_HOST, "empty host")
    result = ".".join(_normalize_label(label) for label in text.split("."))
    if len(result) > MAX_HOST_LENGTH:
        raise PolicyViolation(ViolationCode.BAD_HOST, "host is longer than 253 characters")
    return result


def _normalize_label(label: str) -> str:
    if not label:
        raise PolicyViolation(ViolationCode.BAD_HOST, "host has an empty label")
    if label.isascii():
        ascii_label = label.lower()
    else:
        if any(ch in _IDNA_DEVIATIONS for ch in label):
            raise PolicyViolation(
                ViolationCode.BAD_HOST, "label contains an IDNA deviation character; use the xn-- form"
            )
        try:
            ascii_label = _idna.ToASCII(label).decode("ascii").lower()
        except UnicodeError as exc:
            raise PolicyViolation(ViolationCode.BAD_HOST, "label is not valid IDNA") from exc
    if not _LABEL_RE.fullmatch(ascii_label):
        raise PolicyViolation(ViolationCode.BAD_HOST, f"invalid host label {ascii_label[:63]!r}")
    if ascii_label.startswith(_ACE_PREFIX):
        _check_punycode(ascii_label)
    return ascii_label


def _check_punycode(ascii_label: str) -> None:
    encoded = ascii_label[len(_ACE_PREFIX) :]
    try:
        decoded = encoded.encode("ascii").decode("punycode")
        round_trip = decoded.encode("punycode").decode("ascii")
    except UnicodeError as exc:
        raise PolicyViolation(ViolationCode.BAD_HOST, "label is not valid punycode") from exc
    if not decoded or decoded.isascii() or round_trip != encoded:
        raise PolicyViolation(ViolationCode.BAD_HOST, "label is not canonical punycode")


# ----------------------------------------------------------------------------------------------
# IP literals and address classification
# ----------------------------------------------------------------------------------------------

_DEC_DIGITS = frozenset("0123456789")
_OCT_DIGITS = frozenset("01234567")
_HEX_DIGITS = frozenset("0123456789abcdefABCDEF")
_IPV4_OVERFLOW = 1 << 40  # any value above 2**32 means "not an IPv4 address"


def _parse_ipv4_number(part: str) -> int | None:
    """WHATWG IPv4 number parser: decimal, ``0x`` hex or leading-zero octal. None = not a number."""
    if not part:
        return None
    if part[:2] in ("0x", "0X"):
        digits, base, alphabet = part[2:], 16, _HEX_DIGITS
    elif len(part) > 1 and part[0] == "0":
        digits, base, alphabet = part[1:], 8, _OCT_DIGITS
    else:
        digits, base, alphabet = part, 10, _DEC_DIGITS
    if not digits:
        return 0  # "0x" is zero for browsers
    if any(ch not in alphabet for ch in digits):
        return None
    significant = digits.lstrip("0")
    if len(significant) > 12:
        return _IPV4_OVERFLOW
    return int(significant or "0", base)


def _parse_ipv4_browser(host: str) -> ipaddress.IPv4Address | None:
    """Parse ``host`` the way a browser's URL parser does (1-4 parts, dec/hex/octal), else None."""
    parts = host.split(".")
    if len(parts) > 1 and parts[-1] == "":
        parts.pop()
    if not 1 <= len(parts) <= 4:
        return None
    numbers: list[int] = []
    for part in parts:
        number = _parse_ipv4_number(part)
        if number is None:
            return None
        numbers.append(number)
    if any(n > 255 for n in numbers[:-1]) or numbers[-1] >= 256 ** (5 - len(numbers)):
        return None
    value = numbers[-1]
    for index, number in enumerate(numbers[:-1]):
        value += number << (8 * (3 - index))
    return ipaddress.IPv4Address(value)


def _ends_in_number(host: str) -> bool:
    """WHATWG "ends in a number": browsers treat such hosts as (possibly invalid) IPv4."""
    parts = host.split(".")
    if parts[-1] == "":
        if len(parts) == 1:
            return False
        parts.pop()
    last = parts[-1]
    if last and all(ch in _DEC_DIGITS for ch in last):
        return True
    return _parse_ipv4_number(last) is not None


def _parse_ipv6(text: str) -> ipaddress.IPv6Address | None:
    try:
        return ipaddress.IPv6Address(text)
    except ValueError:
        return None


def is_ip_literal(host: str) -> bool:
    """True if a browser would treat ``host`` as an IP address rather than a DNS name.

    Covers IPv4 dotted quads, IPv6 with or without brackets, and the obfuscated IPv4 forms
    browsers accept: a single integer (``2130706433``), hex (``0x7f000001``), octal
    (``0177.0.0.1``), short forms (``127.1``), a trailing dot, and fullwidth digits or ideographic
    dots that IDNA maps to ASCII.
    """
    if not isinstance(host, str) or not host or len(host) > 4 * MAX_HOST_LENGTH:
        return False
    if host.startswith("[") and host.endswith("]"):
        return _parse_ipv6(host[1:-1]) is not None
    if ":" in host:
        return _parse_ipv6(host) is not None
    if _parse_ipv4_browser(host) is not None:
        return True
    try:
        mapped = normalize_host(host)
    except PolicyViolation:
        return False
    return _parse_ipv4_browser(mapped) is not None


_BLOCKED_V4: tuple[ipaddress.IPv4Network, ...] = tuple(
    ipaddress.IPv4Network(net)
    for net in (
        "0.0.0.0/8",  # "this network"
        "10.0.0.0/8",  # private
        "100.64.0.0/10",  # shared address space (carrier-grade NAT)
        "127.0.0.0/8",  # loopback
        "169.254.0.0/16",  # link-local, includes 169.254.169.254 cloud metadata
        "172.16.0.0/12",  # private
        "192.0.0.0/24",  # IETF protocol assignments (incl. 192.0.0.9/.10 that is_global allows)
        "192.0.2.0/24",  # documentation TEST-NET-1
        "192.88.99.0/24",  # deprecated 6to4 relay anycast
        "192.168.0.0/16",  # private
        "198.18.0.0/15",  # benchmarking
        "198.51.100.0/24",  # documentation TEST-NET-2
        "203.0.113.0/24",  # documentation TEST-NET-3
        "224.0.0.0/4",  # multicast (is_global is True for it)
        "240.0.0.0/4",  # reserved, includes 255.255.255.255
    )
)

_BLOCKED_V6: tuple[ipaddress.IPv6Network, ...] = tuple(
    ipaddress.IPv6Network(net)
    for net in (
        "::/96",  # unspecified, loopback and deprecated IPv4-compatible addresses
        "64:ff9b:1::/48",  # local-use NAT64
        "100::/64",  # discard-only
        "2001::/23",  # IETF protocol assignments, includes Teredo 2001::/32 and ORCHIDv2
        "2001:db8::/32",  # documentation
        "2002::/16",  # 6to4
        "3fff::/20",  # documentation
        "fc00::/7",  # unique local addresses
        "fe80::/10",  # link-local
        "fec0::/10",  # deprecated site-local (is_global is True for it)
        "ff00::/8",  # multicast
    )
)

_NAT64_WKP = ipaddress.IPv6Network("64:ff9b::/96")


def _parse_canonical_ip(text: object) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    """Strict parse: canonical dotted quad or IPv6 (optionally bracketed). No obfuscated forms."""
    if not isinstance(text, str) or not text or len(text) > 128:
        return None
    candidate = text[1:-1] if text.startswith("[") and text.endswith("]") else text
    try:
        return ipaddress.ip_address(candidate)
    except ValueError:
        return None


def _is_public_v4(addr: ipaddress.IPv4Address) -> bool:
    if (
        addr.is_private
        or addr.is_loopback
        or addr.is_link_local
        or addr.is_multicast
        or addr.is_reserved
        or addr.is_unspecified
        or not addr.is_global
    ):
        return False
    return not any(addr in net for net in _BLOCKED_V4)


def _is_public_v6(addr: ipaddress.IPv6Address) -> bool:
    if addr.scope_id:
        return False  # zone indices only make sense for non-global scopes
    mapped = addr.ipv4_mapped
    if mapped is not None:
        return _is_public_v4(mapped)  # ::ffff:a.b.c.d is delivered to a.b.c.d
    if addr in _NAT64_WKP:
        return _is_public_v4(ipaddress.IPv4Address(int(addr) & 0xFFFFFFFF))
    if addr.sixtofour is not None or addr.teredo is not None:
        return False  # transition tunnels that may embed any IPv4 address: never public
    if (
        addr.is_multicast
        or addr.is_private
        or addr.is_loopback
        or addr.is_link_local
        or addr.is_site_local
        or addr.is_reserved
        or addr.is_unspecified
        or not addr.is_global
    ):
        return False
    return not any(addr in net for net in _BLOCKED_V6)


def is_public_ip(ip: str) -> bool:
    """True only for a canonically written, globally routable IP address.

    False for private, loopback, link-local (incl. 169.254.169.254), multicast, reserved,
    unspecified, shared 100.64.0.0/10, 192.0.0.0/24, benchmarking 198.18.0.0/15, documentation
    ranges, IPv6 ULA/link-local/site-local, IPv4-compatible IPv6, IPv4-mapped / NAT64 64:ff9b::/96
    addresses whose embedded IPv4 is not public, every 6to4 (2002::/16) and Teredo (2001::/32)
    address, addresses with a zone index, and anything that is not a canonical literal (e.g.
    ``0x7f000001``, ``010.8.8.8``, surrounding whitespace). Uses ``ipaddress`` (``is_global``) plus
    explicit block lists.
    """
    addr = _parse_canonical_ip(ip)
    if addr is None:
        return False
    if isinstance(addr, ipaddress.IPv4Address):
        return _is_public_v4(addr)
    return _is_public_v6(addr)


# ----------------------------------------------------------------------------------------------
# URLs
# ----------------------------------------------------------------------------------------------

_SCHEME_RE = re.compile(r"([A-Za-z][A-Za-z0-9+.\-]*):")
_FORBIDDEN_CATEGORIES = frozenset({"Cc", "Cf", "Cs", "Co", "Cn", "Zs", "Zl", "Zp"})
# Path characters kept verbatim; everything else outside quote()'s always-safe set is
# percent-encoded (UTF-8), mirroring the browser's path percent-encode set.
_PATH_SAFE = "/:@!$&'()*+,;=%[]|^"
_SINGLE_DOT = frozenset({".", "%2e"})
_DOUBLE_DOT = frozenset({"..", ".%2e", "%2e.", "%2e%2e"})
_DEFAULT_PORTS = {"http": 80, "https": 443}


@dataclass(frozen=True, slots=True)
class _UrlParts:
    scheme: str
    userinfo: str | None
    host: str
    port: str | None
    path: str
    query: str | None


def _check_characters(url: str) -> None:
    for ch in url:
        code = ord(ch)
        if ch == "\\" or code <= 0x20 or code == 0x7F:
            raise PolicyViolation(
                ViolationCode.BAD_URL, "URL contains whitespace, control characters or backslashes"
            )
        if code > 0x7F and unicodedata.category(ch) in _FORBIDDEN_CATEGORIES:
            raise PolicyViolation(ViolationCode.BAD_URL, "URL contains invisible or control characters")


def _split_scheme(url: str) -> tuple[str, str]:
    match = _SCHEME_RE.match(url)
    if match is None:
        raise PolicyViolation(ViolationCode.SCHEME, "URL must start with a scheme such as https://")
    return match.group(1).lower(), url[match.end() :]


def _split_hierarchical(scheme: str, rest: str) -> _UrlParts:
    if not rest.startswith("//"):
        raise PolicyViolation(ViolationCode.BAD_URL, "expected '//' after the scheme")
    rest = rest[2:]
    end = len(rest)
    for separator in "/?#":
        index = rest.find(separator)
        if index != -1:
            end = min(end, index)
    authority, remainder = rest[:end], rest[end:]
    remainder = remainder.split("#", 1)[0]
    path, question, query = remainder.partition("?")
    userinfo: str | None = None
    if "@" in authority:
        userinfo, _, authority = authority.rpartition("@")
    if authority.startswith("["):
        close = authority.find("]")
        if close == -1:
            raise PolicyViolation(ViolationCode.BAD_HOST, "unterminated IPv6 literal")
        host, after = authority[: close + 1], authority[close + 1 :]
        if after and not after.startswith(":"):
            raise PolicyViolation(ViolationCode.BAD_HOST, "unexpected characters after IPv6 literal")
        port = after[1:] if after else None
    else:
        host, colon, port_text = authority.partition(":")
        port = port_text if colon else None
    return _UrlParts(scheme, userinfo, host, port, path, query if question else None)


def _parse_port(text: str | None) -> int | None:
    """None/'' -> None (scheme default). Otherwise 1-5 ASCII digits in 1..65535, else PORT."""
    if text is None or text == "":
        return None
    if not (text.isascii() and text.isdigit()) or len(text) > 5:
        raise PolicyViolation(ViolationCode.PORT, "port must be a number between 1 and 65535")
    value = int(text)
    if not 1 <= value <= 65535:
        raise PolicyViolation(ViolationCode.PORT, "port must be a number between 1 and 65535")
    return value


def _target_host(raw: str) -> str:
    """Canonical DNS host for a navigation target; IP literals of any notation are refused.

    ``is_ip_literal`` already applies the same IDNA mapping as ``normalize_host`` (fullwidth digits,
    ideographic dots), so a host that only becomes an IP address after mapping is refused here too.
    """
    if not raw:
        raise PolicyViolation(ViolationCode.BAD_HOST, "URL has no host")
    if raw.startswith("[") or is_ip_literal(raw):
        raise PolicyViolation(ViolationCode.IP_LITERAL, "targets must use a domain name, not an IP address")
    host = normalize_host(raw)
    if _ends_in_number(host):
        raise PolicyViolation(ViolationCode.BAD_HOST, "the last label of the host must not be numeric")
    return host


def _check_live_host(host: str) -> None:
    for suffix in RESERVED_SUFFIXES:
        if host == suffix or host.endswith("." + suffix):
            raise PolicyViolation(ViolationCode.RESERVED_NAME, f"'.{suffix}' names are not public websites")
    if "." not in host:
        raise PolicyViolation(ViolationCode.BAD_HOST, "host must be a fully qualified domain name")


def _fixture_host_allowed(host: str, fixture_hosts: Iterable[str]) -> bool:
    if isinstance(fixture_hosts, (str, bytes)):
        raise TypeError("fixture_hosts must be a collection of host names, not a string")
    demo_pattern = False
    allowed: set[str] = set()
    for entry in fixture_hosts:
        if not isinstance(entry, str):
            continue
        if entry.lower() == DEMO_FIXTURE_HOSTS:
            demo_pattern = True
            continue
        try:
            allowed.add(normalize_host(entry))
        except PolicyViolation:
            continue  # an invalid entry can never match anything
    return host in allowed or (demo_pattern and DEMO_HOST_RE.fullmatch(host) is not None)


def _normalize_path(path: str) -> str:
    """Empty -> '/'; resolve dot segments (incl. %2e forms); percent-encode unsafe characters."""
    if not path:
        return "/"
    segments = path.split("/")
    output: list[str] = []
    for segment in segments[1:]:
        lowered = segment.lower()
        if lowered in _SINGLE_DOT:
            continue
        if lowered in _DOUBLE_DOT:
            if output:
                output.pop()
            continue
        output.append(segment)
    normalized = "/" + "/".join(output)
    if segments[-1].lower() in _SINGLE_DOT | _DOUBLE_DOT and not normalized.endswith("/"):
        normalized += "/"
    return quote(normalized, safe=_PATH_SAFE)


def validate_target_url(
    url: str,
    *,
    mode: RunMode,
    fixture_hosts: frozenset[str] = frozenset(),
    fixture_port: int | None = None,
) -> str:
    """Validate an owner-supplied target URL and return its canonical form.

    Both modes: at most 2048 characters (TOO_LONG); no whitespace, control/invisible characters or
    backslashes (BAD_URL); no userinfo (USERINFO); host must be a DNS name, never an IP literal in
    any notation (IP_LITERAL); valid host labels (BAD_HOST); no query string, not even a bare "?"
    (QUERY_NOT_ALLOWED); the fragment is dropped; the path is normalised (empty -> '/', dot
    segments resolved, unsafe characters percent-encoded).

    LIVE: scheme https (SCHEME); port absent or 443, an explicit :443 is removed (PORT); the host
    contains a dot (BAD_HOST) and is not localhost or under a reserved suffix such as .local,
    .internal or .test (RESERVED_NAME).

    FIXTURE: scheme http (SCHEME); host in ``fixture_hosts``, or matching
    ``demo-[a-z0-9]{6,32}.fixture.test`` when ``'demo-*.fixture.test'`` is in ``fixture_hosts``
    (NOT_FIXTURE_HOST); the effective port (default 80) must equal ``fixture_port`` (PORT).
    """
    run_mode = RunMode(mode)
    if not isinstance(url, str):
        raise PolicyViolation(ViolationCode.BAD_URL, "URL must be a string")
    if len(url) > MAX_URL_LENGTH:
        raise PolicyViolation(ViolationCode.TOO_LONG, f"URL is longer than {MAX_URL_LENGTH} characters")
    if not url:
        raise PolicyViolation(ViolationCode.BAD_URL, "URL is empty")
    _check_characters(url)
    scheme, rest = _split_scheme(url)
    required_scheme = "https" if run_mode is RunMode.LIVE else "http"
    if scheme != required_scheme:
        raise PolicyViolation(ViolationCode.SCHEME, f"{run_mode.value} targets must use {required_scheme}://")
    parts = _split_hierarchical(scheme, rest)
    if parts.userinfo is not None:
        raise PolicyViolation(ViolationCode.USERINFO, "credentials are not allowed in the URL")
    port = _parse_port(parts.port)
    host = _target_host(parts.host)
    if run_mode is RunMode.LIVE:
        _check_live_host(host)
        if port not in (None, LIVE_PORT):
            raise PolicyViolation(ViolationCode.PORT, "LIVE targets must use the default HTTPS port 443")
        authority = host
    else:
        if not _fixture_host_allowed(host, fixture_hosts):
            raise PolicyViolation(ViolationCode.NOT_FIXTURE_HOST, "host is not an approved fixture host")
        effective_port = FIXTURE_DEFAULT_PORT if port is None else port
        if isinstance(fixture_port, bool) or fixture_port != effective_port:
            raise PolicyViolation(ViolationCode.PORT, "port does not match the fixture port")
        authority = host if effective_port == FIXTURE_DEFAULT_PORT else f"{host}:{effective_port}"
    if parts.query is not None:
        raise PolicyViolation(ViolationCode.QUERY_NOT_ALLOWED, "target URLs must not contain a query string")
    canonical = f"{scheme}://{authority}{_normalize_path(parts.path)}"
    if len(canonical) > MAX_URL_LENGTH:
        raise PolicyViolation(ViolationCode.TOO_LONG, f"URL is longer than {MAX_URL_LENGTH} characters")
    return canonical


def same_origin_host(url: str) -> str:
    """Return the canonical host of an absolute http(s) URL, for allow-list comparisons.

    DNS names are normalised with :func:`normalize_host`; IP literals are returned in canonical
    form (IPv6 without brackets, obfuscated IPv4 decoded) so they can never match a name. Raises
    PolicyViolation: BAD_URL (malformed), SCHEME (not http/https), USERINFO, BAD_HOST.
    """
    if not isinstance(url, str) or not url:
        raise PolicyViolation(ViolationCode.BAD_URL, "URL must be a non-empty string")
    _check_characters(url)
    scheme, rest = _split_scheme(url)
    if scheme not in _DEFAULT_PORTS:
        raise PolicyViolation(ViolationCode.SCHEME, "only http and https URLs have a web origin")
    parts = _split_hierarchical(scheme, rest)
    if parts.userinfo is not None:
        raise PolicyViolation(ViolationCode.USERINFO, "credentials are not allowed in the URL")
    raw = parts.host
    if not raw:
        raise PolicyViolation(ViolationCode.BAD_HOST, "URL has no host")
    if raw.startswith("["):
        literal = _parse_ipv6(raw[1:-1]) if raw.endswith("]") else None
        if literal is None:
            raise PolicyViolation(ViolationCode.BAD_HOST, "invalid IPv6 literal")
        return str(literal)
    ipv4 = _parse_ipv4_browser(raw)
    if ipv4 is not None:
        return str(ipv4)
    host = normalize_host(raw)
    ipv4 = _parse_ipv4_browser(host)
    return str(ipv4) if ipv4 is not None else host


def normalize_url_for_compare(url: str) -> str:
    """Normalise a URL for equality comparison; never raises.

    Lower-cases scheme and host (IDNA hosts become punycode), drops the default port and the
    fragment, turns an empty path into '/', strips ONE trailing slash unless the path is '/', and
    keeps the query string. Unparseable input is returned stripped and without its fragment.
    """
    if not isinstance(url, str):
        return ""
    text = url.strip().split("#", 1)[0]
    try:
        parts = urlsplit(text)
        port = parts.port
    except ValueError:
        return text
    if not parts.netloc:
        return text  # not a hierarchical URL (mailto:, relative reference): compare verbatim
    scheme = parts.scheme.lower()
    path = parts.path or "/"
    if path != "/" and path.endswith("/"):
        path = path[:-1]
    query = f"?{parts.query}" if parts.query else ""
    host = parts.hostname or ""
    if ":" in host:
        host_text = f"[{host}]"
    else:
        try:
            host_text = normalize_host(host)
        except PolicyViolation:
            host_text = host
    netloc = host_text if port is None or port == _DEFAULT_PORTS.get(scheme) else f"{host_text}:{port}"
    if "@" in parts.netloc:
        netloc = f"{parts.netloc.rpartition('@')[0]}@{netloc}"
    return f"{scheme}://{netloc}{path}{query}"
