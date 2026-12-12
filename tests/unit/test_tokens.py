"""Unit tests for app.security.tokens: signed, expiring, owner-bound report links.

Signing keys are generated per test run (no key material in the source); every assertion signs and
verifies within the same run, so outcomes are deterministic.
"""

from __future__ import annotations

import base64
import hashlib
import hmac as std_hmac
import re
import secrets

import pytest

from app.security import tokens
from app.security.tokens import sign_report_link, verify_report_link

SIGNING_KEY = secrets.token_urlsafe(32)
OTHER_KEY = secrets.token_urlsafe(32)
REPORT = "rep_01HXYZ"
OWNER = "own_42"
NONCE = "n0nce-a"
EXPIRES = 1_800_000_000
NOW = EXPIRES - 60


def make(**overrides: object) -> str:
    values: dict[str, object] = {
        "report_id": REPORT,
        "owner_id": OWNER,
        "nonce": NONCE,
        "expires_at_epoch": EXPIRES,
    }
    values.update(overrides)
    key = values.pop("key", SIGNING_KEY)
    return sign_report_link(key, **values)  # type: ignore[arg-type]


def check(link: object, **overrides: object) -> bool:
    values: dict[str, object] = {"report_id": REPORT, "owner_id": OWNER, "nonce": NONCE, "now_epoch": NOW}
    values.update(overrides)
    key = values.pop("key", SIGNING_KEY)
    return verify_report_link(key, link, **values)  # type: ignore[arg-type]


def test_round_trip_verifies() -> None:
    assert check(make()) is True


def test_link_is_url_safe_without_padding_and_includes_expiry() -> None:
    link = make()
    assert re.fullmatch(r"[A-Za-z0-9._-]+", link)
    assert "=" not in link
    assert f".{EXPIRES}." in link


def test_signing_is_deterministic_and_binds_every_field() -> None:
    base = make()
    assert make() == base
    variants = {
        make(report_id="rep_other"),
        make(owner_id="own_other"),
        make(nonce="n0nce-b"),
        make(expires_at_epoch=EXPIRES + 1),
        make(key=OTHER_KEY),
    }
    assert base not in variants and len(variants) == 5


def test_wrong_report_fails() -> None:
    assert check(make(), report_id="rep_other") is False


def test_wrong_owner_fails() -> None:
    assert check(make(), owner_id="own_other") is False


def test_rotated_nonce_revokes_old_links() -> None:
    old = make(nonce="n0nce-a")
    assert check(old, nonce="n0nce-b") is False
    assert check(make(nonce="n0nce-b"), nonce="n0nce-b") is True


def test_rotated_signing_key_fails() -> None:
    assert check(make(), key=OTHER_KEY) is False


def test_expiry_boundary() -> None:
    link = make()
    assert check(link, now_epoch=EXPIRES - 1) is True
    assert check(link, now_epoch=EXPIRES) is False  # expired AT the expiry second
    assert check(link, now_epoch=EXPIRES + 3600) is False


def test_field_boundaries_cannot_be_shifted() -> None:
    # Length-prefixed message: moving characters between fields must not keep the signature valid.
    link = sign_report_link(SIGNING_KEY, report_id="ab", owner_id="c", nonce=NONCE, expires_at_epoch=EXPIRES)
    assert verify_report_link(SIGNING_KEY, link, report_id="a", owner_id="bc", nonce=NONCE, now_epoch=NOW) is False


def test_tampered_expiry_fails() -> None:
    link = make()
    forged = link.replace(f".{EXPIRES}.", f".{EXPIRES + 86_400}.")
    assert forged != link
    assert check(forged, now_epoch=EXPIRES + 10) is False
    assert check(forged) is False


def test_every_single_character_tamper_of_the_signature_fails() -> None:
    link = make()
    prefix, signature = link.rsplit(".", 1)
    for index, original in enumerate(signature):
        replacement = "A" if original != "A" else "B"
        forged = f"{prefix}.{signature[:index]}{replacement}{signature[index + 1:]}"
        assert check(forged) is False, f"tampered position {index} still verified"


@pytest.mark.parametrize(
    "mutate",
    [
        lambda t: "",
        lambda t: "garbage",
        lambda t: t + "=",  # padding is not accepted
        lambda t: t[:-1],  # truncated signature
        lambda t: t + "A",  # extended signature
        lambda t: t.replace("v1.", "v2.", 1),  # unknown format version
        lambda t: t.replace("v1.", "", 1),  # missing version
        lambda t: t + ".extra",
        lambda t: t.replace(f".{EXPIRES}.", f".0{EXPIRES}."),  # non-canonical expiry
        lambda t: t.replace(f".{EXPIRES}.", f".-{EXPIRES}."),
        lambda t: t.replace(f".{EXPIRES}.", f".{EXPIRES} ."),
        lambda t: t.replace(f".{EXPIRES}.", ".1e9."),
        lambda t: t.replace(f".{EXPIRES}.", ".١٢."),  # non-ASCII digits
        lambda t: t * 4,  # oversized
        lambda t: t.upper(),
        lambda t: " " + t,
    ],
)
def test_malformed_links_fail(mutate) -> None:
    link = make()
    forged = mutate(link)
    assert forged != link
    assert check(forged) is False


def test_standard_base64_alphabet_is_rejected() -> None:
    # Force a signature that contains url-safe characters by trying a few report ids.
    for index in range(200):
        link = make(report_id=f"rep_{index}")
        signature = link.rsplit(".", 1)[1]
        if "-" in signature or "_" in signature:
            forged = link.replace("-", "+").replace("_", "/")
            assert check(forged, report_id=f"rep_{index}") is False
            return
    pytest.fail("no signature with url-safe characters found in 200 attempts")


def test_non_canonical_base64_with_spare_bits_set_fails() -> None:
    # 32 bytes need 43 base64 characters; the last carries 2 unused bits. Only the canonical
    # character (unused bits zero) may verify, so a link cannot be re-encoded into a twin.
    link = make()
    prefix, signature = link.rsplit(".", 1)
    alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"
    last = alphabet.index(signature[-1])
    assert last & 3 == 0
    for spare in (1, 2, 3):
        assert check(f"{prefix}.{signature[:-1]}{alphabet[last | spare]}") is False


@pytest.mark.parametrize("link", [None, 123, b"v1.1.abc", ["v1"]])
def test_non_string_links_fail(link: object) -> None:
    assert check(link) is False


@pytest.mark.parametrize(
    "overrides",
    [
        {"report_id": ""},
        {"owner_id": ""},
        {"nonce": ""},
        {"report_id": None},
        {"now_epoch": "1700000000"},
        {"now_epoch": 1.5e9},
        {"now_epoch": True},
        {"report_id": "rep\ud800"},  # cannot be UTF-8 encoded
    ],
)
def test_bad_verification_arguments_fail_closed(overrides: dict[str, object]) -> None:
    assert check(make(), **overrides) is False


@pytest.mark.parametrize("key", ["", "   ", None, 0])
def test_empty_key_always_fails_closed(key: object) -> None:
    assert check(make(), key=key) is False


def test_link_valid_for_the_empty_key_hmac_is_still_refused() -> None:
    # Even a link that is a correct HMAC under the empty key must not verify with an empty key.
    message = bytearray(b"shipcheck/report-link/v1")
    for value in (REPORT, OWNER, NONCE, str(EXPIRES)):
        raw = value.encode()
        message += len(raw).to_bytes(4, "big") + raw
    mac = std_hmac.new(b"", bytes(message), hashlib.sha256).digest()
    forged = f"v1.{EXPIRES}.{base64.urlsafe_b64encode(mac).rstrip(b'=').decode()}"
    assert check(forged, key="") is False


@pytest.mark.parametrize("key", ["", "   ", None])
def test_signing_with_an_empty_key_raises(key: object) -> None:
    with pytest.raises(ValueError):
        make(key=key)


@pytest.mark.parametrize(
    "overrides",
    [
        {"report_id": ""},
        {"owner_id": ""},
        {"nonce": ""},
        {"owner_id": None},
        {"expires_at_epoch": -1},
        {"expires_at_epoch": 10**12},
        {"expires_at_epoch": True},
        {"expires_at_epoch": 1.0},
        {"expires_at_epoch": "1800000000"},
        {"nonce": "\ud800"},
    ],
)
def test_signing_rejects_invalid_fields(overrides: dict[str, object]) -> None:
    with pytest.raises(ValueError):
        make(**overrides)


def test_verification_uses_constant_time_comparison(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[bytes, bytes]] = []
    real = tokens.hmac.compare_digest

    def spy(a: bytes, b: bytes) -> bool:
        calls.append((a, b))
        return real(a, b)

    monkeypatch.setattr(tokens.hmac, "compare_digest", spy)
    assert check(make()) is True
    assert check(make(), owner_id="own_other") is False
    assert len(calls) == 2
    assert all(isinstance(a, bytes) and len(a) == 32 for a, _ in calls)


def test_unicode_identifiers_round_trip() -> None:
    link = sign_report_link(SIGNING_KEY, report_id="rép", owner_id="øwner", nonce="n", expires_at_epoch=EXPIRES)
    assert verify_report_link(
        SIGNING_KEY, link, report_id="rép", owner_id="øwner", nonce="n", now_epoch=NOW
    )
