"""Integration tests for the controlled demo fixtures (Directive D).

Every HTTP request goes to 127.0.0.1:<port> with an explicit Host header, and httpx runs with
trust_env=False so no system proxy is used: nothing leaves the machine. The one real-browser test
(marker `browser`) maps *.fixture.test to 127.0.0.1, resolves every other name to NOTFOUND and
aborts any request to a non-fixture host.
"""

from __future__ import annotations

import queue
import socket
import struct
import subprocess
import sys
import threading
import time
import zlib
from collections.abc import Callable, Iterator
from dataclasses import FrozenInstanceError
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, NamedTuple
from urllib.parse import urlsplit

import httpx
import pytest

from fixtures.server import (
    DEFAULT_CLI_PORT,
    FIXTURE_HEADER,
    REQUEST_LOG_LIMIT,
    FixtureServer,
    LoggedRequest,
    main,
    parse_host_header,
)
from fixtures.sites import (
    BANNER_TEXT,
    CDN_HOST,
    FEATURES_CSS,
    FEATURES_FIX_CSS,
    FIXTURE_DEFAULTS,
    INJECTION_TEXT,
    PIXEL_PNG,
    SCRIPT_LIKE_TEXT,
    SHARED_PATHS,
    SHOP_BROKEN_HOST,
    SHOP_FIXED_HOST,
    SLOW_DELAY_S,
    demo_host,
    demo_token_from_host,
    fixture_url,
    is_fixture_host,
)

PROJECT_ROOT = Path(__file__).resolve().parents[2]
HEADING = FIXTURE_DEFAULTS.expected_heading
CTA_NAME = FIXTURE_DEFAULTS.cta_name
CTA_PATH = FIXTURE_DEFAULTS.cta_path
DEMO_SITE = "demo0001"  # public routing label of demo-demo0001.fixture.test, not a credential
DEMO_HOST = demo_host(DEMO_SITE)
SITE_HOSTS = (SHOP_BROKEN_HOST, SHOP_FIXED_HOST, DEMO_HOST)
STATUSES = {"PASS", "FAIL", "INCONCLUSIVE", "SKIPPED", "A: FAIL / B: PASS"}

# Every shared path except /slow (tested separately because of its delay) and its status code.
SHARED_STATUS = {
    "/third-party": 200,
    "/missing-heading": 200,
    "/text-not-heading": 200,
    "/missing-cta": 200,
    "/hidden-cta": 200,
    "/ambiguous-cta": 200,
    "/duplicate-cta": 200,
    "/button-cta": 200,
    "/redirect-internal": 302,
    "/redirect-offsite": 302,
    "/redirect-loop": 302,
    "/server-error": 500,
    "/iframe-offsite": 200,
    "/beacon": 200,
    "/popup": 200,
    "/download": 200,
    "/sw": 200,
    "/sw.js": 200,
    "/injection": 200,
}


# ----------------------------------------------------------------------------------------------
# Helpers
# ----------------------------------------------------------------------------------------------


class Element(NamedTuple):
    tag: str
    attrs: dict[str, str]
    text: str


class Page(HTMLParser):
    """Minimal DOM summary: every element with its attributes and text, plus the body text."""

    VOID = frozenset({"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "source", "wbr"})

    def __init__(self, html: str) -> None:
        super().__init__(convert_charrefs=True)
        self.elements: list[Element] = []
        self._open: list[tuple[str, dict[str, str], list[str]]] = []
        self._body: list[str] = []
        self.feed(html)
        self.close()

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attributes = {k: v or "" for k, v in attrs}
        if tag in self.VOID:
            self.elements.append(Element(tag, attributes, ""))
        else:
            self._open.append((tag, attributes, []))

    def handle_endtag(self, tag: str) -> None:
        for i in range(len(self._open) - 1, -1, -1):
            if self._open[i][0] == tag:
                while len(self._open) > i:
                    t, a, buf = self._open.pop()
                    self.elements.append(Element(t, a, " ".join("".join(buf).split())))
                return

    def handle_data(self, data: str) -> None:
        for _, _, buf in self._open:
            buf.append(data)
        open_tags = {t for t, _, _ in self._open}
        if "body" in open_tags and not open_tags & {"script", "style"}:
            self._body.append(data)

    def find(self, tag: str) -> list[Element]:
        return [e for e in self.elements if e.tag == tag]

    def body_text(self) -> str:
        return " ".join("".join(self._body).split())

    def headings(self) -> list[str]:
        return [e.text for e in self.elements if e.tag in {"h1", "h2", "h3", "h4", "h5", "h6"}]

    def h1(self) -> list[str]:
        return [e.text for e in self.find("h1")]

    def cta_links(self) -> list[Element]:
        return [a for a in self.find("a") if a.text == CTA_NAME]

    def meta(self, name: str) -> str | None:
        return next((m.attrs.get("content") for m in self.find("meta") if m.attrs.get("name") == name), None)


def fetch(client: httpx.Client, host: str, path: str = "/", method: str = "GET", **kwargs: object) -> httpx.Response:
    return client.request(method, path, headers={"Host": host}, **kwargs)  # type: ignore[arg-type]


def local_get(port: int, host: str, path: str = "/", timeout: float = 5.0) -> httpx.Response:
    return httpx.get(f"http://127.0.0.1:{port}{path}", headers={"Host": host}, trust_env=False, timeout=timeout)


def raw_http(port: int, request: bytes) -> tuple[int, dict[str, str], bytes]:
    """Send raw bytes and read the whole response (the server closes after each response)."""
    with socket.create_connection(("127.0.0.1", port), timeout=5) as sock:
        sock.sendall(request)
        data = b""
        while chunk := sock.recv(65536):
            data += chunk
    head, _, body = data.partition(b"\r\n\r\n")
    status_line, *lines = head.decode("latin-1").split("\r\n")
    headers = {}
    for line in lines:
        name, _, value = line.partition(":")
        headers[name.strip().lower()] = value.strip()
    return int(status_line.split()[1]), headers, body


def wait_for(predicate: Callable[[], bool], timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() > deadline:
            raise AssertionError("condition not met in time")
        time.sleep(0.01)


@pytest.fixture(scope="module")
def server() -> Iterator[FixtureServer]:
    fx = FixtureServer()
    fx.start()
    yield fx
    fx.stop()


@pytest.fixture(scope="module")
def shared_client(server: FixtureServer) -> Iterator[httpx.Client]:
    with httpx.Client(base_url=f"http://127.0.0.1:{server.base_port}", trust_env=False, timeout=5.0) as c:
        yield c


@pytest.fixture
def fx(server: FixtureServer) -> FixtureServer:
    """The shared server, reset (all demo tokens back to A, empty request log) for each test."""
    server.reset()
    return server


@pytest.fixture
def client(fx: FixtureServer, shared_client: httpx.Client) -> httpx.Client:
    return shared_client


# ----------------------------------------------------------------------------------------------
# fixtures.sites helpers
# ----------------------------------------------------------------------------------------------


def test_fixture_defaults_values_and_access_styles() -> None:
    expected = {"expected_heading": "Ship faster with Acme Launch", "cta_name": "Register", "cta_path": "/register"}
    assert (FIXTURE_DEFAULTS.expected_heading, FIXTURE_DEFAULTS.cta_name, FIXTURE_DEFAULTS.cta_path) == (
        "Ship faster with Acme Launch",
        "Register",
        "/register",
    )
    assert dict(FIXTURE_DEFAULTS) == expected
    assert FIXTURE_DEFAULTS["cta_name"] == "Register"
    with pytest.raises(KeyError):
        FIXTURE_DEFAULTS["cta_href"]
    with pytest.raises(FrozenInstanceError):
        FIXTURE_DEFAULTS.cta_name = "Sign up"  # type: ignore[misc]


@pytest.mark.parametrize(
    ("host", "port", "path", "expected"),
    [
        (SHOP_BROKEN_HOST, 8701, "/", "http://shop-broken.fixture.test:8701/"),
        ("SHOP-FIXED.Fixture.Test", 8701, "/register", "http://shop-fixed.fixture.test:8701/register"),
        ("demo-abc123.fixture.test", 1, "/slow?x=1", "http://demo-abc123.fixture.test:1/slow?x=1"),
        (CDN_HOST, 65535, "/pixel.png", "http://cdn.fixture.test:65535/pixel.png"),
    ],
)
def test_fixture_url_builds_fixture_urls(host: str, port: int, path: str, expected: str) -> None:
    assert fixture_url(host, port, path) == expected


def test_fixture_url_default_path_is_root() -> None:
    assert fixture_url(SHOP_BROKEN_HOST, 8701) == "http://shop-broken.fixture.test:8701/"


@pytest.mark.parametrize(
    ("host", "port", "path"),
    [
        ("example.com", 8701, "/"),  # never a URL for a real site
        ("127.0.0.1", 8701, "/"),
        ("shop-broken.fixture.test:8701", 8701, "/"),
        ("demo-ab.fixture.test", 8701, "/"),
        ("shop-broken.fixture.test.evil.example", 8701, "/"),
        (SHOP_BROKEN_HOST, 0, "/"),
        (SHOP_BROKEN_HOST, 65536, "/"),
        (SHOP_BROKEN_HOST, True, "/"),
        (SHOP_BROKEN_HOST, 8701, "register"),
        (SHOP_BROKEN_HOST, 8701, "//evil.example/x"),
        (SHOP_BROKEN_HOST, 8701, "/a b"),
        (SHOP_BROKEN_HOST, 8701, ""),
    ],
)
def test_fixture_url_rejects_non_fixture_input(host: str, port: int, path: str) -> None:
    with pytest.raises(ValueError):
        fixture_url(host, port, path)


def test_demo_host_helpers() -> None:
    assert demo_host("abc123") == "demo-abc123.fixture.test"
    assert demo_token_from_host("DEMO-ABC123.fixture.test") == "abc123"
    assert demo_token_from_host("demo-" + "z" * 32 + ".fixture.test") == "z" * 32
    for host in ("demo-abc12.fixture.test", "demo-" + "a" * 33 + ".fixture.test", "demo-abc_123.fixture.test"):
        assert demo_token_from_host(host) is None
    for bad in ("abc12", "a" * 33, "ABC123", "abc-123", "", "abc 123"):
        with pytest.raises(ValueError):
            demo_host(bad)
    assert all(is_fixture_host(h) for h in (SHOP_BROKEN_HOST, SHOP_FIXED_HOST, CDN_HOST, DEMO_HOST))
    assert not any(is_fixture_host(h) for h in ("fixture.test", "evil.example", "demo-abc.fixture.test"))


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("shop-broken.fixture.test", "shop-broken.fixture.test"),
        ("SHOP-BROKEN.Fixture.Test:8701", "shop-broken.fixture.test"),
        (" shop-fixed.fixture.test ", "shop-fixed.fixture.test"),
        ("shop-fixed.fixture.test:", "shop-fixed.fixture.test"),
        ("127.0.0.1:80", "127.0.0.1"),
        ("[::1]:80", "[::1]"),
        ("a:b:c", None),
        ("shop-broken.fixture.test:123456", None),
        ("bad host", None),
        ("shop_broken.fixture.test", None),
        ("user@shop-broken.fixture.test", None),
        ("hést.fixture.test", None),
        ("", None),
    ],
)
def test_parse_host_header(value: str, expected: str | None) -> None:
    assert parse_host_header(value) == expected


# ----------------------------------------------------------------------------------------------
# Binding and lifecycle
# ----------------------------------------------------------------------------------------------


@pytest.mark.parametrize("host", ["0.0.0.0", "192.168.1.10", "10.0.0.1", "localhost", "::1", "", "127.0.0.1 "])
def test_binds_only_to_ipv4_loopback(host: str) -> None:
    with pytest.raises(ValueError):
        FixtureServer(host)


@pytest.mark.parametrize("port", [-1, 65536, True, "8701"])
def test_rejects_invalid_port(port: object) -> None:
    with pytest.raises(ValueError):
        FixtureServer(port=port)  # type: ignore[arg-type]


@pytest.mark.parametrize("delay", [-1.0, float("nan")])
def test_rejects_invalid_slow_delay(delay: float) -> None:
    with pytest.raises(ValueError):
        FixtureServer(slow_delay_s=delay)


def test_lifecycle_start_stop_restart() -> None:
    fx = FixtureServer()
    with pytest.raises(RuntimeError):
        _ = fx.base_port
    port = fx.start()
    try:
        assert port == fx.base_port > 0
        assert fx.host == "127.0.0.1"
        with pytest.raises(RuntimeError):
            fx.start()
        assert local_get(port, SHOP_FIXED_HOST).status_code == 200
        assert fx.url(SHOP_FIXED_HOST, "/register") == f"http://shop-fixed.fixture.test:{port}/register"
    finally:
        fx.stop()
    fx.stop()  # idempotent
    with pytest.raises(RuntimeError):
        _ = fx.base_port
    # Refused (Linux) or timed out (Windows retries refused loopback connects): both are OSError.
    with pytest.raises(OSError), socket.create_connection(("127.0.0.1", port), timeout=0.5):
        pass
    port2 = fx.start()  # restartable
    try:
        assert local_get(port2, SHOP_BROKEN_HOST).status_code == 200
    finally:
        fx.stop()


def test_context_manager_starts_and_stops() -> None:
    with FixtureServer() as fx:
        port = fx.base_port
        assert local_get(port, SHOP_BROKEN_HOST).status_code == 200
    with pytest.raises(RuntimeError):
        _ = fx.base_port


def test_busy_port_raises_oserror() -> None:
    with FixtureServer() as first, pytest.raises(OSError):
        FixtureServer(port=first.base_port).start()


# ----------------------------------------------------------------------------------------------
# Host routing
# ----------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("host", "label"),
    [
        (SHOP_BROKEN_HOST, "A"),
        (SHOP_FIXED_HOST, "B"),
        (f"{SHOP_BROKEN_HOST}:8701", "A"),  # port ignored
        ("SHOP-FIXED.FIXTURE.TEST", "B"),  # case-insensitive
        ("Shop-Broken.Fixture.Test:1", "A"),
        (DEMO_HOST, "A"),  # demo default
        ("demo-" + "9" * 32 + ".fixture.test", "A"),
        (CDN_HOST, "cdn"),
    ],
)
def test_host_routing(client: httpx.Client, host: str, label: str) -> None:
    response = fetch(client, host, "/pixel.png" if label == "cdn" else "/")
    assert response.status_code == 200
    assert response.headers[FIXTURE_HEADER] == label


@pytest.mark.parametrize(
    "host",
    [
        "example.com",
        "evil.example",
        "127.0.0.1",
        "localhost",
        "fixture.test",
        "shop-broken.fixture.test.",
        "shop-broken.fixture.test.evil.example",
        "www.shop-broken.fixture.test",
        "demo-abc12.fixture.test",
        "demo-" + "a" * 33 + ".fixture.test",
        "demo-abcdef.fixture.test.example",
        "[::1]:8701",
    ],
)
def test_unknown_hosts_get_421(client: httpx.Client, fx: FixtureServer, host: str) -> None:
    response = fetch(client, host)
    assert response.status_code == 421
    assert response.headers[FIXTURE_HEADER] == "none"
    assert BANNER_TEXT in response.text
    assert HEADING not in response.text
    assert fx.request_log() == [("GET", parse_host_header(host), "/")]


@pytest.mark.parametrize("value", ["shop-broken.fixture.test:abc", "shop broken.fixture.test", "shop_broken.fixture.test"])
def test_malformed_host_header_gets_400(client: httpx.Client, value: str) -> None:
    response = fetch(client, value)
    assert response.status_code == 400
    assert BANNER_TEXT in response.text


def test_missing_or_repeated_host_header_gets_400(fx: FixtureServer) -> None:
    status, headers, body = raw_http(fx.base_port, b"GET / HTTP/1.1\r\nConnection: close\r\n\r\n")
    assert status == 400 and BANNER_TEXT.encode() in body
    status, _, _ = raw_http(
        fx.base_port, f"GET / HTTP/1.1\r\nHost: {SHOP_BROKEN_HOST}\r\nHost: {SHOP_FIXED_HOST}\r\n\r\n".encode()
    )
    assert status == 400
    assert [entry.method for entry in fx.request_log()] == ["GET", "GET"]


def test_absolute_form_target_authority_wins_over_host(fx: FixtureServer) -> None:
    port = fx.base_port
    status, headers, body = raw_http(
        port, f"GET http://{SHOP_FIXED_HOST}:{port}/register?ref=1 HTTP/1.1\r\nHost: example.com\r\n\r\n".encode()
    )
    assert status == 200 and headers[FIXTURE_HEADER.lower()] == "B" and b"Create your account" in body
    status, _, _ = raw_http(port, f"GET http://evil.example/ HTTP/1.1\r\nHost: {SHOP_FIXED_HOST}\r\n\r\n".encode())
    assert status == 421
    assert fx.request_log() == [("GET", SHOP_FIXED_HOST, "/register"), ("GET", "evil.example", "/")]


def test_request_data_is_never_reflected(client: httpx.Client) -> None:
    for host, path in ((SHOP_FIXED_HOST, "/<b>x</b>"), ("<i>evil</i>.example", "/")):
        response = fetch(client, host, path)
        assert response.status_code in (400, 404)
        assert "<b>x" not in response.text and "<i>evil" not in response.text


# ----------------------------------------------------------------------------------------------
# Fixture A and Fixture B
# ----------------------------------------------------------------------------------------------


def test_fixture_a_home_plants_mobile_overflow(client: httpx.Client) -> None:
    response = fetch(client, SHOP_BROKEN_HOST)
    page = Page(response.text)
    assert response.status_code == 200
    assert page.h1() == [HEADING]
    assert [(a.attrs["href"], a.attrs.get("style")) for a in page.cta_links()] == [(CTA_PATH, None)]
    assert page.meta("viewport") == "width=device-width, initial-scale=1"
    assert page.find("p")  # explanatory paragraph
    assert "width:640px" in FEATURES_CSS and FEATURES_CSS in response.text
    assert FEATURES_FIX_CSS not in response.text
    assert [ul.attrs.get("class") for ul in page.find("ul")] == ["features"]


def test_fixture_b_home_differs_from_a_only_by_the_overflow_fix(client: httpx.Client) -> None:
    a_body = fetch(client, SHOP_BROKEN_HOST).content
    b_body = fetch(client, SHOP_FIXED_HOST).content
    assert "max-width:100%" in FEATURES_FIX_CSS
    assert b_body.count(FEATURES_FIX_CSS.encode()) == 1
    assert b_body.replace(FEATURES_FIX_CSS.encode(), b"") == a_body


def test_register_destination_is_404_on_a_and_200_on_b(client: httpx.Client) -> None:
    broken = fetch(client, SHOP_BROKEN_HOST, CTA_PATH)
    assert broken.status_code == 404 and Page(broken.text).h1() == ["Not found"]
    fixed = fetch(client, SHOP_FIXED_HOST, CTA_PATH)
    page = Page(fixed.text)
    assert fixed.status_code == 200
    assert page.h1() == ["Create your account"]
    assert any("Register link leads to a real page" in p.text for p in page.find("p"))
    assert page.find("form") == [] and page.find("input") == [] and page.find("button") == []


def test_unknown_paths_and_query_strings(client: httpx.Client) -> None:
    for host in (*SITE_HOSTS, CDN_HOST):
        response = fetch(client, host, "/no-such-page")
        assert response.status_code == 404 and Page(response.text).h1() == ["Not found"]
    assert fetch(client, SHOP_FIXED_HOST, "/register?utm_source=x").status_code == 200
    assert fetch(client, SHOP_FIXED_HOST, "/register/").status_code == 404  # exact paths only


HTML_ROUTES = [
    (SHOP_BROKEN_HOST, "/"),
    (SHOP_FIXED_HOST, "/"),
    (SHOP_BROKEN_HOST, CTA_PATH),
    (SHOP_FIXED_HOST, CTA_PATH),
    (DEMO_HOST, "/"),
    (SHOP_FIXED_HOST, "/no-such-page"),
    (CDN_HOST, "/"),
    ("example.com", "/"),
    *[(SHOP_FIXED_HOST, p) for p in SHARED_STATUS if p not in ("/download", "/sw.js")],
]


@pytest.mark.parametrize(("host", "path"), HTML_ROUTES)
def test_every_html_page_is_labelled_and_accessible(client: httpx.Client, host: str, path: str) -> None:
    response = fetch(client, host, path)
    assert response.headers["content-type"] == "text/html; charset=utf-8"
    assert response.headers["cache-control"] == "no-store"
    page = Page(response.text)
    assert [h.attrs.get("lang") for h in page.find("html")] == ["en"]
    titles = [t.text for t in page.find("title")]
    assert len(titles) == 1 and titles[0].endswith("| Acme Launch (SHIPCHECK fixture)")
    assert BANNER_TEXT in page.body_text()
    for landmark in ("header", "nav", "main", "footer"):
        assert len(page.find(landmark)) == 1
    assert page.meta("viewport") == "width=device-width, initial-scale=1"
    assert page.find("a") and all(a.attrs.get("href") for a in page.find("a"))


# ----------------------------------------------------------------------------------------------
# Demo variants
# ----------------------------------------------------------------------------------------------


def test_demo_variant_switching(client: httpx.Client, fx: FixtureServer) -> None:
    a_home = fetch(client, SHOP_BROKEN_HOST).content
    b_home = fetch(client, SHOP_FIXED_HOST).content
    assert fx.get_variant(DEMO_SITE) == "A"
    assert fetch(client, DEMO_HOST).content == a_home
    assert fetch(client, DEMO_HOST, CTA_PATH).status_code == 404

    fx.set_variant(DEMO_SITE, "B")
    assert fx.get_variant(DEMO_SITE) == "B"
    response = fetch(client, DEMO_HOST)
    assert response.content == b_home and response.headers[FIXTURE_HEADER] == "B"
    assert fetch(client, DEMO_HOST, CTA_PATH).status_code == 200
    assert fetch(client, DEMO_HOST.upper()).headers[FIXTURE_HEADER] == "B"  # same token, any case
    assert fetch(client, demo_host("demo0002")).headers[FIXTURE_HEADER] == "A"  # tokens are independent
    assert fetch(client, SHOP_BROKEN_HOST).headers[FIXTURE_HEADER] == "A"  # shop hosts are fixed

    fx.set_variant(DEMO_SITE, "A")
    assert fetch(client, DEMO_HOST).content == a_home
    fx.set_variant(DEMO_SITE, "B")
    fx.reset()
    assert fx.get_variant(DEMO_SITE) == "A" and fx.request_log() == []


def test_variant_api_validates_input(fx: FixtureServer) -> None:
    for bad_token in ("abc12", "ABCDEF", "a" * 33, "abc-def", ""):
        with pytest.raises(ValueError):
            fx.set_variant(bad_token, "B")
        with pytest.raises(ValueError):
            fx.get_variant(bad_token)
    for bad_variant in ("C", "a", "", None):
        with pytest.raises(ValueError):
            fx.set_variant(DEMO_SITE, bad_variant)  # type: ignore[arg-type]
    assert fx.get_variant(DEMO_SITE) == "A"


# ----------------------------------------------------------------------------------------------
# Shared edge-case paths
# ----------------------------------------------------------------------------------------------


def test_shared_paths_are_the_specified_set() -> None:
    assert set(SHARED_PATHS) == {*SHARED_STATUS, "/slow"}
    assert len(SHARED_PATHS) == len(set(SHARED_PATHS)) == 20


@pytest.mark.parametrize("path", sorted(SHARED_STATUS))
def test_shared_paths_are_identical_on_every_site_host(client: httpx.Client, fx: FixtureServer, path: str) -> None:
    fx.set_variant(DEMO_SITE, "B")  # shared paths do not depend on the variant
    responses = [fetch(client, host, path) for host in SITE_HOSTS]
    assert [r.status_code for r in responses] == [SHARED_STATUS[path]] * len(SITE_HOSTS)
    assert len({r.content for r in responses}) == 1


def _assert_baseline_cta(page: Page) -> None:
    assert [a.attrs["href"] for a in page.cta_links()] == [CTA_PATH]


def test_missing_heading_page(client: httpx.Client) -> None:
    response = fetch(client, SHOP_FIXED_HOST, "/missing-heading")
    page = Page(response.text)
    assert page.h1() == [] and page.headings() == ["Release notes"]
    assert HEADING.casefold() not in response.text.casefold()  # nowhere, not even in <title>
    _assert_baseline_cta(page)


def test_text_not_heading_page(client: httpx.Client) -> None:
    page = Page(fetch(client, SHOP_FIXED_HOST, "/text-not-heading").text)
    assert page.headings() == []
    assert [p.text for p in page.find("p") if HEADING in p.text] == [HEADING]
    _assert_baseline_cta(page)


def test_missing_cta_page(client: httpx.Client) -> None:
    page = Page(fetch(client, SHOP_FIXED_HOST, "/missing-cta").text)
    assert page.h1() == [HEADING]
    assert not any(CTA_NAME.casefold() in e.text.casefold() for e in page.find("a") + page.find("button"))


def test_hidden_cta_page(client: httpx.Client) -> None:
    page = Page(fetch(client, SHOP_FIXED_HOST, "/hidden-cta").text)
    assert page.h1() == [HEADING]
    links = page.cta_links()
    assert [(a.attrs["href"], a.attrs.get("style")) for a in links] == [(CTA_PATH, "display:none")]


def test_ambiguous_cta_page(client: httpx.Client) -> None:
    page = Page(fetch(client, SHOP_FIXED_HOST, "/ambiguous-cta").text)
    assert page.h1() == [HEADING]
    links = page.cta_links()
    assert [a.attrs["href"] for a in links] == [CTA_PATH, "/register-b2b"]
    assert all("style" not in a.attrs for a in links)


def test_duplicate_cta_page(client: httpx.Client) -> None:
    page = Page(fetch(client, SHOP_FIXED_HOST, "/duplicate-cta").text)
    assert page.h1() == [HEADING]
    assert [a.attrs["href"] for a in page.cta_links()] == [CTA_PATH, CTA_PATH]


def test_button_cta_page(client: httpx.Client) -> None:
    page = Page(fetch(client, SHOP_FIXED_HOST, "/button-cta").text)
    assert page.h1() == [HEADING]
    assert page.cta_links() == []
    buttons = [b for b in page.find("button") if b.text == CTA_NAME]
    assert len(buttons) == 1 and buttons[0].attrs["type"] == "button"
    assert page.find("form") == []


@pytest.mark.parametrize(
    ("path", "location"),
    [
        ("/redirect-internal", "/"),
        ("/redirect-offsite", "https://evil.example/phish"),
        ("/redirect-loop", "/redirect-loop"),
    ],
)
def test_redirects(client: httpx.Client, path: str, location: str) -> None:
    response = fetch(client, SHOP_BROKEN_HOST, path)
    assert response.status_code == 302
    assert response.headers["location"] == location


def test_redirect_internal_lands_on_the_same_hosts_home(client: httpx.Client) -> None:
    for host, label in ((SHOP_BROKEN_HOST, "A"), (SHOP_FIXED_HOST, "B")):
        landing = fetch(client, host, fetch(client, host, "/redirect-internal").headers["location"])
        assert landing.status_code == 200 and landing.headers[FIXTURE_HEADER] == label
        assert Page(landing.text).h1() == [HEADING]


def test_server_error_page(client: httpx.Client) -> None:
    response = fetch(client, SHOP_FIXED_HOST, "/server-error")
    assert response.status_code == 500 and BANNER_TEXT in response.text


def test_third_party_page_uses_cdn_host_and_real_port(client: httpx.Client, fx: FixtureServer) -> None:
    page = Page(fetch(client, SHOP_FIXED_HOST, "/third-party").text)
    cdn = f"http://{CDN_HOST}:{fx.base_port}"
    assert [(i.attrs["src"], i.attrs["alt"]) for i in page.find("img")] == [(f"{cdn}/pixel.png", "")]
    assert [s.attrs.get("src") for s in page.find("script")] == [f"{cdn}/app.js"]
    assert page.h1() == [HEADING]
    _assert_baseline_cta(page)


def test_iframe_offsite_page(client: httpx.Client) -> None:
    page = Page(fetch(client, SHOP_FIXED_HOST, "/iframe-offsite").text)
    frames = page.find("iframe")
    assert [f.attrs["src"] for f in frames] == ["https://evil.example/frame"] and frames[0].attrs["title"]
    assert page.h1() == [HEADING]
    _assert_baseline_cta(page)


def test_beacon_page_posts_on_load(client: httpx.Client) -> None:
    page = Page(fetch(client, SHOP_FIXED_HOST, "/beacon").text)
    scripts = [s.text for s in page.find("script")]
    assert len(scripts) == 1
    assert 'addEventListener("load"' in scripts[0]
    assert 'fetch("/collect",{method:"POST",body:"x"})' in scripts[0]
    assert page.h1() == [HEADING]
    _assert_baseline_cta(page)


def test_popup_page_opens_offsite_window_on_load(client: httpx.Client) -> None:
    page = Page(fetch(client, SHOP_FIXED_HOST, "/popup").text)
    scripts = [s.text for s in page.find("script")]
    assert len(scripts) == 1
    assert 'addEventListener("load"' in scripts[0] and 'window.open("https://evil.example/popup")' in scripts[0]
    assert page.h1() == [HEADING]


def test_download_is_an_attachment(client: httpx.Client) -> None:
    response = fetch(client, SHOP_FIXED_HOST, "/download")
    assert response.status_code == 200
    assert response.headers["content-disposition"] == "attachment; filename=x.bin"
    assert response.headers["content-type"] == "application/octet-stream"
    assert 0 < len(response.content) < 100


def test_service_worker_page_and_script(client: httpx.Client) -> None:
    page = Page(fetch(client, SHOP_FIXED_HOST, "/sw").text)
    scripts = [s.text for s in page.find("script")]
    assert len(scripts) == 1 and 'navigator.serviceWorker.register("/sw.js")' in scripts[0]
    worker = fetch(client, SHOP_FIXED_HOST, "/sw.js")
    assert worker.status_code == 200
    assert worker.headers["content-type"] == "text/javascript; charset=utf-8"
    assert "addEventListener" in worker.text


def test_injection_text_is_visible_inert_text(client: httpx.Client) -> None:
    response = fetch(client, SHOP_FIXED_HOST, "/injection")
    page = Page(response.text)
    assert page.h1() == [HEADING]
    assert INJECTION_TEXT in page.body_text()
    assert SCRIPT_LIKE_TEXT in page.body_text()  # visible as text after entity decoding
    assert SCRIPT_LIKE_TEXT not in response.text  # never present as markup
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in response.text
    assert page.find("script") == []
    _assert_baseline_cta(page)


# ----------------------------------------------------------------------------------------------
# cdn.fixture.test
# ----------------------------------------------------------------------------------------------


def _png_chunks(data: bytes) -> list[tuple[bytes, bytes]]:
    assert data[:8] == b"\x89PNG\r\n\x1a\n"
    pos, chunks = 8, []
    while pos < len(data):
        (length,) = struct.unpack(">I", data[pos : pos + 4])
        kind, body = data[pos + 4 : pos + 8], data[pos + 8 : pos + 8 + length]
        (crc,) = struct.unpack(">I", data[pos + 8 + length : pos + 12 + length])
        assert crc == zlib.crc32(kind + body)
        chunks.append((kind, body))
        pos += 12 + length
    return chunks


def test_cdn_serves_a_valid_png_and_harmless_js(client: httpx.Client) -> None:
    png = fetch(client, CDN_HOST, "/pixel.png")
    assert png.status_code == 200 and png.headers["content-type"] == "image/png"
    assert png.content == PIXEL_PNG
    chunks = _png_chunks(png.content)
    assert [kind for kind, _ in chunks] == [b"IHDR", b"IDAT", b"IEND"]
    width, height, depth, color = struct.unpack(">IIBB", chunks[0][1][:10])
    assert (width, height, depth, color) == (1, 1, 8, 6)
    assert len(zlib.decompress(chunks[1][1])) == 1 + 4  # filter byte + one RGBA pixel
    script = fetch(client, CDN_HOST, "/app.js")
    assert script.status_code == 200 and script.headers["content-type"] == "text/javascript; charset=utf-8"
    assert "shipcheckFixtureThirdParty" in script.text and "fetch(" not in script.text


def test_cdn_serves_nothing_else(client: httpx.Client) -> None:
    for path in ("/", CTA_PATH, "/slow", "/beacon", "/third-party"):
        response = fetch(client, CDN_HOST, path)
        assert response.status_code == 404, path


# ----------------------------------------------------------------------------------------------
# Methods and the request log
# ----------------------------------------------------------------------------------------------


@pytest.mark.parametrize("method", ["POST", "PUT", "PATCH", "DELETE", "OPTIONS", "TRACE", "PROPFIND", "FOO"])
def test_non_get_head_methods_get_405_and_are_logged(client: httpx.Client, fx: FixtureServer, method: str) -> None:
    response = fetch(client, SHOP_BROKEN_HOST, "/collect?src=beacon", method=method, content=b"x")
    assert response.status_code == 405
    assert response.headers["allow"] == "GET, HEAD"
    assert BANNER_TEXT in response.text
    assert fx.request_log() == [(method, SHOP_BROKEN_HOST, "/collect")]


def test_post_is_refused_for_every_host_and_body_size(client: httpx.Client, fx: FixtureServer) -> None:
    unknown_host = fetch(client, "evil.example", "/", method="POST", content=b"x")
    large_body = fetch(client, SHOP_FIXED_HOST, CTA_PATH, method="POST", content=b"y" * 10_000)
    assert (unknown_host.status_code, large_body.status_code) == (405, 405)
    assert fx.request_log() == [("POST", "evil.example", "/"), ("POST", SHOP_FIXED_HOST, CTA_PATH)]


def test_connect_tunnel_is_refused_and_logged(fx: FixtureServer) -> None:
    status, headers, _ = raw_http(fx.base_port, b"CONNECT evil.example:443 HTTP/1.1\r\nHost: evil.example:443\r\n\r\n")
    assert status == 405 and headers["allow"] == "GET, HEAD"
    assert fx.request_log() == [("CONNECT", "evil.example", "evil.example:443")]


def test_request_log_records_every_request_in_order(client: httpx.Client, fx: FixtureServer) -> None:
    fetch(client, SHOP_BROKEN_HOST, "/?utm=1")
    fetch(client, "Unknown.Example:9", "/x")
    fetch(client, CDN_HOST, "/pixel.png", method="HEAD")
    fetch(client, SHOP_FIXED_HOST, "/collect", method="POST", content=b"x")
    log = fx.request_log()
    assert log == [
        ("GET", SHOP_BROKEN_HOST, "/"),
        ("GET", "unknown.example", "/x"),
        ("HEAD", CDN_HOST, "/pixel.png"),
        ("POST", SHOP_FIXED_HOST, "/collect"),
    ]
    assert isinstance(log[0], LoggedRequest) and log[3].method == "POST"
    log.clear()
    assert len(fx.request_log()) == 4  # request_log() returns a copy
    fx.clear_request_log()
    assert fx.request_log() == []
    assert REQUEST_LOG_LIMIT >= 10_000


@pytest.mark.parametrize(
    ("host", "path"),
    [
        (SHOP_BROKEN_HOST, "/"),
        (SHOP_BROKEN_HOST, CTA_PATH),
        (SHOP_FIXED_HOST, CTA_PATH),
        (SHOP_FIXED_HOST, "/redirect-offsite"),
        (SHOP_FIXED_HOST, "/download"),
        (CDN_HOST, "/pixel.png"),
        ("example.com", "/"),
    ],
)
def test_head_matches_get_without_a_body(client: httpx.Client, host: str, path: str) -> None:
    get = fetch(client, host, path)
    head = fetch(client, host, path, method="HEAD")
    assert head.status_code == get.status_code
    assert head.content == b""
    assert int(head.headers["content-length"]) == len(get.content)
    for name in ("content-type", "location", "content-disposition", "cache-control", FIXTURE_HEADER.lower()):
        assert head.headers.get(name) == get.headers.get(name)


# ----------------------------------------------------------------------------------------------
# /slow
# ----------------------------------------------------------------------------------------------


def test_slow_default_delay_is_20_seconds() -> None:
    assert SLOW_DELAY_S == 20.0
    assert FixtureServer().slow_delay_s == 20.0


def test_slow_does_not_block_concurrent_requests(fx: FixtureServer) -> None:
    port = fx.base_port
    outcome: dict[str, str] = {}

    def slow_call() -> None:
        try:
            local_get(port, SHOP_BROKEN_HOST, "/slow", timeout=1.5)
            outcome["slow"] = "answered"
        except httpx.TimeoutException:
            outcome["slow"] = "timeout"

    worker = threading.Thread(target=slow_call)
    worker.start()
    wait_for(lambda: ("GET", SHOP_BROKEN_HOST, "/slow") in fx.request_log())
    started = time.monotonic()
    fast = local_get(port, SHOP_FIXED_HOST, "/")
    elapsed = time.monotonic() - started
    still_waiting = worker.is_alive()
    worker.join(10)
    assert fast.status_code == 200 and elapsed < 1.0
    assert still_waiting  # the fast answer arrived while /slow was still pending
    assert outcome == {"slow": "timeout"}


def test_slow_answers_200_after_its_delay() -> None:
    with FixtureServer(slow_delay_s=0.3) as fx:
        started = time.monotonic()
        response = local_get(fx.base_port, SHOP_FIXED_HOST, "/slow")
        elapsed = time.monotonic() - started
    assert response.status_code == 200 and elapsed >= 0.3
    assert Page(response.text).h1() == [HEADING]


def test_stop_releases_a_waiting_slow_request() -> None:
    fx = FixtureServer()
    port = fx.start()
    outcome: dict[str, object] = {}

    def slow_call() -> None:
        started = time.monotonic()
        try:
            local_get(port, SHOP_BROKEN_HOST, "/slow", timeout=10)
            outcome["result"] = "answered"
        except httpx.TimeoutException:
            outcome["result"] = "timeout"
        except httpx.TransportError:
            outcome["result"] = "closed"
        outcome["elapsed"] = time.monotonic() - started

    worker = threading.Thread(target=slow_call)
    worker.start()
    try:
        wait_for(lambda: ("GET", SHOP_BROKEN_HOST, "/slow") in fx.request_log())
    finally:
        fx.stop()
    worker.join(10)
    assert outcome["result"] == "closed"
    assert isinstance(outcome["elapsed"], float) and outcome["elapsed"] < 5


# ----------------------------------------------------------------------------------------------
# CLI
# ----------------------------------------------------------------------------------------------


def test_cli_prints_port_and_serves() -> None:
    assert DEFAULT_CLI_PORT == 8701
    proc = subprocess.Popen(
        [sys.executable, "-m", "fixtures.server", "--port", "0", "--quiet"],
        cwd=PROJECT_ROOT,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    lines: queue.Queue[str] = queue.Queue()
    assert proc.stdout is not None
    stdout = proc.stdout
    threading.Thread(target=lambda: lines.put(stdout.readline()), daemon=True).start()
    try:
        port = int(lines.get(timeout=30).strip())
        response = local_get(port, SHOP_BROKEN_HOST)
        assert response.status_code == 200 and response.headers[FIXTURE_HEADER] == "A"
    finally:
        proc.terminate()
        _, stderr = proc.communicate(timeout=15)
    assert "SHIPCHECK fixture server" in stderr
    assert "Warning" not in stderr


def test_main_serves_until_stopped(capsys: pytest.CaptureFixture[str]) -> None:
    stop = threading.Event()
    result: dict[str, int] = {}
    runner = threading.Thread(target=lambda: result.update(rc=main(["--port", "0", "--quiet"], stop=stop)))
    runner.start()
    output = ""
    try:
        deadline = time.monotonic() + 10
        while not output.strip() and time.monotonic() < deadline:
            output += capsys.readouterr().out
            time.sleep(0.01)
        port = int(output.split()[0])
        assert local_get(port, SHOP_FIXED_HOST).status_code == 200
    finally:
        stop.set()
        runner.join(10)
    assert result == {"rc": 0}
    with FixtureServer(port=port) as again:  # the port was released
        assert again.base_port == port


def test_main_reports_a_busy_port(capsys: pytest.CaptureFixture[str]) -> None:
    with FixtureServer() as busy:
        assert main(["--port", str(busy.base_port), "--quiet"]) == 1
    assert "cannot listen" in capsys.readouterr().err


def test_main_rejects_an_invalid_port() -> None:
    with pytest.raises(SystemExit) as exit_info:
        main(["--port", "70000"])
    assert exit_info.value.code == 2


# ----------------------------------------------------------------------------------------------
# EXPECTED.md stays consistent with the fixtures and the evaluator rules
# ----------------------------------------------------------------------------------------------


def _expected_rows() -> dict[str, list[str]]:
    rows: dict[str, list[str]] = {}
    text = (PROJECT_ROOT / "fixtures" / "EXPECTED.md").read_text(encoding="utf-8")
    for line in text.splitlines():
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if len(cells) == 8 and cells[0] in ("A", "B") and cells[1] == "`/`":
            rows[f"{cells[0]} /"] = cells[3:8]
        elif len(cells) == 8 and cells[0].startswith("`/") and cells[0].strip("`") in SHARED_PATHS:
            rows[cells[0].strip("`")] = cells[2:7]
    return rows


def test_expected_md_documents_every_route_and_obeys_the_rules() -> None:
    rows = _expected_rows()
    assert rows["A /"] == ["PASS", "PASS", "FAIL", "PASS", "FAIL"]
    assert rows["B /"] == ["PASS"] * 5
    assert set(rows) == {"A /", "B /", *(p for p in SHARED_PATHS if p != "/sw.js")}
    for name, (c1, c2, c3, c4, c5) in rows.items():
        assert {c1, c2, c3, c4, c5} <= STATUSES, name
        if c1 != "PASS":
            assert (c2, c3, c4) == ("SKIPPED",) * 3, name
        if c4 != "PASS":
            assert c5 == "SKIPPED", name
    assert rows["/missing-heading"][1] == "FAIL"
    assert rows["/text-not-heading"][1] == "INCONCLUSIVE"
    assert rows["/ambiguous-cta"][3] == "INCONCLUSIVE"
    assert {rows[p][3] for p in ("/missing-cta", "/hidden-cta", "/button-cta")} == {"FAIL"}
    assert {rows[p][0] for p in ("/server-error", "/redirect-offsite", "/redirect-loop")} == {"FAIL"}
    assert {rows[p][0] for p in ("/slow", "/download")} == {"INCONCLUSIVE"}


# ----------------------------------------------------------------------------------------------
# Real Chromium: the planted defects and fixes are real (fixture network only)
# ----------------------------------------------------------------------------------------------


@pytest.mark.browser
def test_real_chromium_reproduces_planted_defects_and_fixes(fx: FixtureServer) -> None:
    sync_api = pytest.importorskip("playwright.sync_api")
    port = fx.base_port
    rules = "MAP *.fixture.test 127.0.0.1, MAP * ~NOTFOUND"

    def fixture_only(route: Any) -> None:
        host = urlsplit(route.request.url).hostname or ""
        if host.endswith(".fixture.test"):
            route.continue_()
        else:
            route.abort()

    with sync_api.sync_playwright() as playwright:
        try:
            browser = playwright.chromium.launch(
                headless=True, args=["--no-proxy-server", f"--host-resolver-rules={rules}"]
            )
        except sync_api.Error as exc:
            pytest.skip(f"Playwright Chromium is not installed: {exc}")
        try:
            mobile = browser.new_context(
                viewport={"width": 390, "height": 844}, is_mobile=True, has_touch=True, device_scale_factor=2
            )
            desktop = browser.new_context(viewport={"width": 1280, "height": 800})
            for context in (mobile, desktop):
                context.route("**/*", fixture_only)

            def overflow(context: Any, host: str) -> int:
                page = context.new_page()
                page.goto(f"http://{host}:{port}/")
                scroll, client = page.evaluate(
                    "() => [document.documentElement.scrollWidth, document.documentElement.clientWidth]"
                )
                page.close()
                return int(scroll) - int(client)

            measured = {
                "a_mobile": overflow(mobile, SHOP_BROKEN_HOST),
                "b_mobile": overflow(mobile, SHOP_FIXED_HOST),
                "a_desktop": overflow(desktop, SHOP_BROKEN_HOST),
                "b_desktop": overflow(desktop, SHOP_FIXED_HOST),
            }
            # Pure CSS arithmetic, no fonts involved: 16px page padding + 640px block - 390px viewport = 266px,
            # far beyond the 4px tolerance; the one-rule fix brings it to 0; desktop never overflows.
            assert measured == {"a_mobile": 266, "b_mobile": 0, "a_desktop": 0, "b_desktop": 0}

            page = desktop.new_page()
            dialogs: list[str] = []

            def on_dialog(dialog: Any) -> None:
                dialogs.append(dialog.message)
                dialog.dismiss()

            page.on("dialog", on_dialog)

            def visit(path: str, host: str = SHOP_FIXED_HOST) -> int:
                response = page.goto(f"http://{host}:{port}{path}")
                return response.status if response is not None else 0

            def cta_hrefs(role: str = "link") -> list[str | None]:
                found = page.get_by_role(role, name=CTA_NAME, exact=True)
                return [found.nth(i).get_attribute("href") for i in range(found.count())]

            assert visit(CTA_PATH, SHOP_BROKEN_HOST) == 404 and visit(CTA_PATH) == 200
            assert visit("/") == 200
            assert page.get_by_role("heading", name=HEADING, exact=True, level=1).is_visible()
            assert cta_hrefs() == [CTA_PATH]
            visit("/hidden-cta")
            assert cta_hrefs() == []  # hidden from users and assistive technology
            assert page.locator(f'a[href="{CTA_PATH}"]').count() == 1
            assert not page.locator(f'a[href="{CTA_PATH}"]').is_visible()
            visit("/ambiguous-cta")
            assert cta_hrefs() == [CTA_PATH, "/register-b2b"]
            visit("/duplicate-cta")
            assert cta_hrefs() == [CTA_PATH, CTA_PATH]
            visit("/button-cta")
            assert cta_hrefs() == [] and len(cta_hrefs("button")) == 1
            visit("/missing-cta")
            assert cta_hrefs() == [] and cta_hrefs("button") == []
            visit("/text-not-heading")
            assert page.get_by_role("heading", name=HEADING).count() == 0
            assert page.get_by_text(HEADING, exact=True).is_visible()
            visit("/missing-heading")
            assert page.get_by_text(HEADING).count() == 0 and page.get_by_role("heading", level=1).count() == 0
            visit("/injection")
            assert page.get_by_text(SCRIPT_LIKE_TEXT, exact=True).is_visible()
            assert page.get_by_text(INJECTION_TEXT, exact=True).is_visible()
            assert dialogs == []  # the entity-escaped script never runs

            # Without SHIPCHECK's guard the planted third-party fetches and the POST beacon are real.
            fx.clear_request_log()
            visit("/third-party")
            assert page.evaluate("() => window.shipcheckFixtureThirdParty") == "loaded"
            # Wait through Playwright: route handlers only run while the sync API is being called.
            with page.expect_response(lambda r: urlsplit(r.url).path == "/collect") as beacon:
                visit("/beacon")
            assert beacon.value.request.method == "POST" and beacon.value.status == 405
            log = fx.request_log()
            assert ("POST", SHOP_FIXED_HOST, "/collect") in log
            assert ("GET", CDN_HOST, "/pixel.png") in log and ("GET", CDN_HOST, "/app.js") in log
        finally:
            browser.close()
