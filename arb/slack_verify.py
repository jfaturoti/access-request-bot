"""Verify that a request really came from Slack.

Slack signs every request with the app's signing secret:
    signature = "v0=" + hex(HMAC-SHA256(secret, "v0:" + timestamp + ":" + raw_body))
A request is accepted only if the signature matches (compared in constant time) and the
timestamp is within five minutes, which stops an old, captured request from being replayed.
"""

from __future__ import annotations

import hashlib
import hmac
import time

TOLERANCE_SECONDS = 300


def sign(secret: bytes, timestamp: str, body: bytes) -> str:
    base = b"v0:" + timestamp.encode() + b":" + body
    return "v0=" + hmac.new(secret, base, hashlib.sha256).hexdigest()


def verify(secret: bytes, timestamp: str | None, body: bytes, signature: str | None,
           now: float | None = None) -> bool:
    if not secret or not timestamp or not signature:
        return False
    try:
        ts = int(timestamp)
    except ValueError:
        return False
    current = time.time() if now is None else now
    if abs(current - ts) > TOLERANCE_SECONDS:
        return False
    return hmac.compare_digest(sign(secret, timestamp, body), signature)
