"""Zero-dependency cryptographic authentication (HMAC-SHA256, Bearer, TLS/mTLS) for distributed BatonOrch."""

from __future__ import annotations

import hashlib
import hmac
import secrets
import ssl
import threading
import time
from typing import Dict, Iterable, Mapping, Optional, Tuple

HEADER_KEY_ID = "X-Baton-Key-Id"
HEADER_TIMESTAMP = "X-Baton-Timestamp"
HEADER_NONCE = "X-Baton-Nonce"
HEADER_SIGNATURE = "X-Baton-Signature"


def compute_hmac_signature(
    *,
    method: str,
    path: str,
    timestamp: str,
    nonce: str,
    body: bytes,
    secret: str,
) -> str:
    """Compute canonical HMAC-SHA256 signature over request method, path, timestamp, nonce, and body hash."""
    body_sha256 = hashlib.sha256(body).hexdigest()
    canonical = f"{method.upper()}\n{path}\n{timestamp}\n{nonce}\n{body_sha256}".encode("utf-8")
    digest = hmac.new(secret.encode("utf-8"), canonical, hashlib.sha256).hexdigest()
    return f"sha256={digest}"


def sign_hmac_headers(
    *,
    method: str,
    path: str,
    body: bytes,
    key_id: str,
    secret: str,
    timestamp: Optional[str] = None,
    nonce: Optional[str] = None,
) -> Dict[str, str]:
    ts = timestamp if timestamp is not None else str(int(time.time()))
    nc = nonce if nonce is not None else secrets.token_hex(16)
    sig = compute_hmac_signature(
        method=method,
        path=path,
        timestamp=ts,
        nonce=nc,
        body=body,
        secret=secret,
    )
    return {
        HEADER_KEY_ID: key_id,
        HEADER_TIMESTAMP: ts,
        HEADER_NONCE: nc,
        HEADER_SIGNATURE: sig,
    }


def build_auth_headers(
    *,
    method: str,
    path: str,
    body: bytes,
    mode: str,
    key_id: Optional[str] = None,
    secret: Optional[str] = None,
    token: Optional[str] = None,
) -> Dict[str, str]:
    normalized = mode.lower().strip()
    if normalized == "hmac":
        if not key_id or not secret:
            raise ValueError("HMAC auth requires non-empty key_id and secret")
        return sign_hmac_headers(method=method, path=path, body=body, key_id=key_id, secret=secret)
    if normalized == "bearer":
        if not token:
            raise ValueError("Bearer auth requires a non-empty token")
        return {"Authorization": f"Bearer {token}"}
    if normalized == "none":
        return {}
    raise ValueError(f"Unsupported auth mode: {mode!r}")


def _header_get_ci(headers: Mapping[str, str], target: str) -> Optional[str]:
    lower = target.lower()
    for k, v in headers.items():
        if k.lower() == lower:
            return v
    return None


class RequestAuthenticator:
    """Server-side deterministic request verifier with constant-time compare and replay protection."""

    def __init__(
        self,
        *,
        mode: str = "hmac",
        keys: Optional[Mapping[str, str]] = None,
        tokens: Optional[Iterable[str]] = None,
        max_clock_skew_sec: int = 60,
        nonce_ttl_sec: int = 120,
    ) -> None:
        self.mode = mode.lower().strip()
        self.keys: Dict[str, str] = {str(k): str(v) for k, v in (keys or {}).items() if v}
        self.tokens = [str(t) for t in (tokens or []) if t]
        self.max_clock_skew_sec = max(5, int(max_clock_skew_sec))
        self.nonce_ttl_sec = max(self.max_clock_skew_sec * 2, int(nonce_ttl_sec))
        self._lock = threading.Lock()
        self._seen_nonces: Dict[str, float] = {}

    def verify(
        self,
        *,
        method: str,
        path: str,
        headers: Mapping[str, str],
        body: bytes,
    ) -> Tuple[bool, str]:
        if self.mode == "none":
            return True, "ok"

        if self.mode == "bearer":
            auth_hdr = _header_get_ci(headers, "Authorization") or ""
            if not auth_hdr.startswith("Bearer "):
                return False, "Missing Bearer Authorization header"
            provided = auth_hdr[7:].strip()
            for expected in self.tokens:
                if hmac.compare_digest(provided, expected):
                    return True, "ok"
            return False, "Invalid Bearer token"

        if self.mode == "hmac":
            key_id = (_header_get_ci(headers, HEADER_KEY_ID) or "").strip()
            ts_raw = (_header_get_ci(headers, HEADER_TIMESTAMP) or "").strip()
            nonce = (_header_get_ci(headers, HEADER_NONCE) or "").strip()
            signature = (_header_get_ci(headers, HEADER_SIGNATURE) or "").strip()
            if not key_id or not ts_raw or not nonce or not signature:
                return False, "Missing required X-Baton-* HMAC headers"
            secret = self.keys.get(key_id)
            if not secret:
                return False, f"Unknown HMAC key_id: {key_id}"
            try:
                ts_val = int(ts_raw)
            except ValueError:
                return False, "Invalid X-Baton-Timestamp (must be integer epoch seconds)"
            now = time.time()
            if abs(now - ts_val) > self.max_clock_skew_sec:
                return False, f"Timestamp skew exceeds {self.max_clock_skew_sec}s"
            expected_sig = compute_hmac_signature(
                method=method,
                path=path,
                timestamp=ts_raw,
                nonce=nonce,
                body=body,
                secret=secret,
            )
            if not hmac.compare_digest(signature, expected_sig):
                return False, "HMAC signature mismatch"

            # Replay protection: reject duplicate nonces within TTL window
            nonce_key = f"{key_id}:{nonce}"
            with self._lock:
                cutoff = now - self.nonce_ttl_sec
                expired = [k for k, seen_at in self._seen_nonces.items() if seen_at < cutoff]
                for k in expired:
                    del self._seen_nonces[k]
                if nonce_key in self._seen_nonces:
                    return False, "Replay detected: nonce already used"
                self._seen_nonces[nonce_key] = now
            return True, "ok"

        return False, f"Unsupported server auth mode: {self.mode}"


def build_server_ssl_context(
    *,
    certfile: str,
    keyfile: str,
    ca_cert: Optional[str] = None,
    require_client_cert: bool = False,
) -> ssl.SSLContext:
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.load_cert_chain(certfile=certfile, keyfile=keyfile)
    if ca_cert:
        ctx.load_verify_locations(cafile=ca_cert)
    if require_client_cert:
        ctx.verify_mode = ssl.CERT_REQUIRED
    return ctx


def build_client_ssl_context(
    *,
    ca_cert: Optional[str] = None,
    client_cert: Optional[str] = None,
    client_key: Optional[str] = None,
    verify_tls: bool = True,
) -> Optional[ssl.SSLContext]:
    if not ca_cert and not client_cert and verify_tls:
        return None
    ctx = ssl.create_default_context(cafile=ca_cert) if verify_tls else ssl._create_unverified_context()
    if client_cert:
        ctx.load_cert_chain(certfile=client_cert, keyfile=client_key)
    return ctx
