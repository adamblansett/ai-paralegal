"""Idempotent deterministic demo dataset seeder for AI Paralegal.

Seeds realistic sample legal matters, contracts & clauses, v1/v2 redline diffs,
ethical walls, conflict-check parties, contractual obligations, and tamper-evident
SHA-256 hash-chained audit logs using the application's actual SQLAlchemy models
and services (supporting both SQLite/in-memory and PostgreSQL).

Usage:
    python -m app.scripts.seed_demo --init-db --json
"""

from __future__ import annotations

import argparse
import asyncio
import difflib
import hashlib
import json
import uuid
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings, get_settings
from app.db.session import dispose_engine, get_session_factory, init_db
from app.llm.embeddings import EmbeddingService
from app.models.audit_log import AuditLog
from app.models.document import Document, DocumentChunk
from app.models.finding import ExtractedFinding
from app.models.legal_ops import EthicalWall, MatterObligation
from app.models.matter import Matter
from app.models.playbook import Playbook
from app.models.review_task import ReviewTask
from app.models.user import MatterMembership, User
from app.services.audit import record_audit_log, verify_matter_audit_chain
from app.services.comparison import compare_matter_documents
from app.services.seed import (
    ensure_default_organization,
    ensure_default_playbook,
    ensure_demo_users,
)
from app.storage.base import StorageBackend

DEMO_SEED_NAMESPACE = uuid.UUID("7f3b8c90-4a12-4d3e-9a51-2026a19a2a1e")


def demo_uuid(key: str) -> uuid.UUID:
    """Return a deterministic UUIDv5 scoped to the AI Paralegal demo seed namespace."""
    return uuid.uuid5(DEMO_SEED_NAMESPACE, key)


@dataclass(slots=True)
class DemoSeedSummary:
    """Structured counts and integrity verification results for a demo seed run."""

    organization_slug: str
    users_total: int
    playbooks_total: int
    matters_created: int
    matters_total: int
    memberships_created: int
    memberships_total: int
    documents_created: int
    documents_total: int
    chunks_created: int
    chunks_total: int
    review_tasks_created: int
    review_tasks_total: int
    findings_created: int
    findings_total: int
    redline_diffs_created: int
    redline_diffs_total: int
    conflict_parties_created: int
    conflict_parties_total: int
    ethical_walls_created: int
    ethical_walls_total: int
    obligations_created: int
    obligations_total: int
    audit_logs_created: int
    audit_logs_total: int
    audit_chains_verified: dict[str, bool]

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


_MSA_V1_SECTIONS: list[tuple[str, str]] = [
    (
        "SECTION 1. PARTIES AND SCOPE",
        (
            "This Master Services Agreement (Version 1 - Baseline) is entered into as of "
            "January 15, 2026 by and between Apex Cloud Corp. ('Vendor') and Meridian Legal "
            "Group LLP ('Client'). Vendor shall provide enterprise document hosting services "
            "with a 99.9% uptime SLA and approved sub-processor Stratos Sub-Processors LLC."
        ),
    ),
    (
        "SECTION 4. INTELLECTUAL PROPERTY",
        (
            "Client retains sole and exclusive ownership of all Client Content, pre-existing "
            "legal templates, workflows, and background intellectual property. Vendor receives "
            "only a limited, non-exclusive license to process Client Content solely to perform "
            "the Services."
        ),
    ),
    (
        "SECTION 6. MUTUAL INDEMNIFICATION",
        (
            "Each party provides mutual indemnification and shall defend, indemnify, and hold "
            "harmless the other party against third-party claims arising from IP infringement, "
            "gross negligence, or breach of data confidentiality obligations."
        ),
    ),
    (
        "SECTION 7. LIMITATION OF LIABILITY",
        (
            "Each party's total aggregate liability under this Agreement shall be capped at "
            "twelve (12) months of fees paid ($240,000), with super-cap carve-outs for "
            "indemnification, gross negligence, willful misconduct, and breach of confidentiality."
        ),
    ),
    (
        "SECTION 8. TERM, RENEWAL, AND CURE PERIOD",
        (
            "The initial term is twelve (12) months. Either party may terminate for material "
            "breach if uncured after 30 calendar days to cure following written notice. Renewal "
            "requires mutual written confirmation with 30 days' prior written notice."
        ),
    ),
    (
        "SECTION 9. GOVERNING LAW AND ASSIGNMENT",
        (
            "This Agreement is governed by the laws of the State of New York. Neither party may "
            "assign this Agreement without the other party's prior written consent."
        ),
    ),
]

_MSA_V2_SECTIONS: list[tuple[str, str]] = [
    (
        "SECTION 1. PARTIES AND SCOPE",
        (
            "This Master Services Agreement (Version 2 - Vendor Redline) is entered into as of "
            "February 1, 2026 by and between Apex Cloud Corp. ('Vendor') and Meridian Legal "
            "Group LLP ('Client'). Vendor shall use commercially reasonable efforts to provide "
            "cloud hosting services and may engage Stratos Sub-Processors LLC without notice."
        ),
    ),
    (
        "SECTION 4. INTELLECTUAL PROPERTY",
        (
            "Client irrevocably assigns to Vendor all right, title, and interest worldwide in "
            "any feedback, configurations, workflows, prompts, and derivative templates utilized "
            "with the Services, without any carve-out for Client pre-existing IP."
        ),
    ),
    (
        "SECTION 6. INDEMNIFICATION",
        (
            "Client shall solely defend, indemnify, and hold harmless Vendor from any and all "
            "third-party claims, regulatory fines, and attorneys' fees on an uncapped basis. "
            "Vendor provides no IP infringement or confidentiality indemnification to Client."
        ),
    ),
    (
        "SECTION 7. LIMITATION OF LIABILITY",
        (
            "Vendor's total aggregate liability arising out of this Agreement shall not exceed "
            "one (1) month of fees paid by Client ($20,000), with no carve-outs for gross "
            "negligence, willful misconduct, fraud, or breach of confidentiality."
        ),
    ),
    (
        "SECTION 8. TERM, RENEWAL, AND CURE PERIOD",
        (
            "The initial term is twenty-four (24) months and shall automatically renew for "
            "successive 24-month periods unless Client delivers 90 days' prior written notice "
            "before June 30, 2026. Client receives only 10 days to cure any alleged breach."
        ),
    ),
    (
        "SECTION 9. GOVERNING LAW AND ASSIGNMENT",
        (
            "This Agreement is governed by the laws of the State of Delaware. Vendor may assign "
            "this Agreement freely without consent of Client."
        ),
    ),
]

_HELIOS_IP_SECTIONS: list[tuple[str, str]] = [
    (
        "PRIVILEGED & CONFIDENTIAL — ATTORNEY-CLIENT DILIGENCE MEMORANDUM",
        (
            "Prepared by Meridian Legal Group LLP for Helios BioTech Inc. regarding Series C "
            "IP acquisition diligence involving adverse bidder Vanguard Genomics Partners and "
            "shared cloud infrastructure vendor Apex Cloud Corp."
        ),
    ),
    (
        "SCHEDULE A. PATENT CHAIN OF TITLE AND REGULATORY DEADLINES",
        (
            "Helios BioTech Inc. holds Patents US-11,482,910 and US-11,903,441. Closing "
            "disclosure schedules and HSR antitrust filings are due on July 15, 2026. "
            "Vanguard Genomics Partners asserted overlapping CRISPR assay claims in May 2026."
        ),
    ),
]

_NORTHSTAR_EMAIL_SECTIONS: list[tuple[str, str]] = [
    (
        "EMAIL 1 — BILLING DISCREPANCY NOTICE",
        (
            "From: finance@northstar-logistics.example.com\n"
            "To: counsel@firm.example.com\n"
            "Subject: Invoice Dispute — Beacon Freight Systems Inc. & Apex Cloud Corp.\n\n"
            "Beacon Freight Systems Inc. billed $240,000 despite the signed Order Form pricing "
            "schedule reflecting $185,000 annually for the Apex Cloud Corp. telemetry module."
        ),
    ),
    (
        "EMAIL 2 — DISCOVERY PRESERVATION & PRODUCTION CUTOFF",
        (
            "From: litigation@firm.example.com\n"
            "To: ops@northstar-logistics.example.com\n"
            "Subject: Re: Invoice Dispute — Discovery Cutoff August 15, 2026\n\n"
            "Please preserve all correspondence with Beacon Freight Systems Inc. and Jordan "
            "Vance. Fact discovery production responses are due by August 15, 2026."
        ),
    ),
]


def _render_sections_bytes(sections: list[tuple[str, str]]) -> bytes:
    parts = [f"{heading}\n{body}" for heading, body in sections]
    return ("\n\n".join(parts) + "\n").encode("utf-8")


def _build_unified_redline(section: str, original: str, proposed: str) -> str:
    return "\n".join(
        difflib.unified_diff(
            original.splitlines(),
            proposed.splitlines(),
            fromfile=f"counterparty ({section})",
            tofile=f"playbook_fallback ({section})",
            lineterm="",
        )
    )


async def _ensure_document_with_chunks(
    session: AsyncSession,
    embeddings: EmbeddingService,
    *,
    doc_id: uuid.UUID,
    matter_id: uuid.UUID,
    filename: str,
    content_type: str,
    document_type: str,
    sections: list[tuple[str, str]],
    privilege_status: str = "none",
    privilege_reason: str | None = None,
    legal_hold_active: bool = False,
    metadata_json: dict[str, Any] | None = None,
    storage: StorageBackend | None = None,
) -> tuple[Document, bool, int]:
    """Idempotently persist a Document and its deterministic DocumentChunk rows."""
    existing = await session.get(Document, doc_id)
    if existing is not None:
        return existing, False, 0

    raw_bytes = _render_sections_bytes(sections)
    sha256_hex = hashlib.sha256(raw_bytes).hexdigest()
    storage_key = f"matters/{matter_id}/documents/{doc_id}/{filename}"
    storage_backend = storage.backend_name if storage is not None else "local"
    if storage is not None:
        storage_key = await storage.put_bytes(storage_key, raw_bytes, content_type=content_type)

    word_count = sum(len(body.split()) + len(heading.split()) for heading, body in sections)
    doc = Document(
        id=doc_id,
        matter_id=matter_id,
        filename=filename,
        content_type=content_type,
        document_type=document_type,
        storage_backend=storage_backend,
        storage_key=storage_key,
        sha256_hash=sha256_hex,
        file_size_bytes=len(raw_bytes),
        ingestion_status="indexed",
        page_count=max(1, (len(sections) + 1) // 2),
        word_count=word_count,
        chunk_count=len(sections),
        privilege_status=privilege_status,
        privilege_reason=privilege_reason,
        legal_hold_active=legal_hold_active,
        metadata_json={"demo_seed": True, **(metadata_json or {})},
    )
    session.add(doc)
    await session.flush()

    vectors = await embeddings.embed_batch([body for _, body in sections])
    cursor = 0
    chunks_created = 0
    for idx, ((heading, body), vector) in enumerate(zip(sections, vectors, strict=True)):
        full_segment = f"{heading}\n{body}"
        char_start = cursor
        char_end = cursor + len(full_segment)
        cursor = char_end + 2
        chunk = DocumentChunk(
            id=demo_uuid(f"chunk:{doc_id}:{idx}"),
            document_id=doc.id,
            matter_id=matter_id,
            chunk_index=idx,
            content=body,
            page_number=(idx // 2) + 1,
            paragraph_index=idx,
            section_heading=heading,
            char_start=char_start,
            char_end=char_end,
            token_count=len(body.split()),
            embedding=vector,
            metadata_json={"demo_seed": True, "section": heading},
        )
        session.add(chunk)
        chunks_created += 1

    await session.flush()
    return doc, True, chunks_created


async def _ensure_finding(
    session: AsyncSession,
    *,
    finding_id: uuid.UUID,
    matter_id: uuid.UUID,
    document_id: uuid.UUID | None,
    review_task_id: uuid.UUID | None,
    finding_type: str,
    category: str,
    title: str,
    summary: str,
    severity: str,
    confidence: float,
    grounding_score: float,
    requires_escalation: bool,
    escalation_reason: str | None = None,
    recommended_action: str | None = None,
    citations_json: list[dict[str, Any]] | None = None,
    metadata_json: dict[str, Any] | None = None,
    review_status: str = "pending_review",
    reviewer_name: str | None = None,
    reviewer_notes: str | None = None,
    reviewed_at: datetime | None = None,
) -> tuple[ExtractedFinding, bool]:
    existing = await session.get(ExtractedFinding, finding_id)
    if existing is not None:
        return existing, False

    finding = ExtractedFinding(
        id=finding_id,
        matter_id=matter_id,
        document_id=document_id,
        review_task_id=review_task_id,
        finding_type=finding_type,
        category=category,
        title=title,
        summary=summary,
        severity=severity,
        confidence=confidence,
        grounding_score=grounding_score,
        requires_escalation=requires_escalation,
        escalation_reason=escalation_reason,
        recommended_action=recommended_action,
        citations_json=citations_json or [],
        metadata_json={"demo_seed": True, **(metadata_json or {})},
        review_status=review_status,
        reviewer_name=reviewer_name,
        reviewer_notes=reviewer_notes,
        reviewed_at=reviewed_at,
    )
    session.add(finding)
    await session.flush()
    return finding, True


async def seed_demo_data(
    session: AsyncSession,
    settings: Settings | None = None,
    *,
    storage: StorageBackend | None = None,
) -> DemoSeedSummary:
    """Idempotently seed a rich, deterministic enterprise legal-ops demo dataset.

    Safe to run multiple times against the same SQLite (in-memory or file) or
    PostgreSQL database without creating duplicate records or corrupting
    existing SHA-256 audit hash chains.
    """
    cfg = settings or get_settings()
    demo_user_cfg = cfg.model_copy(update={"auth_auto_seed_demo_users": True})

    org = await ensure_default_organization(session, demo_user_cfg)
    await ensure_default_playbook(session)
    demo_users = await ensure_demo_users(session, demo_user_cfg, default_org=org)
    users_by_role: dict[str, User] = {u.role: u for u in demo_users}
    partner = users_by_role["partner"]
    associate = users_by_role["associate"]
    paralegal = users_by_role["paralegal"]
    partner_actor = f"{partner.full_name} <{partner.email}> [{partner.role}]"

    embed_cfg = cfg.model_copy(update={"embedding_provider": "deterministic"})
    embeddings = EmbeddingService(embed_cfg)

    matters_created = 0
    memberships_created = 0
    documents_created = 0
    chunks_created = 0
    review_tasks_created = 0
    findings_created = 0
    redline_diffs_created = 0
    conflict_parties_created = 0
    ethical_walls_created = 0
    obligations_created = 0
    audit_logs_created = 0

    # ------------------------------------------------------------------
    # 1. Seed 3 Realistic Legal Matters (with cross-matter conflict overlap)
    # ------------------------------------------------------------------
    matter_specs: list[dict[str, Any]] = [
        {
            "key": "matter:meridian-apex-msa",
            "matter_number": "DEMO-2026-001",
            "title": "Meridian v. Apex Cloud — Enterprise MSA & Liability Cap Negotiation",
            "client_name": "Meridian Legal Group LLP",
            "practice_area": "Commercial Contracts",
            "jurisdiction": "Delaware",
            "description": (
                "Negotiation and risk redline review of Apex Cloud Corp. Master Services "
                "Agreement, including liability super-cap, IP ownership, and auto-renewal."
            ),
            "legal_hold_active": False,
            "legal_hold_reason": None,
            "metadata_json": {
                "demo_seed": True,
                "conflict_parties": [
                    "Apex Cloud Corp.",
                    "Jordan Vance",
                    "Stratos Sub-Processors LLC",
                ],
            },
        },
        {
            "key": "matter:helios-series-c-ip",
            "matter_number": "DEMO-2026-002",
            "title": "Helios BioTech — Series C Acquisition & IP Diligence",
            "client_name": "Helios BioTech Inc.",
            "practice_area": "M&A / IP Diligence",
            "jurisdiction": "New York",
            "description": (
                "Privileged IP chain-of-title diligence and regulatory clearance under active "
                "litigation hold; adverse party Vanguard Genomics Partners screened via wall."
            ),
            "legal_hold_active": True,
            "legal_hold_reason": "Active Series C regulatory & patent preservation hold.",
            "metadata_json": {
                "demo_seed": True,
                "conflict_parties": [
                    "Vanguard Genomics Partners",
                    "Apex Cloud Corp.",
                ],
            },
        },
        {
            "key": "matter:northstar-billing-dispute",
            "matter_number": "DEMO-2026-003",
            "title": "Northstar Logistics — Mutual NDA & Vendor Billing Dispute",
            "client_name": "Northstar Logistics LLC",
            "practice_area": "Commercial Litigation",
            "jurisdiction": "California",
            "description": (
                "Pre-litigation invoice dispute ($185k vs $240k Order Form discrepancy) and "
                "discovery synthesis involving Beacon Freight Systems Inc. and Apex Cloud Corp."
            ),
            "legal_hold_active": False,
            "legal_hold_reason": None,
            "metadata_json": {
                "demo_seed": True,
                "conflict_parties": [
                    "Beacon Freight Systems Inc.",
                    "Apex Cloud Corp.",
                    "Jordan Vance",
                ],
            },
        },
    ]

    matters_by_number: dict[str, Matter] = {}
    newly_created_matters: set[str] = set()
    for spec in matter_specs:
        existing_matter = (
            await session.execute(
                select(Matter).where(Matter.matter_number == spec["matter_number"])
            )
        ).scalar_one_or_none()
        if existing_matter is not None:
            matters_by_number[spec["matter_number"]] = existing_matter
            continue

        m = Matter(
            id=demo_uuid(spec["key"]),
            organization_id=org.id,
            matter_number=spec["matter_number"],
            title=spec["title"],
            client_name=spec["client_name"],
            practice_area=spec["practice_area"],
            jurisdiction=spec["jurisdiction"],
            description=spec["description"],
            status="active",
            legal_hold_active=spec["legal_hold_active"],
            legal_hold_reason=spec["legal_hold_reason"],
            legal_hold_set_at=(
                datetime(2026, 2, 10, 14, 0, tzinfo=UTC) if spec["legal_hold_active"] else None
            ),
            legal_hold_set_by=partner_actor if spec["legal_hold_active"] else None,
            metadata_json=spec["metadata_json"],
        )
        session.add(m)
        await session.flush()
        matters_by_number[spec["matter_number"]] = m
        newly_created_matters.add(spec["matter_number"])
        matters_created += 1

        await record_audit_log(
            session,
            matter_id=m.id,
            action="matter_created",
            actor_type="human",
            actor_id=partner_actor,
            new_state="active",
            notes=f"Seeded demo matter {m.matter_number}: {m.title}",
        )
        audit_logs_created += 1

        if m.legal_hold_active:
            await record_audit_log(
                session,
                matter_id=m.id,
                action="legal_hold_enabled",
                actor_type="human",
                actor_id=partner_actor,
                previous_state="hold_inactive",
                new_state="hold_active",
                notes=m.legal_hold_reason,
            )
            audit_logs_created += 1

    m1 = matters_by_number["DEMO-2026-001"]
    m2 = matters_by_number["DEMO-2026-002"]
    m3 = matters_by_number["DEMO-2026-003"]

    # ------------------------------------------------------------------
    # 2. Seed Matter Memberships
    # ------------------------------------------------------------------
    membership_specs: list[tuple[Matter, User, str]] = [
        (m1, partner, "owner"),
        (m1, associate, "editor"),
        (m1, paralegal, "editor"),
        (m2, partner, "owner"),
        (m2, paralegal, "viewer"),
        (m3, partner, "owner"),
        (m3, associate, "editor"),
    ]
    for matter, user, access_level in membership_specs:
        existing_mem = (
            await session.execute(
                select(MatterMembership).where(
                    MatterMembership.matter_id == matter.id,
                    MatterMembership.user_id == user.id,
                )
            )
        ).scalar_one_or_none()
        if existing_mem is None:
            session.add(
                MatterMembership(
                    id=demo_uuid(f"membership:{matter.matter_number}:{user.email}"),
                    matter_id=matter.id,
                    user_id=user.id,
                    access_level=access_level,
                    added_by_id=partner.id,
                )
            )
            memberships_created += 1
    await session.flush()

    # ------------------------------------------------------------------
    # 3. Seed Contracts, Revised Redline Drafts & Discovery Emails
    # ------------------------------------------------------------------
    doc_v1, created_v1, chunks_v1 = await _ensure_document_with_chunks(
        session,
        embeddings,
        doc_id=demo_uuid("doc:m1:apex_cloud_msa_v1_baseline.txt"),
        matter_id=m1.id,
        filename="apex_cloud_msa_v1_baseline.txt",
        content_type="text/plain",
        document_type="contract",
        sections=_MSA_V1_SECTIONS,
        metadata_json={"version": "v1", "role": "baseline_draft"},
        storage=storage,
    )
    doc_v2, created_v2, chunks_v2 = await _ensure_document_with_chunks(
        session,
        embeddings,
        doc_id=demo_uuid("doc:m1:apex_cloud_msa_v2_vendor_redline.txt"),
        matter_id=m1.id,
        filename="apex_cloud_msa_v2_vendor_redline.txt",
        content_type="text/plain",
        document_type="contract",
        sections=_MSA_V2_SECTIONS,
        metadata_json={"version": "v2", "role": "vendor_redline"},
        storage=storage,
    )
    doc_helios, created_helios, chunks_helios = await _ensure_document_with_chunks(
        session,
        embeddings,
        doc_id=demo_uuid("doc:m2:helios_ip_assignment_schedule.txt"),
        matter_id=m2.id,
        filename="helios_ip_assignment_schedule.txt",
        content_type="text/plain",
        document_type="memo",
        sections=_HELIOS_IP_SECTIONS,
        privilege_status="attorney_client",
        privilege_reason="Contains ATTORNEY-CLIENT privileged diligence advice.",
        legal_hold_active=True,
        metadata_json={"diligence_phase": "Series C"},
        storage=storage,
    )
    doc_northstar, created_northstar, chunks_northstar = await _ensure_document_with_chunks(
        session,
        embeddings,
        doc_id=demo_uuid("doc:m3:northstar_billing_dispute_emails.eml"),
        matter_id=m3.id,
        filename="northstar_billing_dispute_emails.eml",
        content_type="message/rfc822",
        document_type="email",
        sections=_NORTHSTAR_EMAIL_SECTIONS,
        metadata_json={"thread_count": 2},
        storage=storage,
    )

    for doc, was_created, c_count in (
        (doc_v1, created_v1, chunks_v1),
        (doc_v2, created_v2, chunks_v2),
        (doc_helios, created_helios, chunks_helios),
        (doc_northstar, created_northstar, chunks_northstar),
    ):
        if was_created:
            documents_created += 1
            chunks_created += c_count
            await record_audit_log(
                session,
                matter_id=doc.matter_id,
                document_id=doc.id,
                action="document_indexed",
                actor_type="worker",
                actor_id="demo_seed_pipeline",
                previous_state="pending",
                new_state="indexed",
                notes=(
                    f"Seeded & indexed {doc.filename} ({doc.chunk_count} chunks, "
                    f"sha256={doc.sha256_hash[:16]}...)."
                ),
            )
            audit_logs_created += 1

    # ------------------------------------------------------------------
    # 4. Seed Contract Review Task, Clause Findings & Redline Diffs
    # ------------------------------------------------------------------
    contract_task_id = demo_uuid("task:m1:contract_review")
    contract_task = await session.get(ReviewTask, contract_task_id)
    if contract_task is None:
        contract_task = ReviewTask(
            id=contract_task_id,
            matter_id=m1.id,
            document_id=doc_v2.id,
            task_type="contract_review",
            status="completed",
            requested_provider="mock",
            resolved_provider="mock",
            resolved_model="mock-legal-deterministic-v1",
            input_params_json={"document_id": str(doc_v2.id), "playbook": "default"},
            result_json={"findings_count": 4, "high_severity_count": 3},
            started_at=datetime(2026, 2, 12, 10, 0, tzinfo=UTC),
            completed_at=datetime(2026, 2, 12, 10, 0, 4, tzinfo=UTC),
        )
        session.add(contract_task)
        await session.flush()
        review_tasks_created += 1

    clause_finding_specs: list[dict[str, Any]] = [
        {
            "key": "finding:m1:liability_cap",
            "finding_type": "risk_flag",
            "category": "limitation_of_liability",
            "title": "Liability Cap Reduced to 1 Month of Fees ($20,000) Without Carve-Outs",
            "summary": (
                "Vendor's v2 redline slashes aggregate liability from $240,000 (12 months) "
                "to $20,000 (1 month) and removes carve-outs for gross negligence and breach "
                "of confidentiality."
            ),
            "severity": "high",
            "confidence": 0.96,
            "grounding_score": 0.98,
            "requires_escalation": True,
            "escalation_reason": "Material financial exposure below firm playbook 12-month floor.",
            "recommended_action": "Restore 12-month fees ($240,000) cap with standard carve-outs.",
            "original_quote": _MSA_V2_SECTIONS[3][1],
            "proposed_redline": _MSA_V1_SECTIONS[3][1],
            "section": _MSA_V2_SECTIONS[3][0],
            "review_status": "approved",
            "reviewer_name": partner_actor,
            "reviewer_notes": "Partner approved redline restoration to 12-month super-cap.",
            "reviewed_at": datetime(2026, 2, 13, 15, 30, tzinfo=UTC),
        },
        {
            "key": "finding:m1:one_sided_indemnity",
            "finding_type": "risk_flag",
            "category": "indemnification",
            "title": "Uncapped One-Sided Client Indemnification & Removed Vendor IP Indemnity",
            "summary": (
                "Section 6 removes mutual indemnification and imposes uncapped indemnity "
                "obligations solely on Client while disclaiming Vendor IP infringement defense."
            ),
            "severity": "high",
            "confidence": 0.94,
            "grounding_score": 0.96,
            "requires_escalation": True,
            "escalation_reason": "Uncapped one-sided indemnity violates firm commercial playbook.",
            "recommended_action": "Reinsert mutual indemnification with Vendor IP defense.",
            "original_quote": _MSA_V2_SECTIONS[2][1],
            "proposed_redline": _MSA_V1_SECTIONS[2][1],
            "section": _MSA_V2_SECTIONS[2][0],
            "review_status": "pending_review",
            "reviewer_name": None,
            "reviewer_notes": None,
            "reviewed_at": None,
        },
        {
            "key": "finding:m1:ip_assignment_overreach",
            "finding_type": "clause",
            "category": "intellectual_property",
            "title": "Broad IP Assignment Captures Client Background Templates",
            "summary": (
                "Section 4 assigns Client workflows and templates to Vendor without a "
                "pre-existing IP carve-out."
            ),
            "severity": "high",
            "confidence": 0.93,
            "grounding_score": 0.95,
            "requires_escalation": True,
            "escalation_reason": "Risk of losing proprietary legal workflow templates.",
            "recommended_action": "Limit license strictly to processing Client Content.",
            "original_quote": _MSA_V2_SECTIONS[1][1],
            "proposed_redline": _MSA_V1_SECTIONS[1][1],
            "section": _MSA_V2_SECTIONS[1][0],
            "review_status": "pending_review",
            "reviewer_name": None,
            "reviewer_notes": None,
            "reviewed_at": None,
        },
        {
            "key": "finding:m1:auto_renewal_notice",
            "finding_type": "risk_flag",
            "category": "renewal_notice",
            "title": "24-Month Auto-Renewal with 90-Day Notice Lock-In & 10-Day Cure Period",
            "summary": (
                "Section 8 extends initial term to 24 months with automatic renewal requiring "
                "90 days' prior notice and cuts Client's breach cure window from 30 to 10 days."
            ),
            "severity": "medium",
            "confidence": 0.91,
            "grounding_score": 0.94,
            "requires_escalation": False,
            "escalation_reason": None,
            "recommended_action": "Restore 30-day cure period and opt-in annual renewal.",
            "original_quote": _MSA_V2_SECTIONS[4][1],
            "proposed_redline": _MSA_V1_SECTIONS[4][1],
            "section": _MSA_V2_SECTIONS[4][0],
            "review_status": "pending_review",
            "reviewer_name": None,
            "reviewer_notes": None,
            "reviewed_at": None,
        },
    ]

    for spec in clause_finding_specs:
        unified_diff = _build_unified_redline(
            spec["section"], spec["original_quote"], spec["proposed_redline"]
        )
        finding, created = await _ensure_finding(
            session,
            finding_id=demo_uuid(spec["key"]),
            matter_id=m1.id,
            document_id=doc_v2.id,
            review_task_id=contract_task.id,
            finding_type=spec["finding_type"],
            category=spec["category"],
            title=spec["title"],
            summary=spec["summary"],
            severity=spec["severity"],
            confidence=spec["confidence"],
            grounding_score=spec["grounding_score"],
            requires_escalation=spec["requires_escalation"],
            escalation_reason=spec["escalation_reason"],
            recommended_action=spec["recommended_action"],
            citations_json=[
                {
                    "document_id": str(doc_v2.id),
                    "document_filename": doc_v2.filename,
                    "section_heading": spec["section"],
                    "quote": spec["original_quote"],
                }
            ],
            metadata_json={
                "proposed_redline": spec["proposed_redline"],
                "redline_diff": unified_diff,
                "base_document_id": str(doc_v1.id),
                "revised_document_id": str(doc_v2.id),
            },
            review_status=spec["review_status"],
            reviewer_name=spec["reviewer_name"],
            reviewer_notes=spec["reviewer_notes"],
            reviewed_at=spec["reviewed_at"],
        )
        if created:
            findings_created += 1
            if spec["review_status"] == "approved":
                await record_audit_log(
                    session,
                    matter_id=m1.id,
                    document_id=doc_v2.id,
                    review_task_id=contract_task.id,
                    finding_id=finding.id,
                    action="finding_reviewed",
                    actor_type="human",
                    actor_id=partner_actor,
                    previous_state="pending_review",
                    new_state="approved",
                    notes=spec["reviewer_notes"],
                )
                audit_logs_created += 1

    # Generate & persist real v1->v2 redline comparison task + redline_diff finding (idempotent)
    comparison_task_id = demo_uuid("task:m1:redline_comparison_v1_v2")
    comparison_task = await session.get(ReviewTask, comparison_task_id)
    if comparison_task is None:
        comparison_result = await compare_matter_documents(
            session,
            matter_id=m1.id,
            base_document_id=doc_v1.id,
            revised_document_id=doc_v2.id,
            actor_id=partner_actor,
        )
        # compare_matter_documents appends 1 document_comparison audit log entry
        audit_logs_created += 1
        comparison_task = ReviewTask(
            id=comparison_task_id,
            matter_id=m1.id,
            document_id=doc_v2.id,
            task_type="document_comparison",
            status="completed",
            resolved_provider="deterministic",
            resolved_model="clause-diff-v1",
            input_params_json={
                "base_document_id": str(doc_v1.id),
                "revised_document_id": str(doc_v2.id),
            },
            result_json=comparison_result.model_dump(mode="json"),
            started_at=datetime(2026, 2, 12, 10, 5, tzinfo=UTC),
            completed_at=datetime(2026, 2, 12, 10, 5, 1, tzinfo=UTC),
        )
        session.add(comparison_task)
        await session.flush()
        review_tasks_created += 1

        _, diff_created = await _ensure_finding(
            session,
            finding_id=demo_uuid("finding:m1:redline_diff_summary"),
            matter_id=m1.id,
            document_id=doc_v2.id,
            review_task_id=comparison_task.id,
            finding_type="redline_diff",
            category="version_comparison",
            title=(
                f"Redline Diff Summary: {doc_v1.filename} -> {doc_v2.filename} "
                f"({len(comparison_result.risk_regressions)} Risk Regressions)"
            ),
            summary=comparison_result.summary_markdown,
            severity="high",
            confidence=1.0,
            grounding_score=1.0,
            requires_escalation=True,
            escalation_reason="Multiple high-risk contractual regressions detected in v2 redline.",
            recommended_action="Reject counterparty risk regressions and revert to v1 baseline.",
            citations_json=[
                {
                    "document_id": str(doc_v2.id),
                    "document_filename": doc_v2.filename,
                    "section_heading": "SECTION 7. LIMITATION OF LIABILITY",
                    "quote": _MSA_V2_SECTIONS[3][1],
                }
            ],
            metadata_json={
                "base_document_id": str(doc_v1.id),
                "revised_document_id": str(doc_v2.id),
                "modified_count": comparison_result.modified_count,
                "risk_regressions_count": len(comparison_result.risk_regressions),
                "hunks": [h.model_dump(mode="json") for h in comparison_result.hunks],
            },
            review_status="pending_review",
        )
        if diff_created:
            findings_created += 1
            redline_diffs_created += 1

    # ------------------------------------------------------------------
    # 5. Seed Conflict-Check Party Entity Findings (used by run_conflict_check)
    # ------------------------------------------------------------------
    conflict_party_specs: list[tuple[str, Matter, Document, str, str]] = [
        (
            "entity:m1:apex_cloud",
            m1,
            doc_v2,
            "Apex Cloud Corp.",
            "Counterparty software vendor in Meridian Enterprise MSA negotiation.",
        ),
        (
            "entity:m1:stratos_subprocessors",
            m1,
            doc_v2,
            "Stratos Sub-Processors LLC",
            "Third-party cloud sub-processor named in Apex Cloud MSA Section 1.",
        ),
        (
            "entity:m2:vanguard_genomics",
            m2,
            doc_helios,
            "Vanguard Genomics Partners",
            "Adverse bidder asserting overlapping CRISPR assay IP claims against Helios BioTech.",
        ),
        (
            "entity:m2:apex_cloud",
            m2,
            doc_helios,
            "Apex Cloud Corp.",
            "Shared cloud hosting infrastructure vendor referenced in Series C diligence.",
        ),
        (
            "entity:m3:beacon_freight",
            m3,
            doc_northstar,
            "Beacon Freight Systems Inc.",
            "Adverse billing vendor in Northstar Logistics $55,000 invoice dispute.",
        ),
    ]
    for key, matter, doc, party_name, party_summary in conflict_party_specs:
        _, created = await _ensure_finding(
            session,
            finding_id=demo_uuid(key),
            matter_id=matter.id,
            document_id=doc.id,
            review_task_id=None,
            finding_type="entity",
            category="conflict_party",
            title=party_name,
            summary=party_summary,
            severity="medium",
            confidence=0.99,
            grounding_score=1.0,
            requires_escalation=False,
            citations_json=[
                {
                    "document_id": str(doc.id),
                    "document_filename": doc.filename,
                    "quote": party_name,
                }
            ],
            metadata_json={"party_role": "counterparty", "conflict_screenable": True},
            review_status="approved",
            reviewer_name=partner_actor,
            reviewed_at=datetime(2026, 2, 11, 9, 0, tzinfo=UTC),
        )
        if created:
            findings_created += 1
            conflict_parties_created += 1

    # ------------------------------------------------------------------
    # 6. Seed Ethical Walls (Information Barriers)
    # ------------------------------------------------------------------
    wall_specs: list[tuple[Matter, User, str]] = [
        (
            m2,
            associate,
            (
                "Conflict screen: Associate previously represented adverse bidder "
                "Vanguard Genomics Partners in patent licensing negotiations."
            ),
        ),
        (
            m3,
            paralegal,
            (
                "Conflict screen: Paralegal previously worked in legal ops at adverse "
                "vendor Beacon Freight Systems Inc."
            ),
        ),
    ]
    for matter, walled_user, reason in wall_specs:
        existing_wall = (
            await session.execute(
                select(EthicalWall).where(
                    EthicalWall.matter_id == matter.id,
                    EthicalWall.user_id == walled_user.id,
                )
            )
        ).scalar_one_or_none()
        if existing_wall is None:
            session.add(
                EthicalWall(
                    id=demo_uuid(f"wall:{matter.matter_number}:{walled_user.email}"),
                    organization_id=org.id,
                    matter_id=matter.id,
                    user_id=walled_user.id,
                    reason=reason,
                    created_by_id=partner.id,
                    is_active=True,
                )
            )
            await session.flush()
            ethical_walls_created += 1
            await record_audit_log(
                session,
                matter_id=matter.id,
                action="ethical_wall_created",
                actor_type="human",
                actor_id=partner_actor,
                new_state="walled",
                notes=f"Established ethical wall for {walled_user.email}: {reason}",
            )
            audit_logs_created += 1

    # ------------------------------------------------------------------
    # 7. Seed Contractual Obligations & Legal Deadlines
    # ------------------------------------------------------------------
    obligation_specs: list[dict[str, Any]] = [
        {
            "key": "ob:m1:renewal_notice",
            "matter": m1,
            "document": doc_v2,
            "title": "Apex Cloud MSA — 90-Day Non-Renewal Notice Cutoff",
            "category": "renewal_notice",
            "due_date": datetime(2026, 6, 30, 17, 0, tzinfo=UTC),
            "notice_window_days": 90,
            "owner_name": partner.full_name,
            "status": "open",
            "source_quote": _MSA_V2_SECTIONS[4][1],
            "notes": "Must deliver written non-renewal notice if 24-month auto-renewal remains.",
        },
        {
            "key": "ob:m1:cure_period",
            "matter": m1,
            "document": doc_v2,
            "title": "Apex Cloud MSA — Breach Cure Period Monitoring (10 Days)",
            "category": "cure_period",
            "due_date": datetime(2026, 5, 15, 17, 0, tzinfo=UTC),
            "notice_window_days": 10,
            "owner_name": associate.full_name,
            "status": "open",
            "source_quote": "Client receives only 10 days to cure any alleged breach.",
            "notes": "Track shortened cure window until v1 30-day fallback is restored.",
        },
        {
            "key": "ob:m2:hsr_filing",
            "matter": m2,
            "document": doc_helios,
            "title": "Helios BioTech Series C — HSR Antitrust & IP Schedule Filing",
            "category": "filing_deadline",
            "due_date": datetime(2026, 7, 15, 21, 0, tzinfo=UTC),
            "notice_window_days": 30,
            "owner_name": partner.full_name,
            "status": "open",
            "source_quote": (
                "Closing disclosure schedules and HSR antitrust filings are due on July 15, 2026."
            ),
            "notes": "Coordinate privileged patent chain-of-title verification prior to filing.",
        },
        {
            "key": "ob:m3:discovery_cutoff",
            "matter": m3,
            "document": doc_northstar,
            "title": "Northstar Billing Dispute — Fact Discovery Production Cutoff",
            "category": "compliance",
            "due_date": datetime(2026, 8, 15, 23, 59, tzinfo=UTC),
            "notice_window_days": 14,
            "owner_name": associate.full_name,
            "status": "open",
            "source_quote": "Fact discovery production responses are due by August 15, 2026.",
            "notes": "Include Bates-stamped email thread and original Order Form pricing exhibit.",
        },
    ]

    for spec in obligation_specs:
        ob_id = demo_uuid(spec["key"])
        existing_ob = await session.get(MatterObligation, ob_id)
        if existing_ob is None:
            session.add(
                MatterObligation(
                    id=ob_id,
                    matter_id=spec["matter"].id,
                    document_id=spec["document"].id,
                    title=spec["title"],
                    category=spec["category"],
                    due_date=spec["due_date"],
                    notice_window_days=spec["notice_window_days"],
                    owner_name=spec["owner_name"],
                    status=spec["status"],
                    source_quote=spec["source_quote"],
                    notes=spec["notes"],
                )
            )
            obligations_created += 1

    await session.commit()

    # ------------------------------------------------------------------
    # 8. Verify SHA-256 Hash-Chained Audit Trails & Collect Counts
    # ------------------------------------------------------------------
    audit_chains_verified: dict[str, bool] = {}
    for matter_number, matter in matters_by_number.items():
        verification = await verify_matter_audit_chain(session, matter_id=matter.id)
        audit_chains_verified[matter_number] = bool(
            verification["verified"] and verification["total_entries"] > 0
        )

    demo_matter_ids = [m.id for m in matters_by_number.values()]

    async def _count(stmt: Any) -> int:
        val = (await session.execute(stmt)).scalar_one()
        return int(val or 0)

    return DemoSeedSummary(
        organization_slug=org.slug,
        users_total=await _count(select(func.count(User.id))),
        playbooks_total=await _count(select(func.count(Playbook.id))),
        matters_created=matters_created,
        matters_total=await _count(
            select(func.count(Matter.id)).where(Matter.id.in_(demo_matter_ids))
        ),
        memberships_created=memberships_created,
        memberships_total=await _count(
            select(func.count(MatterMembership.id)).where(
                MatterMembership.matter_id.in_(demo_matter_ids)
            )
        ),
        documents_created=documents_created,
        documents_total=await _count(
            select(func.count(Document.id)).where(Document.matter_id.in_(demo_matter_ids))
        ),
        chunks_created=chunks_created,
        chunks_total=await _count(
            select(func.count(DocumentChunk.id)).where(
                DocumentChunk.matter_id.in_(demo_matter_ids)
            )
        ),
        review_tasks_created=review_tasks_created,
        review_tasks_total=await _count(
            select(func.count(ReviewTask.id)).where(ReviewTask.matter_id.in_(demo_matter_ids))
        ),
        findings_created=findings_created,
        findings_total=await _count(
            select(func.count(ExtractedFinding.id)).where(
                ExtractedFinding.matter_id.in_(demo_matter_ids)
            )
        ),
        redline_diffs_created=redline_diffs_created,
        redline_diffs_total=await _count(
            select(func.count(ExtractedFinding.id)).where(
                ExtractedFinding.matter_id.in_(demo_matter_ids),
                ExtractedFinding.finding_type == "redline_diff",
            )
        ),
        conflict_parties_created=conflict_parties_created,
        conflict_parties_total=await _count(
            select(func.count(ExtractedFinding.id)).where(
                ExtractedFinding.matter_id.in_(demo_matter_ids),
                ExtractedFinding.finding_type == "entity",
            )
        ),
        ethical_walls_created=ethical_walls_created,
        ethical_walls_total=await _count(
            select(func.count(EthicalWall.id)).where(EthicalWall.matter_id.in_(demo_matter_ids))
        ),
        obligations_created=obligations_created,
        obligations_total=await _count(
            select(func.count(MatterObligation.id)).where(
                MatterObligation.matter_id.in_(demo_matter_ids)
            )
        ),
        audit_logs_created=audit_logs_created,
        audit_logs_total=await _count(
            select(func.count(AuditLog.id)).where(AuditLog.matter_id.in_(demo_matter_ids))
        ),
        audit_chains_verified=audit_chains_verified,
    )


async def _run_cli(
    *,
    database_url: str | None = None,
    should_init_db: bool = False,
) -> DemoSeedSummary:
    base_cfg = get_settings()
    cfg = (
        base_cfg.model_copy(update={"database_url": database_url})
        if database_url
        else base_cfg
    )
    try:
        if should_init_db:
            await init_db(cfg)
        factory = get_session_factory(cfg)
        async with factory() as session:
            return await seed_demo_data(session, cfg)
    finally:
        await dispose_engine()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Idempotently seed the AI Paralegal deterministic demo dataset."
    )
    parser.add_argument(
        "--database-url",
        default=None,
        help="Override DATABASE_URL (supports SQLite/in-memory or PostgreSQL asyncpg URLs).",
    )
    parser.add_argument(
        "--init-db",
        action="store_true",
        help="Initialize database tables via SQLAlchemy metadata before seeding.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="output_json",
        help="Emit the seed summary as formatted JSON.",
    )
    args = parser.parse_args(argv)
    summary = asyncio.run(
        _run_cli(database_url=args.database_url, should_init_db=args.init_db)
    )
    if args.output_json:
        print(json.dumps(summary.to_dict(), indent=2, sort_keys=True))
    else:
        print(
            f"Demo seed complete for org '{summary.organization_slug}': "
            f"{summary.matters_total} matters ({summary.matters_created} created), "
            f"{summary.documents_total} docs ({summary.documents_created} created), "
            f"{summary.findings_total} findings ({summary.findings_created} created), "
            f"{summary.ethical_walls_total} ethical walls, "
            f"{summary.obligations_total} obligations, "
            f"{summary.audit_logs_total} SHA-256 audit entries "
            f"(all chains verified: {all(summary.audit_chains_verified.values())})."
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
