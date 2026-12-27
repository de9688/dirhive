# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 DirHive contributors
"""Two-step sign-in: time-based codes from an authenticator app (RFC 6238: HMAC-SHA1,
six digits, 30-second steps, the usual settings every app understands), and recovery
codes for when the phone is lost.

A code is accepted for its own step and the one before or after it, so a clock that is
off by up to 30 seconds still works; each step is accepted once, so a code that was seen
cannot be used again.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
import struct
import time
from urllib.parse import quote, urlencode

STEP_SECONDS = 30
DIGITS = 6
SECRET_BYTES = 20  # 160 bits, as RFC 4226 recommends
RECOVERY_CODES = 10
_RECOVERY_ALPHABET = "abcdefghjkmnpqrstuvwxyz23456789"  # no 0/o, 1/l/i
_RECOVERY_LENGTH = 10  # about 49 bits each


def new_secret() -> str:
    return base64.b32encode(secrets.token_bytes(SECRET_BYTES)).decode("ascii").rstrip("=")


def valid_secret(secret: str) -> bool:
    """A base32 secret of at least 160 bits, as made by new_secret."""
    if len(secret) < 32 or len(secret) > 64:
        return False
    try:
        _key(secret)
    except ValueError:
        return False
    return True


def _key(secret: str) -> bytes:
    text = secret.strip().replace(" ", "").upper()
    return base64.b32decode(text + "=" * (-len(text) % 8))


def step_now(now: float | None = None) -> int:
    return int((time.time() if now is None else now) // STEP_SECONDS)


def code_at(secret: str, step: int) -> str:
    digest = hmac.new(_key(secret), struct.pack(">Q", step), hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    number = struct.unpack(">I", digest[offset:offset + 4])[0] & 0x7FFFFFFF
    return str(number % 10**DIGITS).zfill(DIGITS)


def matching_step(secret: str, code: str, *, after: int | None, now: float | None = None) -> int | None:
    """The step ``code`` belongs to, if it is right for now (give or take one step) and
    later than ``after``, the step of the last accepted code."""
    code = code.strip().replace(" ", "")
    if len(code) != DIGITS or not code.isdecimal():
        return None
    # Digits typed in another script or at full width (a keyboard set to Chinese or Japanese
    # does that) are the same digits; compare_digest takes ASCII only.
    code = "".join(str(int(c)) for c in code)
    current = step_now(now)
    found = None
    for step in (current - 1, current, current + 1):
        # Check every candidate, so the time taken does not tell which one matched.
        if hmac.compare_digest(code_at(secret, step), code) and (after is None or step > after):
            found = step
    return found


def otpauth_uri(secret: str, account: str, issuer: str = "DirHive") -> str:
    """What the QR code holds; authenticator apps add the account from it."""
    label = quote(f"{issuer}:{account}", safe="")
    query = urlencode({"secret": secret, "issuer": issuer, "algorithm": "SHA1",
                       "digits": DIGITS, "period": STEP_SECONDS})
    return f"otpauth://totp/{label}?{query}"


def qr_rows(text: str) -> list[str]:
    """The QR code of ``text`` as rows of "1" (dark) and "0", without the quiet zone, for
    the web interface to draw. Medium error correction."""
    import segno

    code = segno.make(text, error="m", micro=False)
    return ["".join("1" if cell else "0" for cell in row) for row in code.matrix]


def new_recovery_codes(n: int = RECOVERY_CODES) -> list[str]:
    codes = []
    for _ in range(n):
        raw = "".join(secrets.choice(_RECOVERY_ALPHABET) for _ in range(_RECOVERY_LENGTH))
        codes.append(f"{raw[:5]}-{raw[5:]}")
    return codes


def normalize_recovery_code(code: str) -> str:
    return "".join(ch for ch in code.lower() if ch.isalnum())


def looks_like_recovery_code(code: str) -> bool:
    return len(normalize_recovery_code(code)) == _RECOVERY_LENGTH


def recovery_hash(code: str) -> str:
    return hashlib.sha256(normalize_recovery_code(code).encode("ascii", "replace")).hexdigest()
