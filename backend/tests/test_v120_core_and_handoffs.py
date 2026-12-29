"""Tests for v1.2.0 ai-workforce-core adoption and signed v1= HMAC handoffs."""

from __future__ import annotations

import json

from httpx import AsyncClient

from app.core.workforce_core import build_handoff_headers


async def test_signed_legal_handoffs_hitl_idempotency_and_audit(
    async_client: AsyncClient,
) -> None:
    client = async_client
    secret = "dev-workforce-signing-secret-do-not-use-in-prod"

    # Reject unsigned request
    unauth = await client.post("/api/v1/handoffs/inbound", json={"delivery_id": "del-0"})
    assert unauth.status_code == 401

    # Low-risk signed handoff accepted and PII-redacted
    low_payload = {
        "delivery_id": "del-low-1001",
        "source_agent": "ai-procurement-manager",
        "risk_level": "low",
        "summary": "Review vendor contact alice@example.com MSA renewal",
    }
    raw_low = json.dumps(low_payload, separators=(",", ":")).encode("utf-8")
    ok = await client.post(
        "/api/v1/handoffs/inbound",
        content=raw_low,
        headers=build_handoff_headers(raw_low, secret),
    )
    assert ok.status_code == 200
    assert ok.json()["status"] == "accepted"
    assert ok.json()["idempotent_replay"] is False

    # Replay is idempotent
    replay = await client.post(
        "/api/v1/handoffs/inbound",
        content=raw_low,
        headers=build_handoff_headers(raw_low, secret),
    )
    assert replay.status_code == 200
    assert replay.json()["idempotent_replay"] is True

    # High-risk unapproved handoff triggers HTTP 409 counsel HITL gate
    high_payload = {
        "delivery_id": "del-high-2002",
        "source_agent": "ai-procurement-manager",
        "risk_level": "high",
        "privileged": True,
        "summary": "Indemnity cap removal",
    }
    raw_high = json.dumps(high_payload, separators=(",", ":")).encode("utf-8")
    blocked = await client.post(
        "/api/v1/handoffs/inbound",
        content=raw_high,
        headers=build_handoff_headers(raw_high, secret),
    )
    assert blocked.status_code == 409
    assert blocked.json()["detail"]["required_role"] == "general_counsel"

    # Outbound sign helper + audit chain verification
    signed = await client.post(
        "/api/v1/handoffs/sign",
        json={
            "delivery_id": "del-out-3003",
            "contract_id": "MSA-90",
            "risk_level": "low",
            "summary": "Approved standard MSA",
        },
    )
    assert signed.status_code == 200
    assert signed.json()["headers"]["X-Workforce-Signature"].startswith("v1=")

    verify = await client.get("/api/v1/handoffs/audit/verify")
    assert verify.status_code == 200
    assert verify.json()["valid"] is True
    assert verify.json()["total_entries"] >= 3
