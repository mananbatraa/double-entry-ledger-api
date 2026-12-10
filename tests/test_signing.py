"""Webhook signature scheme: sign/verify round trip, tampering, replay window, rotation."""

from __future__ import annotations

import pytest
from hypothesis import given
from hypothesis import strategies as st

from ledger.webhooks.signing import (
    SECRET_PREFIX,
    SignatureError,
    compute,
    generate_secret,
    parse,
    sign,
    verify,
)

SECRET = "whsec_test"
BODY = b'{"id":"evt","type":"entry.posted"}'
T = 1_765_000_000


def test_known_vector() -> None:
    # HMAC-SHA256("whsec_test", "1765000000." + body), computed independently with
    # `printf '1765000000.<body>' | openssl dgst -sha256 -hmac whsec_test`.
    expected = "9f7ef654952f00d0b3cfe4db271ee9666f9d66ad9b66f64e327a778aa0164131"
    assert compute(SECRET, T, BODY) == expected
    assert sign([SECRET], BODY, timestamp=T) == f"t={T},v1={expected}"


def test_round_trip() -> None:
    header = sign([SECRET], BODY, timestamp=T)
    assert verify(SECRET, header, BODY, now=T + 10) == T


@pytest.mark.parametrize(
    ("secret", "body"),
    [("whsec_other", BODY), (SECRET, BODY + b" "), (SECRET, b"")],
)
def test_tampering_is_rejected(secret: str, body: bytes) -> None:
    header = sign([SECRET], BODY, timestamp=T)
    with pytest.raises(SignatureError, match="no signature matches"):
        verify(secret, header, body, now=T)


def test_timestamp_is_bound_into_the_mac() -> None:
    header = sign([SECRET], BODY, timestamp=T)
    forged = header.replace(f"t={T}", f"t={T + 1}")
    with pytest.raises(SignatureError, match="no signature matches"):
        verify(SECRET, forged, BODY, now=T)


@pytest.mark.parametrize("skew", [-301, 301, 10_000])
def test_stale_or_future_timestamps_are_rejected(skew: int) -> None:
    header = sign([SECRET], BODY, timestamp=T)
    with pytest.raises(SignatureError, match="tolerance"):
        verify(SECRET, header, BODY, now=T + skew)


def test_rotation_header_verifies_with_either_secret() -> None:
    header = sign(["whsec_new", "whsec_old"], BODY, timestamp=T)
    assert header.count("v1=") == 2
    assert verify("whsec_new", header, BODY, now=T) == T
    assert verify("whsec_old", header, BODY, now=T) == T
    with pytest.raises(SignatureError):
        verify("whsec_other", header, BODY, now=T)


@pytest.mark.parametrize(
    ("header", "message"),
    [
        (None, "missing"),
        ("", "missing"),
        ("v1=abc", "no timestamp"),
        (f"t={T}", "no v1"),
        (f"t=abc,v1={'0' * 64}", "not an integer"),
        (f"t={T},t={T},v1=x", "duplicate"),
        (f"t={T},garbage", "malformed"),
        (f"t={T},v1=", "malformed"),
    ],
)
def test_malformed_headers(header: str | None, message: str) -> None:
    with pytest.raises(SignatureError, match=message):
        verify(SECRET, header, BODY, now=T)


def test_unknown_schemes_are_ignored() -> None:
    header = sign([SECRET], BODY, timestamp=T) + ",v2=future"
    assert parse(header)[1] == [compute(SECRET, T, BODY)]
    assert verify(SECRET, header, BODY, now=T) == T


def test_sign_requires_a_secret() -> None:
    with pytest.raises(ValueError, match="at least one"):
        sign([], BODY)


def test_generated_secrets_are_unique_and_prefixed() -> None:
    secrets = {generate_secret() for _ in range(50)}
    assert len(secrets) == 50
    assert all(s.startswith(SECRET_PREFIX) and len(s) > 40 for s in secrets)


@given(
    secret=st.text(min_size=1, max_size=64), body=st.binary(max_size=512), t=st.integers(0, 2**40)
)
def test_property_round_trip_and_single_bit_flip(secret: str, body: bytes, t: int) -> None:
    header = sign([secret], body, timestamp=t)
    assert verify(secret, header, body, now=t) == t
    if body:
        flipped = bytes([body[0] ^ 1]) + body[1:]
        with pytest.raises(SignatureError):
            verify(secret, header, flipped, now=t)
