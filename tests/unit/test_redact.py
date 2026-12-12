"""Tests for app.security.redact: every masking rule, URL reduction, bounds and determinism.

Synthetic token fixtures are assembled at runtime from fragments so that no secret-shaped literal is
stored in the repository (they are fake values, never real credentials).
"""

from __future__ import annotations

import pytest

from app.security.redact import (
    ELLIPSIS,
    EMAIL,
    NUMBER,
    REDACTED,
    UNPARSEABLE_URL,
    redact_text,
    redact_url,
)


def fake(*parts: str) -> str:
    """Join fragments into a synthetic (fake) token used only as test input."""
    return "".join(parts)


FAKE_JWT = fake("ey", "JhbGciOiJIUzI1NiJ9", ".", "ey", "JzdWIiOiIxMjM0In0", ".", "dBjftJeZ4CVP-mB92K27uhb")
FAKE_KEYS = [
    fake("sk", "-", "test1234567890abcdef"),
    fake("sk", "_", "live_51HqWERTYabcdef"),
    fake("pk", "_", "test_abcdefgh1234"),
    fake("gh", "p_", "abcdefghijklmnop1234"),
    fake("github", "_pat_", "11ABCDEFG0123456789"),
    fake("xo", "xb-", "123456789-abcdefgh"),
    fake("AK", "IA", "IOSFODNN7EXAMPLE"),
]

# ------------------------------------------------------------------------------------------ redact_url


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://example.com/register", "https://example.com/register"),
        ("https://user:pw@Example.COM/reg?token=abc#frag", "https://example.com/reg"),
        ("http://127.0.0.1:8123/thanks?session=1", "http://127.0.0.1:8123/thanks"),
        ("https://example.com", "https://example.com"),
        ("HTTPS://EXAMPLE.com/Path/Keeps/Case", "https://example.com/Path/Keeps/Case"),
        ("http://[::1]:8080/x?y=1", "http://[::1]:8080/x"),
        ("  https://example.com/a  ", "https://example.com/a"),
    ],
)
def test_redact_url_keeps_scheme_host_port_path_only(url: str, expected: str) -> None:
    assert redact_url(url) == expected


@pytest.mark.parametrize(
    "url",
    [
        "",
        "   ",
        "not a url",
        "/relative/path",
        "example.com/no-scheme",
        "javascript:alert(1)",
        "mailto:bob@example.com",
        "http://[::1",  # parser error (invalid IPv6)
        "http://host:99999/",  # invalid port
        "http://host:abc/",  # invalid port
        "https://exa mple.com/",  # whitespace inside
        "https://example.com/" + chr(0) + "x",  # control character inside
        "https://example.com/a" + chr(0x200B) + "b",  # zero-width (format) character inside
    ],
)
def test_redact_url_unparseable(url: str) -> None:
    assert redact_url(url) == UNPARSEABLE_URL


def test_redact_url_non_string_is_unparseable() -> None:
    assert redact_url(None) == UNPARSEABLE_URL  # type: ignore[arg-type]
    assert redact_url(42) == UNPARSEABLE_URL  # type: ignore[arg-type]


# ----------------------------------------------------------------------------------------- redact_text


def test_control_characters_removed_and_whitespace_collapsed() -> None:
    raw = "a" + chr(0) + "b" + chr(0x202E) + "\n\nc\t\t d\r\n" + chr(0x200B) + "e" + chr(0x1B) + "[31m"
    assert redact_text(raw) == "ab c d e[31m"


def test_result_is_single_line() -> None:
    out = redact_text("line one\nline two\r\nline three" + chr(0x2028) + "four")
    assert "\n" not in out and "\r" not in out
    assert out == "line one line two line three four"


def test_email_masked() -> None:
    assert redact_text("contact bob.smith+x@mail.example.co.uk now") == f"contact {EMAIL} now"


@pytest.mark.parametrize(
    "raw",
    ["call 07946 095 812 today", "call +44 (0)20 7946 0958 today", "call 123456789 today", "call 555.123.4567.8 today"],
)
def test_phone_like_nine_plus_digits_masked(raw: str) -> None:
    assert redact_text(raw) == f"call {NUMBER} today"


@pytest.mark.parametrize(
    "raw",
    ["HTTP 404", "status 503 after 3 redirects", "viewport 390 x 844", "on 2026-12-12", "12345678", "127.0.0.1"],
)
def test_short_numbers_not_masked(raw: str) -> None:
    assert redact_text(raw) == raw


def test_jwt_masked() -> None:
    assert redact_text(f"token {FAKE_JWT} end") == f"token {REDACTED} end"


@pytest.mark.parametrize("key", FAKE_KEYS)
def test_key_prefixes_masked(key: str) -> None:
    out = redact_text(f"use {key} please")
    assert key not in out
    assert out == f"use {REDACTED} please"


def test_word_containing_sk_is_not_a_key() -> None:
    assert redact_text("task-force desk_lamp") == "task-force desk_lamp"


def test_long_hex_masked_short_hex_kept() -> None:
    assert redact_text("sha 0123456789abcdef0123456789abcdef ok") == f"sha {REDACTED} ok"
    assert redact_text("hex 0123456789abcdef01234567") == f"hex {REDACTED}"  # exactly 24
    assert redact_text("hex 0123456789abcdef0123456") == "hex 0123456789abcdef0123456"  # 23


def test_long_base64_masked() -> None:
    assert redact_text(fake("b64 QWxhZGRpbjpv", "cGVuIHNlc2FtZQ1234== end")) == f"b64 {REDACTED} end"
    assert redact_text(fake("b64url aB3dE5fG7hJ9", "kL1mN3pQ5rS7tU9 end")) == f"b64url {REDACTED} end"


def test_readable_paths_and_store_ids_not_masked() -> None:
    text = "path /registration/confirmation-page report rpt_3f9a0c1e2b4d5f6a own_0123456789abcdef0123"
    assert redact_text(text) == text


def test_bearer_and_secret_assignments_masked() -> None:
    raw = fake("Authorization: Bearer abcdefgh", "12345678 password=", "hunter2 api_key:xyz token = abc")
    out = redact_text(raw)
    assert "12345678" not in out and "hunter2" not in out and "xyz" not in out
    assert out == f"Authorization: Bearer {REDACTED} password={REDACTED} api_key:{REDACTED} token = {REDACTED}"


def test_secret_word_in_prose_not_masked() -> None:
    assert redact_text("Reset password: enter your email") == "Reset password: enter your email"


def test_urls_in_text_reduced_by_redact_url() -> None:
    out = redact_text("Go to https://user:pw@example.com/register?token=abc#x, then (https://a.example/b?c=d).")
    assert out == "Go to https://example.com/register, then (https://a.example/b)."
    assert "token" not in out and "pw" not in out


def test_url_inside_html_attribute_stops_at_quote() -> None:
    out = redact_text('<a href="https://example.com/x?session=s3cr3t">Join</a>')
    assert "s3cr3t" not in out and "https://example.com/x" in out


def test_truncation_with_ellipsis_never_exceeds_max_len() -> None:
    out = redact_text("word " * 200, max_len=50)
    assert len(out) <= 50 and out.endswith(ELLIPSIS)
    assert redact_text("abcdef", max_len=3) == "ab" + ELLIPSIS
    assert redact_text("abc", max_len=3) == "abc"
    assert len(redact_text("x" * 1000)) == 300


def test_masking_happens_before_truncation() -> None:
    out = redact_text("x" * 280 + " " + FAKE_KEYS[0], max_len=300)
    assert FAKE_KEYS[0] not in out and FAKE_KEYS[0][:10] not in out


def test_invalid_max_len_rejected() -> None:
    with pytest.raises(ValueError):
        redact_text("abc", max_len=0)


def test_none_and_non_string_inputs() -> None:
    assert redact_text(None) == ""  # type: ignore[arg-type]
    assert redact_text(404) == "404"  # type: ignore[arg-type]


def test_deterministic_and_idempotent() -> None:
    raw = f"mail bob@example.com key {FAKE_KEYS[0]} url https://x.example/a?b=c 0123456789abcdef01234567"
    once = redact_text(raw)
    assert once == redact_text(raw)
    assert redact_text(once) == once
