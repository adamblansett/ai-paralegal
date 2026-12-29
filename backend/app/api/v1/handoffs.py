"""Signed v1= HMAC-SHA256 inter-agent handoffs for ai-paralegal."""

from __future__ import annotations

import json
import os
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field

from app.core.workforce_core import (
    SIGNATURE_HEADER,
    TIMESTAMP_HEADER,
    USING_WORKFORCE_CORE,
    HandoffAuditLedger,
    HandoffSignatureError,
    build_handoff_headers,
    verify_handoff_signature,
)

router = APIRouter(prefix="/handoffs", tags=["handoffs"])

_DEFAULT_SECRET = "dev-workforce-signing-secret-do-not-use-in-prod"
_ledger = HandoffAuditLedger()
_seen_delivery_ids: dict[str, dict[str, Any]] = {}


def _signing_secret() -> str:
    return os.getenv("WORKFORCE_SIGNING_SECRET") or _DEFAULT_SECRET


class ContractReviewSignRequest(BaseModel):
    delivery_id: str = Field(..., min_length=4)
    contract_id: str = Field(..., min_length=2)
    risk_level: str = Field(default="low")
    privileged: bool = False
    summary: str = Field(..., min_length=2)


@router.post("/inbound")
async def receive_signed_handoff(request: Request) -> dict[str, Any]:
    raw_body = await request.body()
    ts_header = request.headers.get(TIMESTAMP_HEADER)
    sig_header = request.headers.get(SIGNATURE_HEADER)
    try:
        verify_handoff_signature(raw_body, _signing_secret(), ts_header, sig_header)
    except HandoffSignatureError as exc:
        raise HTTPException(status_code=401, detail=str(exc)) from exc

    payload = json.loads(raw_body.decode("utf-8"))
    delivery_id = str(payload.get("delivery_id") or "")
    if not delivery_id:
        raise HTTPException(status_code=422, detail="delivery_id is required")

    if delivery_id in _seen_delivery_ids:
        return {**_seen_delivery_ids[delivery_id], "idempotent_replay": True}

    risk_level = str(payload.get("risk_level") or "low").lower()
    privileged = bool(payload.get("privileged", False))
    approval = payload.get("approval")
    if (risk_level in {"high", "critical"} or privileged) and not approval:
        audit = _ledger.append(
            "handoff.hitl_blocked",
            str(payload.get("source_agent") or "external-agent"),
            {"delivery_id": delivery_id, "risk_level": risk_level, "privileged": privileged},
        )
        raise HTTPException(
            status_code=409,
            detail={
                "error": "hitl_approval_required",
                "delivery_id": delivery_id,
                "required_role": "general_counsel",
                "reason": "High-risk or privileged legal handoff requires counsel sign-off.",
                "audit_hash": audit["entry_hash"],
            },
        )

    redacted_summary = _ledger.redact_text(str(payload.get("summary") or ""))
    audit = _ledger.append(
        "handoff.accepted",
        str(payload.get("source_agent") or "external-agent"),
        {"delivery_id": delivery_id, "risk_level": risk_level, "summary": redacted_summary},
    )
    response = {
        "status": "accepted",
        "delivery_id": delivery_id,
        "idempotent_replay": False,
        "using_workforce_core": USING_WORKFORCE_CORE,
        "redacted_summary": redacted_summary,
        "audit_hash": audit["entry_hash"],
    }
    _seen_delivery_ids[delivery_id] = response
    return response


@router.post("/sign")
async def sign_contract_review_handoff(req: ContractReviewSignRequest) -> dict[str, Any]:
    envelope = {
        "schema_version": "1.0",
        "event_type": "legal.contract.review_completed.v1",
        "source_agent": "ai-paralegal",
        "target_agent": "ai-procurement-manager",
        "delivery_id": req.delivery_id,
        "contract_id": req.contract_id,
        "risk_level": req.risk_level,
        "privileged": req.privileged,
        "summary": _ledger.redact_text(req.summary),
    }
    raw = json.dumps(envelope, separators=(",", ":")).encode("utf-8")
    headers = build_handoff_headers(raw, _signing_secret())
    _ledger.append("handoff.signed", "ai-paralegal", {"delivery_id": req.delivery_id})
    return {"headers": headers, "envelope": envelope}


@router.get("/audit/verify")
async def verify_handoff_audit() -> dict[str, Any]:
    return _ledger.verify()
