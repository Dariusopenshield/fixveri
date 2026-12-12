"""Unit tests for app.security.urlpolicy: the URL / host scope boundary (Directive F).

Every rule in the spec has at least one test; parser-differential and obfuscation cases are tested
explicitly because they are how SSRF filters are usually bypassed. Invisible and bidi characters
are built with chr() so the source file itself stays free of them.
"""

from __future__ import annotations

import pickle

import pytest

from app.domain.models import RunMode
from app.security.urlpolicy import (
    DEMO_FIXTURE_HOSTS,
    MAX_URL_LENGTH,
    PolicyViolation,
    ViolationCode,
    is_ip_literal,
    is_public_ip,
    normalize_host,
    normalize_url_for_compare,
    same_origin_host,
    validate_target_url,
)

DEMO_HOST = "demo-abc123.fixture.test"
FIXTURE_PORT = 8765
DEMO_HOSTS = frozenset({DEMO_FIXTURE_HOSTS})

RLO = chr(0x202E)  # right-to-left override
ZWSP = chr(0x200B)  # zero-width space
ZWJ = chr(0x200D)  # zero-width joiner
SOFT_HYPHEN = chr(0xAD)
NBSP = chr(0xA0)


def live(url: object) -> str:
    return validate_target_url(url, mode=RunMode.LIVE)  # type: ignore[arg-type]


def fixture(url: str, hosts: frozenset[str] = DEMO_HOSTS, port: object = FIXTURE_PORT) -> str:
    return validate_target_url(url, mode=RunMode.FIXTURE, fixture_hosts=hosts, fixture_port=port)  # type: ignore[arg-type]


def code_of(fn, *args, **kwargs) -> str:
    with pytest.raises(PolicyViolation) as info:
        fn(*args, **kwargs)
    assert isinstance(info.value.code, str)
    return info.value.code


# ----------------------------------------------------------------------------------------------
# PolicyViolation
# ----------------------------------------------------------------------------------------------


def test_policy_violation_carries_code_and_detail() -> None:
    exc = PolicyViolation(ViolationCode.SCHEME, "LIVE targets must use https://")
    assert exc.code == "SCHEME" and type(exc.code) is str
    assert exc.detail == "LIVE targets must use https://"
    assert str(exc) == "SCHEME: LIVE targets must use https://"
    assert str(PolicyViolation("PORT")) == "PORT"


def test_policy_violation_survives_pickling() -> None:
    clone = pickle.loads(pickle.dumps(PolicyViolation("BAD_HOST", "empty label")))
    assert (clone.code, clone.detail) == ("BAD_HOST", "empty label")


def test_violation_details_never_echo_credentials() -> None:
    with pytest.raises(PolicyViolation) as info:
        live("https://admin:hunter2@example.com/")
    assert "hunter2" not in str(info.value) and "admin" not in str(info.value)


# ----------------------------------------------------------------------------------------------
# normalize_host
# ----------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("Example.COM", "example.com"),
        ("example.com.", "example.com"),  # exactly one trailing dot is stripped
        ("bücher.de", "xn--bcher-kva.de"),  # unicode label -> punycode
        ("BÜCHER.de", "xn--bcher-kva.de"),  # case-folded before encoding
        ("XN--BCHER-KVA.de", "xn--bcher-kva.de"),
        ("xn--strae-oqa.de", "xn--strae-oqa.de"),  # IDNA2008 A-label accepted as written
        ("ｅｘａｍｐｌｅ.com", "example.com"),  # fullwidth letters
        ("example。com", "example.com"),  # ideographic full stop is a label separator
        ("example．com", "example.com"),
        ("my_shop.example.com", "my_shop.example.com"),
        ("a" * 63 + ".com", "a" * 63 + ".com"),
        ("localhost", "localhost"),  # names are only canonicalised here, policy is elsewhere
    ],
)
def test_normalize_host_canonicalises(raw: str, expected: str) -> None:
    assert normalize_host(raw) == expected


@pytest.mark.parametrize(
    "raw",
    [
        "",
        ".",
        "example.com..",  # only ONE trailing dot is stripped -> empty label
        "a..b",
        ".example.com",
        "-bad.com",
        "bad-.com",
        "a" * 64 + ".com",  # label longer than 63
        ".".join(["a" * 60] * 5),  # 304 characters > 253
        "exa mple.com",
        "exa%6dple.com",  # percent-encoded host
        "ex*ample.com",
        "ex@mple.com",
        "straße.de",  # IDNA deviation character (sharp s)
        f"exa{ZWJ}mple.com",  # zero-width joiner (deviation character)
        "xn--zz.com",  # invalid punycode
        "xn--a-.com",  # punycode that decodes to plain ASCII
        "a․b.com",  # maps to a dot inside one label
        f"{SOFT_HYPHEN}.com",  # label that maps to nothing
    ],
)
def test_normalize_host_rejects_invalid(raw: str) -> None:
    assert code_of(normalize_host, raw) == "BAD_HOST"


@pytest.mark.parametrize("raw", [None, b"example.com", 42])
def test_normalize_host_rejects_non_strings(raw: object) -> None:
    assert code_of(normalize_host, raw) == "BAD_HOST"


# ----------------------------------------------------------------------------------------------
# is_ip_literal
# ----------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "host",
    [
        "127.0.0.1",
        "8.8.8.8",
        "127.0.0.1.",  # trailing dot
        "::1",
        "[::1]",
        "2001:db8::1",
        "[2001:db8::1]",
        "::ffff:127.0.0.1",
        "fe80::1%eth0",
        "2130706433",  # single decimal integer
        "4294967295",
        "0x7f000001",  # hex integer
        "0X7F000001",
        "0177.0.0.1",  # octal first part
        "0x7f.1",
        "127.1",  # short forms
        "127.0.1",
        "0",
        "0x",
        "１２７.0.0.1",  # fullwidth digits, IDNA-mapped by browsers
        "127。0。0。1",  # ideographic dots
    ],
)
def test_is_ip_literal_true(host: str) -> None:
    assert is_ip_literal(host) is True


@pytest.mark.parametrize(
    "host",
    [
        "example.com",
        "localhost",
        "",
        "4294967296",  # overflows IPv4
        "1.2.3.4.5",
        "256.1.1.1",
        "09.1.1.1",  # invalid octal digit
        "1.2.3.4 ",
        "[example.com]",
        "::g",
        "a.1",
        "1e3",
        "9" * 900,  # long numeric input is handled without int-conversion errors
        None,
    ],
)
def test_is_ip_literal_false(host: object) -> None:
    assert is_ip_literal(host) is False  # type: ignore[arg-type]


# ----------------------------------------------------------------------------------------------
# is_public_ip
# ----------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "ip",
    [
        "8.8.8.8",
        "1.1.1.1",
        "93.184.216.34",
        "2606:4700:4700::1111",
        "[2606:4700:4700::1111]",
        "::ffff:8.8.8.8",  # mapped address delivered to a public IPv4
        "64:ff9b::808:808",  # NAT64 embedding a public IPv4
    ],
)
def test_is_public_ip_true(ip: str) -> None:
    assert is_public_ip(ip) is True


@pytest.mark.parametrize(
    "ip",
    [
        # IPv4 special-purpose ranges
        "0.0.0.0",
        "0.1.2.3",
        "10.0.0.5",
        "100.64.0.1",  # shared address space
        "100.127.255.254",
        "127.0.0.1",
        "127.255.255.254",
        "169.254.169.254",  # cloud metadata
        "169.254.0.1",
        "172.16.0.1",
        "172.31.255.255",
        "192.0.0.1",
        "192.0.0.9",  # is_global says True; 192.0.0.0/24 must still be blocked
        "192.0.0.10",
        "192.0.2.1",  # TEST-NET-1
        "192.88.99.1",  # deprecated 6to4 relay anycast
        "192.168.1.1",
        "198.18.0.1",  # benchmarking
        "198.19.255.255",
        "198.51.100.7",  # TEST-NET-2
        "203.0.113.10",  # TEST-NET-3
        "224.0.0.1",  # multicast (is_global says True)
        "239.255.255.250",
        "240.0.0.1",
        "255.255.255.255",
        # IPv6
        "::",
        "::1",
        "[::1]",
        "fc00::1",
        "fd12:3456::1",  # ULA
        "fe80::1",  # link-local
        "fe80::1%eth0",
        "fec0::1",  # deprecated site-local (is_global says True)
        "ff02::1",  # multicast
        "2001:db8::1",  # documentation
        "3fff::1",
        "100::1",
        "2001:20::1",  # ORCHIDv2 (is_global says True)
        "::ffff:127.0.0.1",  # IPv4-mapped loopback
        "::ffff:10.0.0.5",
        "::ffff:169.254.169.254",
        "::ffff:224.0.0.1",  # mapped multicast: is_global says True, the embedded IPv4 decides
        "::ffff:192.0.0.9",
        "::ffff:192.88.99.1",
        "::127.0.0.1",  # IPv4-compatible (is_global says True)
        "::8.8.8.8",  # IPv4-compatible addresses are never public
        "2002:7f00:1::1",  # 6to4 embedding 127.0.0.1
        "2002:a00:5::1",  # 6to4 embedding 10.0.0.5
        "2002:808:808::1",  # 6to4 is never public
        "2001:0:4136:e378:8000:63bf:80ff:fffe",  # Teredo, client 127.0.0.1
        "64:ff9b::7f00:1",  # NAT64 embedding 127.0.0.1 (is_global says True)
        "64:ff9b::a9fe:a9fe",  # NAT64 embedding 169.254.169.254
        "64:ff9b::a00:5",  # NAT64 embedding 10.0.0.5
        "64:ff9b:1::808:808",  # local-use NAT64
        "2606:4700:4700::1111%eth0",  # zone index on a global address
        # not canonical / not an address: fail closed
        "0x7f000001",
        "2130706433",
        "010.8.8.8",  # leading zeros are ambiguous (octal vs decimal)
        "8.8.8.8 ",
        " 8.8.8.8",
        "8.8.8",
        "example.com",
        "",
        None,
        8,
    ],
)
def test_is_public_ip_false(ip: object) -> None:
    assert is_public_ip(ip) is False  # type: ignore[arg-type]


# ----------------------------------------------------------------------------------------------
# validate_target_url - LIVE
# ----------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://example.com", "https://example.com/"),  # empty path -> '/'
        ("HTTPS://Example.COM/Path", "https://example.com/Path"),  # path case preserved
        ("https://example.com:443/a", "https://example.com/a"),  # explicit :443 removed
        ("https://example.com:0443/a", "https://example.com/a"),
        ("https://example.com:/a", "https://example.com/a"),  # empty port = default
        ("https://example.com/a#section", "https://example.com/a"),  # fragment dropped
        ("https://good.com#@evil.com/", "https://good.com/"),  # '@' after '#' is not userinfo
        ("https://example.com./", "https://example.com/"),
        ("https://bücher.de/", "https://xn--bcher-kva.de/"),
        ("https://example.com/a/./b/../c", "https://example.com/a/c"),
        ("https://example.com/a/%2e%2e/b", "https://example.com/b"),
        ("https://example.com/a/b/..", "https://example.com/a/"),
        ("https://example.com/..", "https://example.com/"),
        ("https://example.com/café", "https://example.com/caf%C3%A9"),
        ("https://example.com/a%20b", "https://example.com/a%20b"),  # existing escapes kept
        ('https://example.com/a"b<c>', "https://example.com/a%22b%3Cc%3E"),
        ("https://shop.example.co.uk/pricing/", "https://shop.example.co.uk/pricing/"),
        ("https://localhost.example.com/", "https://localhost.example.com/"),  # public subdomain
    ],
)
def test_live_valid_urls_are_canonicalised(url: str, expected: str) -> None:
    assert live(url) == expected


@pytest.mark.parametrize(
    ("url", "code"),
    [
        ("http://example.com/", "SCHEME"),
        ("ftp://example.com/", "SCHEME"),
        ("wss://example.com/", "SCHEME"),
        ("javascript:alert(1)", "SCHEME"),
        ("data:text/html,hi", "SCHEME"),
        ("example.com/", "SCHEME"),
        ("//example.com/", "SCHEME"),
        ("https://user@example.com/", "USERINFO"),
        ("https://user:pw@example.com/", "USERINFO"),
        ("https://@example.com/", "USERINFO"),
        ("https://example.com:443@evil.com/", "USERINFO"),
        ("https://evil.com%2f@good.com/", "USERINFO"),
        ("https://example.com:8443/", "PORT"),
        ("https://example.com:80/", "PORT"),
        ("https://example.com:0/", "PORT"),
        ("https://example.com:99999/", "PORT"),
        ("https://example.com:44a/", "PORT"),
        ("https://example.com:443:443/", "PORT"),
        ("https://example.com:+443/", "PORT"),
        ("https://127.0.0.1/", "IP_LITERAL"),
        ("https://8.8.8.8/", "IP_LITERAL"),
        ("https://127.0.0.1./", "IP_LITERAL"),
        ("https://[::1]/", "IP_LITERAL"),
        ("https://[2606:4700:4700::1111]/", "IP_LITERAL"),
        ("https://[::ffff:127.0.0.1]:443/", "IP_LITERAL"),
        ("https://2130706433/", "IP_LITERAL"),
        ("https://0x7f000001/", "IP_LITERAL"),
        ("https://0177.0.0.1/", "IP_LITERAL"),
        ("https://127.1/", "IP_LITERAL"),
        ("https://１２７.0.0.1/", "IP_LITERAL"),
        ("https:///path", "BAD_HOST"),
        ("https://exa_mple..com/", "BAD_HOST"),
        ("https://shopfront/", "BAD_HOST"),  # single label
        ("https://foo.123/", "BAD_HOST"),  # numeric last label
        ("https://foo.0x1f/", "BAD_HOST"),
        ("https://1.2.3.4.5/", "BAD_HOST"),
        ("https://999.1.1.1/", "BAD_HOST"),
        ("https://-bad.example.com/", "BAD_HOST"),
        ("https://straße.de/", "BAD_HOST"),
        ("https://[::1/", "BAD_HOST"),
        ("https://ex%61mple.com/", "BAD_HOST"),
        ("https://localhost/", "RESERVED_NAME"),
        ("https://LOCALHOST./", "RESERVED_NAME"),
        ("https://app.localhost/", "RESERVED_NAME"),
        ("https://printer.local/", "RESERVED_NAME"),
        ("https://db.internal/", "RESERVED_NAME"),
        ("https://nas.lan/", "RESERVED_NAME"),
        ("https://router.home/", "RESERVED_NAME"),
        ("https://wiki.corp/", "RESERVED_NAME"),
        ("https://site.test/", "RESERVED_NAME"),
        ("https://www.example/", "RESERVED_NAME"),
        ("https://x.invalid/", "RESERVED_NAME"),
        ("https://1.0.0.127.in-addr.arpa/", "RESERVED_NAME"),
        ("https://hidden.onion/", "RESERVED_NAME"),
        ("https://intranet/", "RESERVED_NAME"),  # reserved name wins over the single-label rule
        ("https://example.com/?a=1", "QUERY_NOT_ALLOWED"),
        ("https://example.com/?", "QUERY_NOT_ALLOWED"),
        ("https://example.com?x", "QUERY_NOT_ALLOWED"),
        ("https://good.com?@evil.com/", "QUERY_NOT_ALLOWED"),
        ("https://exa mple.com/", "BAD_URL"),
        ("https://example.com/a b", "BAD_URL"),
        (" https://example.com/", "BAD_URL"),
        ("https://example.com/\t", "BAD_URL"),
        ("https://example.com/\n", "BAD_URL"),
        ("https://example.com/\x00", "BAD_URL"),
        ("https://evil.com\\@good.com/", "BAD_URL"),  # browsers read '\' as '/'
        (f"https://example.com/{RLO}lmth", "BAD_URL"),  # bidi override
        (f"https://exa{ZWSP}mple.com/", "BAD_URL"),  # zero-width space
        (f"https://example.com/{NBSP}", "BAD_URL"),  # no-break space
        ("https:example.com/", "BAD_URL"),
        ("https:/example.com/", "BAD_URL"),
        ("", "BAD_URL"),
    ],
)
def test_live_rejections_have_specific_codes(url: str, code: str) -> None:
    assert code_of(live, url) == code


@pytest.mark.parametrize("url", [None, b"https://example.com/", 12])
def test_non_string_url_is_bad_url(url: object) -> None:
    assert code_of(live, url) == "BAD_URL"


def test_raw_url_longer_than_limit_is_too_long() -> None:
    url = "https://example.com/" + "a" * MAX_URL_LENGTH
    assert code_of(live, url) == "TOO_LONG"


def test_url_at_limit_is_accepted() -> None:
    url = "https://example.com/" + "a" * (MAX_URL_LENGTH - len("https://example.com/"))
    assert len(url) == MAX_URL_LENGTH
    assert live(url) == url


def test_canonical_url_longer_than_limit_is_too_long() -> None:
    url = "https://example.com/" + "é" * 1000  # 1020 chars raw, 6020 after percent-encoding
    assert len(url) <= MAX_URL_LENGTH
    assert code_of(live, url) == "TOO_LONG"


def test_invalid_mode_is_rejected() -> None:
    with pytest.raises(ValueError):
        validate_target_url("https://example.com/", mode="SOMETIMES")  # type: ignore[arg-type]


def test_mode_may_be_given_as_its_string_value() -> None:
    assert validate_target_url("https://example.com", mode="LIVE") == "https://example.com/"  # type: ignore[arg-type]


# ----------------------------------------------------------------------------------------------
# validate_target_url - FIXTURE
# ----------------------------------------------------------------------------------------------


def test_fixture_demo_host_is_accepted() -> None:
    url = f"http://{DEMO_HOST}:{FIXTURE_PORT}/"
    assert fixture(url) == url


def test_fixture_explicit_host_is_normalised_and_accepted() -> None:
    result = fixture(f"http://Shop.Fixture.Test:{FIXTURE_PORT}/a#x", hosts=frozenset({"shop.fixture.test"}))
    assert result == f"http://shop.fixture.test:{FIXTURE_PORT}/a"


def test_fixture_default_port_80_is_omitted_from_canonical_url() -> None:
    assert fixture(f"http://{DEMO_HOST}/", port=80) == f"http://{DEMO_HOST}/"
    assert fixture(f"http://{DEMO_HOST}:80/x", port=80) == f"http://{DEMO_HOST}/x"


@pytest.mark.parametrize(
    "host",
    ["demo-abcdef.fixture.test", "demo-" + "a" * 32 + ".fixture.test", "DEMO-ABC123.FIXTURE.TEST"],
)
def test_fixture_demo_pattern_boundaries_accepted(host: str) -> None:
    assert fixture(f"http://{host}:{FIXTURE_PORT}/") == f"http://{host.lower()}:{FIXTURE_PORT}/"


@pytest.mark.parametrize(
    "host",
    [
        "demo-abcde.fixture.test",  # 5 characters
        "demo-" + "a" * 33 + ".fixture.test",  # 33 characters
        "demo-abc_123.fixture.test",
        "x.demo-abc123.fixture.test",
        "demo-abc123.fixture.test.evil.com",
        "example.com",
    ],
)
def test_fixture_rejects_hosts_outside_the_pattern(host: str) -> None:
    assert code_of(fixture, f"http://{host}:{FIXTURE_PORT}/") == "NOT_FIXTURE_HOST"


def test_fixture_demo_pattern_requires_the_wildcard_entry() -> None:
    url = f"http://{DEMO_HOST}:{FIXTURE_PORT}/"
    assert code_of(fixture, url, hosts=frozenset({"shop.fixture.test"})) == "NOT_FIXTURE_HOST"
    assert code_of(fixture, url, hosts=frozenset()) == "NOT_FIXTURE_HOST"


def test_fixture_ignores_invalid_allow_list_entries() -> None:
    hosts = frozenset({"bad host!", DEMO_FIXTURE_HOSTS})
    assert fixture(f"http://{DEMO_HOST}:{FIXTURE_PORT}/", hosts=hosts)


def test_fixture_hosts_must_be_a_collection_not_a_string() -> None:
    with pytest.raises(TypeError):
        fixture(f"http://{DEMO_HOST}:{FIXTURE_PORT}/", hosts=DEMO_FIXTURE_HOSTS)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("url", "port", "code"),
    [
        (f"https://{DEMO_HOST}:{FIXTURE_PORT}/", FIXTURE_PORT, "SCHEME"),
        (f"http://{DEMO_HOST}:{FIXTURE_PORT + 1}/", FIXTURE_PORT, "PORT"),
        (f"http://{DEMO_HOST}/", FIXTURE_PORT, "PORT"),  # default 80 != fixture port
        (f"http://{DEMO_HOST}:{FIXTURE_PORT}/", None, "PORT"),  # no fixture port configured
        (f"http://{DEMO_HOST}:{FIXTURE_PORT}/", str(FIXTURE_PORT), "PORT"),
        (f"http://{DEMO_HOST}:1/", True, "PORT"),  # bool is not a port
        (f"http://user@{DEMO_HOST}:{FIXTURE_PORT}/", FIXTURE_PORT, "USERINFO"),
        (f"http://{DEMO_HOST}:{FIXTURE_PORT}/?scenario=1", FIXTURE_PORT, "QUERY_NOT_ALLOWED"),
        (f"http://{DEMO_HOST}:{FIXTURE_PORT}/a b", FIXTURE_PORT, "BAD_URL"),
        (f"http://127.0.0.1:{FIXTURE_PORT}/", FIXTURE_PORT, "IP_LITERAL"),
        (f"http://[::1]:{FIXTURE_PORT}/", FIXTURE_PORT, "IP_LITERAL"),
    ],
)
def test_fixture_rejections_have_specific_codes(url: str, port: object, code: str) -> None:
    assert code_of(fixture, url, port=port) == code


def test_fixture_rejects_ip_literals_even_when_listed() -> None:
    hosts = frozenset({"127.0.0.1"})
    assert code_of(fixture, f"http://127.0.0.1:{FIXTURE_PORT}/", hosts=hosts) == "IP_LITERAL"


def test_reserved_names_apply_to_live_only() -> None:
    # The fixture network deliberately lives under .test; LIVE never may.
    assert fixture(f"http://{DEMO_HOST}:{FIXTURE_PORT}/")
    assert code_of(live, f"https://{DEMO_HOST}/") == "RESERVED_NAME"


# ----------------------------------------------------------------------------------------------
# same_origin_host
# ----------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("url", "host"),
    [
        ("https://Example.com:8443/x?y=1#z", "example.com"),
        ("http://bücher.de/", "xn--bcher-kva.de"),
        ("https://example.com./", "example.com"),
        ("https://127.1/", "127.0.0.1"),  # obfuscated IPv4 decoded, never matches a name
        ("https://0x7f000001/", "127.0.0.1"),
        ("https://[0:0::1]/", "::1"),
        ("https://１２７.0.0.1/", "127.0.0.1"),
    ],
)
def test_same_origin_host_returns_canonical_host(url: str, host: str) -> None:
    assert same_origin_host(url) == host


@pytest.mark.parametrize(
    ("url", "code"),
    [
        ("mailto:someone@example.com", "SCHEME"),
        ("javascript:alert(1)", "SCHEME"),
        ("/relative/path", "SCHEME"),
        ("https://user@example.com/", "USERINFO"),
        ("https:///x", "BAD_HOST"),
        ("https://a..b/", "BAD_HOST"),
        ("https://[::1/", "BAD_HOST"),
        ("https://[nonsense]/", "BAD_HOST"),
        ("https://exa mple.com/", "BAD_URL"),
        ("https://evil.com\\@good.com/", "BAD_URL"),
        ("", "BAD_URL"),
    ],
)
def test_same_origin_host_rejects(url: str, code: str) -> None:
    assert code_of(same_origin_host, url) == code


# ----------------------------------------------------------------------------------------------
# normalize_url_for_compare
# ----------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("HTTPS://Example.COM:443/Pricing/", "https://example.com/Pricing"),
        ("https://example.com", "https://example.com/"),
        ("https://example.com/", "https://example.com/"),
        ("https://example.com/a//", "https://example.com/a/"),  # only ONE trailing slash stripped
        ("https://example.com/a/?q=1#frag", "https://example.com/a?q=1"),  # query kept
        ("https://example.com/?b=2&a=1", "https://example.com/?b=2&a=1"),
        ("http://example.com:80/x", "http://example.com/x"),
        ("http://example.com:8080/x", "http://example.com:8080/x"),
        ("https://example.com:80/x", "https://example.com:80/x"),
        ("https://bücher.de/", "https://xn--bcher-kva.de/"),
        ("https://[::1]:443/", "https://[::1]/"),
        ("https://user@example.com/x/", "https://user@example.com/x"),
        ("  https://example.com/x  ", "https://example.com/x"),
        ("mailto:Someone@Example.com", "mailto:Someone@Example.com"),
        ("https://example.com:abc/", "https://example.com:abc/"),  # unparseable: returned as-is
    ],
)
def test_normalize_url_for_compare(url: str, expected: str) -> None:
    assert normalize_url_for_compare(url) == expected


def test_normalize_url_for_compare_makes_equivalent_urls_equal() -> None:
    assert normalize_url_for_compare("https://EXAMPLE.com:443/pricing/#top") == normalize_url_for_compare(
        "https://example.com/pricing"
    )
    assert normalize_url_for_compare("https://example.com/pricing?a=1") != normalize_url_for_compare(
        "https://example.com/pricing?a=2"
    )


def test_normalize_url_for_compare_never_raises_on_garbage() -> None:
    assert normalize_url_for_compare(None) == ""  # type: ignore[arg-type]
    assert isinstance(normalize_url_for_compare("http://[::1/"), str)
