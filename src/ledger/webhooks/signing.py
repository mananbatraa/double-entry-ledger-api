"""HMAC-SHA256 webhook signatures.

Every request carries ``Ledger-Signature: t=<unix seconds>,v1=<hex>[,v1=<hex>...]``
where each ``v1`` is ``HMAC-SHA256(secret, f"{t}." + raw_body)``. During a secret
rotation the header carries one ``v1`` per active secret, so receivers can switch
secrets without dropping events. Receivers should recompute the MAC over the raw bytes
they received, compare in constant time, and reject timestamps outside a tolerance
window to stop replays of captured requests.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
import time
from collections.abc import Sequence

SIGNATURE_HEADER = "Ledger-Signature"
SCHEME = "v1"
SECRET_PREFIX = "whsec_"  # noqa: S105 - a prefix, not a secret
DEFAULT_TOLERANCE_SECONDS = 300


class SignatureError(ValueError):
    """The signature header is missing, malformed, stale or does not match."""


def generate_secret() -> str:
    return SECRET_PREFIX + secrets.token_urlsafe(32)


def compute(secret: str, timestamp: int, body: bytes) -> str:
    mac = hmac.new(secret.encode(), f"{timestamp}.".encode() + body, hashlib.sha256)
    return mac.hexdigest()


def sign(secrets_: Sequence[str], body: bytes, *, timestamp: int | None = None) -> str:
    """Build the signature header value, one ``v1`` per secret."""
    if not secrets_:
        raise ValueError("at least one secret is required")
    t = int(time.time()) if timestamp is None else timestamp
    parts = [f"t={t}"] + [f"{SCHEME}={compute(s, t, body)}" for s in secrets_]
    return ",".join(parts)


def parse(header: str) -> tuple[int, list[str]]:
    timestamp: int | None = None
    sigs: list[str] = []
    for item in header.split(","):
        k, sep, v = item.strip().partition("=")
        if not sep or not v:
            raise SignatureError(f"malformed signature element {item!r}")
        if k == "t":
            if timestamp is not None:
                raise SignatureError("duplicate timestamp")
            try:
                timestamp = int(v)
            except ValueError as exc:
                raise SignatureError("timestamp is not an integer") from exc
        elif k == SCHEME:
            sigs.append(v)
        # Unknown schemes are ignored so a future v2 can be added alongside v1.
    if timestamp is None:
        raise SignatureError("signature has no timestamp")
    if not sigs:
        raise SignatureError(f"signature has no {SCHEME} value")
    return timestamp, sigs


def verify(
    secret: str,
    header: str | None,
    body: bytes,
    *,
    tolerance: int = DEFAULT_TOLERANCE_SECONDS,
    now: float | None = None,
) -> int:
    """Check a received request; return its timestamp or raise :class:`SignatureError`."""
    if not header:
        raise SignatureError(f"missing {SIGNATURE_HEADER} header")
    timestamp, sigs = parse(header)
    current = time.time() if now is None else now
    if abs(current - timestamp) > tolerance:
        raise SignatureError("timestamp outside the tolerance window")
    expected = compute(secret, timestamp, body)
    # Check every candidate so timing does not reveal which one matched.
    matched = False
    for sig in sigs:
        matched |= hmac.compare_digest(expected, sig)
    if not matched:
        raise SignatureError("no signature matches")
    return timestamp
