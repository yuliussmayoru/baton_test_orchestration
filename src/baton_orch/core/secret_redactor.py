"""Recursive secret redactor including URL-encoded variants."""

from __future__ import annotations

import re
import urllib.parse
from typing import Any, Dict, Iterable, Optional, Set

SECRET_KEY_PATTERN = re.compile(
    r"(pass(word)?|secret|token|api[_-]?key|private[_-]?key|auth|credential)",
    re.IGNORECASE,
)
REDACTED = "***REDACTED***"


class SecretRedactor:
    def __init__(self) -> None:
        self._secrets: Set[str] = set()

    def add_secret(self, value: Optional[str]) -> None:
        if not value:
            return
        trimmed = value.strip()
        # Ignore trivial short strings (< 4 chars) to avoid mangling ordinary words/digits
        if len(trimmed) >= 4:
            self._secrets.add(trimmed)
            try:
                url_encoded = urllib.parse.quote(trimmed, safe="")
                if url_encoded != trimmed and len(url_encoded) >= 4:
                    self._secrets.add(url_encoded)
            except Exception:  # noqa: BLE001
                pass

    def add_env_map(
        self,
        env: Dict[str, str],
        explicit_secret_keys: Optional[Iterable[str]] = None,
    ) -> None:
        explicit = set(explicit_secret_keys or ())
        for k, v in env.items():
            if k in explicit or SECRET_KEY_PATTERN.search(k):
                self.add_secret(v)

    def redact_string(self, text: str) -> str:
        if not text or not self._secrets:
            return text
        ordered = sorted(self._secrets, key=len, reverse=True)
        out = text
        for secret in ordered:
            if secret in out:
                out = out.replace(secret, REDACTED)
        return out

    def redact_value(self, value: Any, key_hint: Optional[str] = None) -> Any:
        if value is None:
            return value
        if isinstance(value, str):
            if key_hint and SECRET_KEY_PATTERN.search(key_hint) and value.strip():
                return REDACTED
            return self.redact_string(value)
        if isinstance(value, list):
            return [self.redact_value(item) for item in value]
        if isinstance(value, tuple):
            return [self.redact_value(item) for item in value]
        if isinstance(value, dict):
            return {k: self.redact_value(v, str(k)) for k, v in value.items()}
        return value
