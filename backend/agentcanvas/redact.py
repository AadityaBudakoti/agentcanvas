"""Secret redaction applied at every exit point (events, errors, audit rows, logs)."""
from __future__ import annotations

import re
import threading

SECRET_PATTERNS = [
    re.compile(r"sk-ant-[A-Za-z0-9_\-]{16,}"),
    re.compile(r"sk-[A-Za-z0-9_\-]{16,}"),
    re.compile(r"AIza[0-9A-Za-z\-_]{30,}"),
    re.compile(r"gh[pousr]_[A-Za-z0-9]{20,}"),
    re.compile(r"github_pat_[A-Za-z0-9_]{20,}"),
    re.compile(r"AKIA[0-9A-Z]{16}"),
    re.compile(r"(?i)bearer\s+[A-Za-z0-9\-._~+/]{12,}=*"),
    re.compile(r"eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}"),
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
]


class SecretRedactor:
    """Live registry of credentials in use plus pattern-based scrubbing."""

    def __init__(self) -> None:
        self._live: set[str] = set()
        self._lock = threading.Lock()

    def register(self, secret: str | None) -> None:
        if secret and len(secret) >= 8:
            with self._lock:
                self._live.add(secret)

    def redact(self, text: str) -> str:
        if not text:
            return text
        with self._lock:
            live = sorted(self._live, key=len, reverse=True)
        for s in live:
            text = text.replace(s, "[REDACTED]")
        for pat in SECRET_PATTERNS:
            text = pat.sub("[REDACTED]", text)
        return text


def find_secrets(text: str) -> list[str]:
    """Names of patterns that match (used to flag diffs that add secret-looking strings)."""
    return [p.pattern[:24] for p in SECRET_PATTERNS if p.search(text)]


redactor = SecretRedactor()
