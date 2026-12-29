"""Adapter adopting `ai-workforce-core` primitives with deterministic offline fallbacks."""

from __future__ import annotations

import hashlib
import hmac
import json
import time
from typing import Any

SIGNATURE_HEADER = "X-Workforce-Signature"
TIMESTAMP_HEADER = "X-Workforce-Timestamp"
SIGNATURE_PREFIX = "v1="
DEFAULT_REPLAY_WINDOW_SECONDS = 300
GENESIS_HASH = "0" * 64

try:
    from ai_workforce_core import (
        AuditChain as _CoreAuditChain,
    )
    from ai_workforce_core import (
        HandoffSignatureError,
        PIIRedactor,
        build_handoff_headers,
        sign_handoff_payload,
        verify_handoff_signature,
    )

    USING_WORKFORCE_CORE = True
except ImportError:  # pragma: no cover - fallback when optional extra is absent
    USING_WORKFORCE_CORE = False

    class HandoffSignatureError(ValueError):  # type: ignore[no-redef]
        """Raised when an inter-agent handoff HMAC signature cannot be verified."""

    def _compute_digest(raw_body: bytes, secret: str, timestamp: int) -> str:
        return hmac.new(
            secret.encode("utf-8"),
            f"{timestamp}.".encode() + raw_body,
            hashlib.sha256,
        ).hexdigest()

    def sign_handoff_payload(
        raw_body: bytes,
        secret: str,
        timestamp: int | None = None,
    ) -> tuple[str, str]:
        ts = int(time.time()) if timestamp is None else int(timestamp)
        return str(ts), f"{SIGNATURE_PREFIX}{_compute_digest(raw_body, secret, ts)}"

    def build_handoff_headers(
        raw_body: bytes,
        secret: str,
        timestamp: int | None = None,
    ) -> dict[str, str]:
        ts, sig = sign_handoff_payload(raw_body, secret, timestamp=timestamp)
        return {
            TIMESTAMP_HEADER: ts,
            SIGNATURE_HEADER: sig,
            "Content-Type": "application/json",
        }

    def verify_handoff_signature(
        raw_body: bytes,
        secret: str,
        timestamp_header: str | None,
        signature_header: str | None,
        *,
        now: int | None = None,
        max_age_seconds: int = DEFAULT_REPLAY_WINDOW_SECONDS,
    ) -> int:
        if not timestamp_header or not signature_header:
            raise HandoffSignatureError(
                f"Missing required headers: {TIMESTAMP_HEADER} and {SIGNATURE_HEADER}"
            )
        try:
            ts = int(timestamp_header.strip())
        except ValueError as exc:
            raise HandoffSignatureError(
                f"Invalid {TIMESTAMP_HEADER}: {timestamp_header!r}"
            ) from exc
        current_ts = int(time.time()) if now is None else int(now)
        if abs(current_ts - ts) > max_age_seconds:
            raise HandoffSignatureError("Timestamp outside replay window")
        sig = signature_header.strip()
        if not sig.startswith(SIGNATURE_PREFIX):
            raise HandoffSignatureError(f"Signature must start with {SIGNATURE_PREFIX!r}")
        expected = _compute_digest(raw_body, secret, ts)
        if not hmac.compare_digest(sig[len(SIGNATURE_PREFIX) :], expected):
            raise HandoffSignatureError("HMAC-SHA256 signature mismatch")
        return ts

    class PIIRedactor:  # type: ignore[no-redef]
        """Minimal fallback redactor when `ai-workforce-core` is not installed."""

        def redact_text(self, text: str) -> Any:
            return type("_R", (), {"redacted_text": text, "redaction_count": 0})()

    _CoreAuditChain = None  # type: ignore[assignment,misc]


class HandoffAuditLedger:
    """Append-only SHA-256 hash-chained ledger for inter-agent handoff events."""

    def __init__(self) -> None:
        self._entries: list[dict[str, Any]] = []
        self._redactor = PIIRedactor()

    def redact_text(self, text: str) -> str:
        res = self._redactor.redact_text(text)
        return str(getattr(res, "redacted_text", text))

    def append(self, event_type: str, actor: str, metadata: dict[str, Any]) -> dict[str, Any]:
        prev_hash = self._entries[-1]["entry_hash"] if self._entries else GENESIS_HASH
        index = len(self._entries)
        body = {
            "index": index,
            "event_type": event_type,
            "actor": actor,
            "metadata": metadata,
            "prev_hash": prev_hash,
        }
        canonical = json.dumps(body, sort_keys=True, separators=(",", ":")).encode("utf-8")
        entry_hash = hashlib.sha256(canonical).hexdigest()
        record = {**body, "entry_hash": entry_hash}
        self._entries.append(record)
        return record

    def verify(self) -> dict[str, Any]:
        expected_prev = GENESIS_HASH
        for idx, entry in enumerate(self._entries):
            if entry["prev_hash"] != expected_prev:
                return {
                    "valid": False,
                    "total_entries": len(self._entries),
                    "broken_index": idx,
                    "using_workforce_core": USING_WORKFORCE_CORE,
                }
            canonical = json.dumps(
                {
                    "index": entry["index"],
                    "event_type": entry["event_type"],
                    "actor": entry["actor"],
                    "metadata": entry["metadata"],
                    "prev_hash": entry["prev_hash"],
                },
                sort_keys=True,
                separators=(",", ":"),
            ).encode("utf-8")
            if hashlib.sha256(canonical).hexdigest() != entry["entry_hash"]:
                return {
                    "valid": False,
                    "total_entries": len(self._entries),
                    "broken_index": idx,
                    "using_workforce_core": USING_WORKFORCE_CORE,
                }
            expected_prev = entry["entry_hash"]
        return {
            "valid": True,
            "total_entries": len(self._entries),
            "head_hash": self._entries[-1]["entry_hash"] if self._entries else GENESIS_HASH,
            "using_workforce_core": USING_WORKFORCE_CORE,
        }


__all__ = [
    "DEFAULT_REPLAY_WINDOW_SECONDS",
    "SIGNATURE_HEADER",
    "SIGNATURE_PREFIX",
    "TIMESTAMP_HEADER",
    "USING_WORKFORCE_CORE",
    "HandoffAuditLedger",
    "HandoffSignatureError",
    "build_handoff_headers",
    "sign_handoff_payload",
    "verify_handoff_signature",
]
