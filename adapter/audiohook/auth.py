"""HTTP Message Signatures authentication for AudioHook.

Implements HMAC-SHA256 verification as used by the Genesys AudioHook protocol.
Reference: purecloudlabs/audiohook-reference-implementation/app/src/authenticator.ts

Wire format
-----------
Signature-Input: sig1=("@request-target" "@authority" "x-api-key"
    "audiohook-organization-id" "audiohook-session-id"
    "audiohook-correlation-id");created=<unix>;nonce=<>=22chars>;
    keyid=<api-key>;alg="hmac-sha256"

Signature: sig1=:<base64_hmac>:

The HMAC key is the base64-decoded client secret.
Max accepted clock skew: 10 seconds.
"""

import base64
import hashlib
import hmac
import logging
import re
import time
from typing import Any

logger = logging.getLogger(__name__)

_REQUIRED_HEADERS = {
    "x-api-key",
    "audiohook-organization-id",
    "audiohook-session-id",
    "audiohook-correlation-id",
}

_SIGNED_COMPONENTS = [
    "@request-target",
    "@authority",
    "x-api-key",
    "audiohook-organization-id",
    "audiohook-session-id",
    "audiohook-correlation-id",
]

MAX_AGE_SECS = 10
NONCE_MIN_LEN = 22


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def verify_auth(
    *,
    method: str,
    path: str,
    authority: str,
    headers: dict[str, str],
    api_key: str,
    client_secret_b64: str,
    require_signature: bool = True,
) -> tuple[bool, str]:
    """Return (ok, reason). reason is empty on success."""
    # Normalise header names to lowercase
    h = {k.lower(): v for k, v in headers.items()}

    # 1. Check required headers are present
    for hdr in _REQUIRED_HEADERS:
        if not h.get(hdr):
            return False, f"Missing required header: {hdr}"

    # 2. API key must match config
    if h["x-api-key"] != api_key:
        return False, "Invalid API key"

    # 3. Signature validation
    if require_signature:
        sig_input = h.get("signature-input", "")
        sig = h.get("signature", "")
        if not sig_input or not sig:
            return False, "Missing Signature or Signature-Input header"

        ok, reason = _verify_signature(
            method=method,
            path=path,
            authority=authority,
            headers=h,
            client_secret_b64=client_secret_b64,
        )
        if not ok:
            return False, reason

    return True, ""


def build_auth_headers(
    *,
    method: str,
    path: str,
    authority: str,
    api_key: str,
    client_secret_b64: str,
    org_id: str,
    session_id: str,
    correlation_id: str,
) -> dict[str, str]:
    """Generate Signature-Input + Signature headers for the stub client."""
    import secrets

    nonce = secrets.token_urlsafe(22)
    created = int(time.time())

    components_str = " ".join(f'"{c}"' for c in _SIGNED_COMPONENTS)
    sig_params = (
        f'({components_str})'
        f';created={created}'
        f';nonce={nonce}'
        f';keyid={api_key}'
        f';alg="hmac-sha256"'
    )

    plain_headers = {
        "x-api-key": api_key,
        "audiohook-organization-id": org_id,
        "audiohook-session-id": session_id,
        "audiohook-correlation-id": correlation_id,
    }

    sig_base = _build_sig_base(
        method=method,
        path=path,
        authority=authority,
        headers=plain_headers,
        components=_SIGNED_COMPONENTS,
        sig_params_value=sig_params,
    )

    key = base64.b64decode(client_secret_b64)
    digest = hmac.new(key, sig_base, hashlib.sha256).digest()
    sig_b64 = base64.b64encode(digest).decode()

    return {
        "Signature-Input": f"sig1={sig_params}",
        "Signature": f"sig1=:{sig_b64}:",
    }


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------

def _verify_signature(
    *,
    method: str,
    path: str,
    authority: str,
    headers: dict[str, str],   # already lowercased
    client_secret_b64: str,
) -> tuple[bool, str]:
    sig_input_raw = headers.get("signature-input", "")
    sig_raw = headers.get("signature", "")

    try:
        sig_name, components, params = _parse_signature_input(sig_input_raw)
    except ValueError as e:
        return False, f"Bad Signature-Input: {e}"

    # Validate created timestamp
    created = params.get("created", 0)
    now = time.time()
    if abs(now - created) > MAX_AGE_SECS:
        return False, f"Signature too old or future: created={created}, now={int(now)}"

    # Validate nonce length
    nonce = params.get("nonce", "")
    if len(nonce) < NONCE_MIN_LEN:
        return False, f"Nonce too short: {len(nonce)} < {NONCE_MIN_LEN}"

    # keyid must match x-api-key
    if params.get("keyid") != headers.get("x-api-key", ""):
        return False, "Signature keyid does not match x-api-key"

    # Parse the provided signature bytes
    try:
        provided_sig_name, provided_bytes = _parse_signature(sig_raw)
    except ValueError as e:
        return False, f"Bad Signature: {e}"

    if provided_sig_name != sig_name:
        return False, "Signature name mismatch"

    # The sig_params_value is everything after "sig_name=" in Signature-Input
    sig_params_value = sig_input_raw[len(sig_name) + 1:]

    sig_base = _build_sig_base(
        method=method,
        path=path,
        authority=authority,
        headers=headers,
        components=components,
        sig_params_value=sig_params_value,
    )

    key = base64.b64decode(client_secret_b64)
    expected = hmac.new(key, sig_base, hashlib.sha256).digest()

    if not hmac.compare_digest(expected, provided_bytes):
        return False, "Signature mismatch"

    return True, ""


def _build_sig_base(
    *,
    method: str,
    path: str,
    authority: str,
    headers: dict[str, str],
    components: list[str],
    sig_params_value: str,
) -> bytes:
    lines: list[str] = []
    for comp in components:
        if comp == "@request-target":
            # RFC 9421 (draft-ietf-httpbis-message-signatures): @request-target is the
            # origin-form request target (path + optional query), NOT "method path".
            # Genesys signs path-only (its verifier resolves @request-target to
            # request.url); prepending the method breaks verification of real sessions.
            lines.append(f'"@request-target": {path}')
        elif comp == "@authority":
            lines.append(f'"@authority": {authority}')
        else:
            val = headers.get(comp.lower(), headers.get(comp, ""))
            lines.append(f'"{comp}": {val}')
    lines.append(f'"@signature-params": {sig_params_value}')
    return "\n".join(lines).encode("utf-8")


def _parse_signature_input(raw: str) -> tuple[str, list[str], dict[str, Any]]:
    """Parse 'sig1=("comp1" "comp2" ...);key=val;...' """
    m = re.match(r'(\w+)=\(([^)]*)\)(.*)', raw.strip())
    if not m:
        raise ValueError("Expected 'signame=(components)params'")

    sig_name = m.group(1)
    components = re.findall(r'"([^"]*)"', m.group(2))
    params_str = m.group(3)

    params: dict[str, Any] = {}
    for p in re.finditer(r';(\w+)=(?:"([^"]*)"|((?:[^;])+))', params_str):
        key = p.group(1)
        val: Any = p.group(2) if p.group(2) is not None else p.group(3)
        try:
            val = int(val)
        except (ValueError, TypeError):
            pass
        params[key] = val

    return sig_name, components, params


def _parse_signature(raw: str) -> tuple[str, bytes]:
    """Parse 'sig1=:<base64>:' """
    m = re.match(r'(\w+)=:([A-Za-z0-9+/=]+):', raw.strip())
    if not m:
        raise ValueError("Expected 'signame=:base64:'")
    return m.group(1), base64.b64decode(m.group(2))
