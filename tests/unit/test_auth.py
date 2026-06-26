"""Unit tests for AudioHook HMAC-SHA256 authentication."""

import base64
import time
import uuid

import pytest

from adapter.audiohook.auth import build_auth_headers, verify_auth

# Stable test credentials
API_KEY = "test-api-key-12345"
CLIENT_SECRET_RAW = b"super-secret-key-for-testing-only"
CLIENT_SECRET_B64 = base64.b64encode(CLIENT_SECRET_RAW).decode()

ORG_ID = str(uuid.uuid4())
SESSION_ID = str(uuid.uuid4())
CORRELATION_ID = str(uuid.uuid4())

METHOD = "GET"
PATH = "/audiohook"
AUTHORITY = "localhost:8080"


def _make_base_headers() -> dict[str, str]:
    return {
        "x-api-key": API_KEY,
        "audiohook-organization-id": ORG_ID,
        "audiohook-session-id": SESSION_ID,
        "audiohook-correlation-id": CORRELATION_ID,
        "host": AUTHORITY,
    }


def _signed_headers() -> dict[str, str]:
    sig_hdrs = build_auth_headers(
        method=METHOD,
        path=PATH,
        authority=AUTHORITY,
        api_key=API_KEY,
        client_secret_b64=CLIENT_SECRET_B64,
        org_id=ORG_ID,
        session_id=SESSION_ID,
        correlation_id=CORRELATION_ID,
    )
    headers = _make_base_headers()
    headers.update({k.lower(): v for k, v in sig_hdrs.items()})
    return headers


# ---------------------------------------------------------------------------
# Happy path
# ---------------------------------------------------------------------------

def test_verify_auth_passes_with_valid_signature():
    headers = _signed_headers()
    ok, reason = verify_auth(
        method=METHOD, path=PATH, authority=AUTHORITY,
        headers=headers,
        api_key=API_KEY,
        client_secret_b64=CLIENT_SECRET_B64,
        require_signature=True,
    )
    assert ok, f"Expected auth pass but got: {reason}"


def test_verify_auth_passes_without_signature_when_not_required():
    headers = _make_base_headers()
    ok, reason = verify_auth(
        method=METHOD, path=PATH, authority=AUTHORITY,
        headers=headers,
        api_key=API_KEY,
        client_secret_b64=CLIENT_SECRET_B64,
        require_signature=False,
    )
    assert ok, reason


# ---------------------------------------------------------------------------
# Failure cases
# ---------------------------------------------------------------------------

def test_wrong_api_key_rejected():
    headers = _signed_headers()
    headers["x-api-key"] = "wrong-key"
    ok, reason = verify_auth(
        method=METHOD, path=PATH, authority=AUTHORITY,
        headers=headers,
        api_key=API_KEY,
        client_secret_b64=CLIENT_SECRET_B64,
        require_signature=False,
    )
    assert not ok
    assert "key" in reason.lower()


def test_missing_required_header_rejected():
    for missing_header in [
        "audiohook-organization-id",
        "audiohook-session-id",
        "audiohook-correlation-id",
    ]:
        headers = _make_base_headers()
        del headers[missing_header]
        ok, reason = verify_auth(
            method=METHOD, path=PATH, authority=AUTHORITY,
            headers=headers,
            api_key=API_KEY,
            client_secret_b64=CLIENT_SECRET_B64,
            require_signature=False,
        )
        assert not ok, f"Expected rejection for missing {missing_header}"


def test_tampered_signature_rejected():
    headers = _signed_headers()
    # Flip one char in the base64 signature value
    sig = headers["signature"]
    if sig.endswith("A:"):
        headers["signature"] = sig[:-2] + "B:"
    else:
        headers["signature"] = sig[:-2] + "A:"

    ok, reason = verify_auth(
        method=METHOD, path=PATH, authority=AUTHORITY,
        headers=headers,
        api_key=API_KEY,
        client_secret_b64=CLIENT_SECRET_B64,
        require_signature=True,
    )
    assert not ok
    assert "mismatch" in reason.lower() or "bad" in reason.lower()


def test_missing_signature_header_rejected_when_required():
    headers = _make_base_headers()
    ok, reason = verify_auth(
        method=METHOD, path=PATH, authority=AUTHORITY,
        headers=headers,
        api_key=API_KEY,
        client_secret_b64=CLIENT_SECRET_B64,
        require_signature=True,
    )
    assert not ok
    assert "missing" in reason.lower()


def test_wrong_client_secret_rejected():
    wrong_secret = base64.b64encode(b"completely-different-secret").decode()
    headers = _signed_headers()   # signed with correct secret
    ok, reason = verify_auth(
        method=METHOD, path=PATH, authority=AUTHORITY,
        headers=headers,
        api_key=API_KEY,
        client_secret_b64=wrong_secret,   # verify with wrong secret
        require_signature=True,
    )
    assert not ok
    assert "mismatch" in reason.lower()


def test_sign_and_verify_round_trip():
    """build_auth_headers → verify_auth must be consistent."""
    for _ in range(3):   # run a few times to catch nonce/timing issues
        sig_hdrs = build_auth_headers(
            method=METHOD, path=PATH, authority=AUTHORITY,
            api_key=API_KEY, client_secret_b64=CLIENT_SECRET_B64,
            org_id=ORG_ID, session_id=SESSION_ID, correlation_id=CORRELATION_ID,
        )
        combined = _make_base_headers()
        combined.update({k.lower(): v for k, v in sig_hdrs.items()})
        ok, reason = verify_auth(
            method=METHOD, path=PATH, authority=AUTHORITY,
            headers=combined,
            api_key=API_KEY,
            client_secret_b64=CLIENT_SECRET_B64,
            require_signature=True,
        )
        assert ok, reason
