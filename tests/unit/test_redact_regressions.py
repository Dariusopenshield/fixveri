"""Regression tests for the guidance reviewer's findings (HIGH + 2 MEDIUM) on redaction and safe_field."""

import pytest

from app.domain.guidance import safe_field
from app.security.redact import REDACTED, redact_text


@pytest.mark.parametrize("text", [
    "go www.evil.example/x?code=abc123 now",      # schemeless URL
    "go //evil.example/x?code=abc123 now",        # protocol-relative URL
    "go evil.example/x?code=abc123&next=1 now",   # bare host/path
    "see https://evil.example/x#access_token=abc123",  # fragment carrying a token
])
def test_query_strings_and_token_fragments_never_survive(text):
    out = redact_text(text)
    assert "code=" not in out and "abc123" not in out and "access_token" not in out, out


def test_question_marks_in_prose_are_kept():
    assert redact_text("Is the button visible? Yes.") == "Is the button visible? Yes."


@pytest.mark.parametrize("token", [
    "k9x2m4p7q8r1s5t3u6v0w2y4z8",                 # lower-case + digits (not hex)
    "K9X2M4P7Q8R1S5T3U6V0W2Y4Z8",                 # upper-case + digits
    "123e4567-e89b-12d3-a456-426614174000",       # UUID-shaped
    "AbCdEfGhIjKlMnOpQrStUvWxYz",                 # mixed-case letters only
])
def test_token_shaped_runs_are_masked(token):
    out = redact_text(f"value {token} end")
    assert token not in out and REDACTED in out, out


@pytest.mark.parametrize("text", [
    "LEASE_EXPIRED_RETRIES_EXHAUSTED",
    "/registration/confirmation",
    "the-registration-confirmation-page",
])
def test_readable_codes_paths_and_slugs_are_kept(text):
    assert redact_text(text) == text


def test_stripped_markers_cannot_rejoin_an_email_after_redaction():
    out = safe_field("contact me: user@<b>example.com")
    assert "@" not in out and "[email]" in out, out


def test_stripped_backtick_cannot_rejoin_a_query_string():
    out = safe_field("open www.example.com/p`?token=abc123")
    assert "token=" not in out and "abc123" not in out, out
