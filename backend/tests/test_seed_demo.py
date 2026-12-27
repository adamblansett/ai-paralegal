import json
import subprocess
import sys
from pathlib import Path

import pytest
from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.api.deps import require_matter_access
from app.core.config import Settings
from app.db.base import Base
from app.db.session import create_async_engine_from_url
from app.models.document import Document
from app.models.finding import ExtractedFinding
from app.models.matter import Matter
from app.models.review_task import ReviewTask
from app.models.user import User
from app.scripts.seed_demo import demo_uuid, seed_demo_data
from app.services.audit import verify_matter_audit_chain
from app.services.conflicts import run_conflict_check
from app.storage.local import LocalStorageBackend


async def _create_in_memory_session() -> tuple[async_sessionmaker[AsyncSession], object]:
    import app.models  # noqa: F401, PLC0415

    engine = create_async_engine_from_url("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(
        bind=engine,
        class_=AsyncSession,
        expire_on_commit=False,
        autoflush=False,
    )
    return factory, engine


async def test_seed_demo_data_idempotent_in_memory_sqlite(tmp_path: Path) -> None:
    """Seeding into an in-memory SQLite DB creates expected entities and is strictly idempotent."""
    factory, engine = await _create_in_memory_session()
    settings = Settings(
        database_url="sqlite+aiosqlite:///:memory:",
        embedding_provider="deterministic",
        auth_auto_seed_demo_users=False,  # Seeder must still ensure demo users for walls/matters
    )
    storage = LocalStorageBackend(str(tmp_path / "seed_storage"))

    try:
        async with factory() as session:
            first = await seed_demo_data(session, settings, storage=storage)

        assert first.organization_slug == "default-firm"
        assert first.users_total == 4
        assert first.playbooks_total == 1
        assert first.matters_created == 3
        assert first.matters_total == 3
        assert first.memberships_created == 7
        assert first.memberships_total == 7
        assert first.documents_created == 4
        assert first.documents_total == 4
        assert first.chunks_created == 16
        assert first.chunks_total == 16
        assert first.review_tasks_created == 2
        assert first.review_tasks_total == 2
        assert first.findings_created == 10
        assert first.findings_total == 10
        assert first.redline_diffs_created == 1
        assert first.redline_diffs_total == 1
        assert first.conflict_parties_created == 5
        assert first.conflict_parties_total == 5
        assert first.ethical_walls_created == 2
        assert first.ethical_walls_total == 2
        assert first.obligations_created == 4
        assert first.obligations_total == 4
        assert first.audit_logs_created >= 10
        assert first.audit_logs_total == first.audit_logs_created
        assert first.audit_chains_verified == {
            "DEMO-2026-001": True,
            "DEMO-2026-002": True,
            "DEMO-2026-003": True,
        }

        # Second & third runs must be 100% idempotent with zero new rows
        async with factory() as session:
            second = await seed_demo_data(session, settings, storage=storage)
            third = await seed_demo_data(session, settings, storage=storage)

        for repeat in (second, third):
            assert repeat.matters_created == 0
            assert repeat.memberships_created == 0
            assert repeat.documents_created == 0
            assert repeat.chunks_created == 0
            assert repeat.review_tasks_created == 0
            assert repeat.findings_created == 0
            assert repeat.redline_diffs_created == 0
            assert repeat.conflict_parties_created == 0
            assert repeat.ethical_walls_created == 0
            assert repeat.obligations_created == 0
            assert repeat.audit_logs_created == 0

            assert repeat.matters_total == first.matters_total
            assert repeat.documents_total == first.documents_total
            assert repeat.chunks_total == first.chunks_total
            assert repeat.findings_total == first.findings_total
            assert repeat.redline_diffs_total == first.redline_diffs_total
            assert repeat.conflict_parties_total == first.conflict_parties_total
            assert repeat.ethical_walls_total == first.ethical_walls_total
            assert repeat.obligations_total == first.obligations_total
            assert repeat.audit_logs_total == first.audit_logs_total
            assert all(repeat.audit_chains_verified.values())
    finally:
        await engine.dispose()  # type: ignore[attr-defined]


async def test_seeded_demo_domain_behaviors_conflicts_walls_redlines_and_hashes() -> None:
    """Seeded records work with conflict screening, ethical walls, redline diffs, and SHA-256."""
    factory, engine = await _create_in_memory_session()
    settings = Settings(
        database_url="sqlite+aiosqlite:///:memory:",
        embedding_provider="deterministic",
    )

    try:
        async with factory() as session:
            await seed_demo_data(session, settings)

            # 1. Verify every seeded document has a valid 64-char SHA-256 digest
            docs = list((await session.execute(select(Document))).scalars().all())
            assert len(docs) == 4
            for doc in docs:
                assert len(doc.sha256_hash) == 64
                assert all(ch in "0123456789abcdef" for ch in doc.sha256_hash)

            # 2. Verify every seeded matter has an intact SHA-256 audit chain
            matters = list((await session.execute(select(Matter))).scalars().all())
            matter_by_num = {m.matter_number: m for m in matters}
            for m in matters:
                verification = await verify_matter_audit_chain(session, matter_id=m.id)
                assert verification["verified"] is True
                assert verification["total_entries"] >= 2
                assert verification["latest_hash"] is not None
                assert len(str(verification["latest_hash"])) == 64

            # 3. Verify real cross-matter conflict screening against seeded parties
            m1 = matter_by_num["DEMO-2026-001"]
            conflict_apex = await run_conflict_check(
                session,
                organization_id=m1.organization_id,
                client_name="New Prospective Client LLC",
                counterparties=["Apex Cloud Corp.", "Vanguard Genomics Partners"],
            )
            assert conflict_apex.has_conflicts is True
            assert conflict_apex.risk_level == "high"
            matched_numbers = {match.matter_number for match in conflict_apex.matches}
            assert "DEMO-2026-001" in matched_numbers
            assert "DEMO-2026-002" in matched_numbers
            matched_sources = {match.match_source for match in conflict_apex.matches}
            assert "discovered_entity" in matched_sources

            # 4. Verify ethical wall enforcement blocks walled users on Matter 2 and Matter 3
            associate = (
                await session.execute(
                    select(User).where(User.email == "associate@firm.example.com")
                )
            ).scalar_one()
            paralegal = (
                await session.execute(
                    select(User).where(User.email == "paralegal@firm.example.com")
                )
            ).scalar_one()
            partner = (
                await session.execute(
                    select(User).where(User.email == "partner@firm.example.com")
                )
            ).scalar_one()

            m2 = matter_by_num["DEMO-2026-002"]
            m3 = matter_by_num["DEMO-2026-003"]

            with pytest.raises(HTTPException) as wall_exc_m2:
                await require_matter_access(session, matter_id=m2.id, user=associate, write=False)
            assert wall_exc_m2.value.status_code == 403
            assert "ethical wall" in wall_exc_m2.value.detail.lower()

            with pytest.raises(HTTPException) as wall_exc_m3:
                await require_matter_access(session, matter_id=m3.id, user=paralegal, write=False)
            assert wall_exc_m3.value.status_code == 403
            assert "ethical wall" in wall_exc_m3.value.detail.lower()

            # Non-walled partner retains full access
            allowed = await require_matter_access(
                session, matter_id=m2.id, user=partner, write=True
            )
            assert allowed.id == m2.id

            # 5. Verify redline comparison task and redline_diff finding capture real regressions
            comp_task = await session.get(ReviewTask, demo_uuid("task:m1:redline_comparison_v1_v2"))
            assert comp_task is not None
            assert comp_task.status == "completed"
            regressions = comp_task.result_json.get("risk_regressions", [])
            reg_categories = {r["category"] for r in regressions}
            assert {
                "limitation_of_liability",
                "indemnification",
                "renewal_notice",
                "termination",
                "governing_law",
                "assignment",
            }.issubset(reg_categories)

            diff_finding = await session.get(
                ExtractedFinding, demo_uuid("finding:m1:redline_diff_summary")
            )
            assert diff_finding is not None
            assert diff_finding.finding_type == "redline_diff"
            assert diff_finding.metadata_json["risk_regressions_count"] >= 6
            assert len(diff_finding.metadata_json["hunks"]) >= 6
    finally:
        await engine.dispose()  # type: ignore[attr-defined]


def test_seed_demo_cli_idempotent_file_sqlite(tmp_path: Path) -> None:
    """Running scripts/seed_demo.py twice against a SQLite file succeeds and is idempotent."""
    repo_root = Path(__file__).resolve().parents[2]
    script_path = repo_root / "scripts" / "seed_demo.py"
    assert script_path.is_file()

    db_url = f"sqlite+aiosqlite:///{(tmp_path / 'cli_demo.db').as_posix()}"
    cmd = [sys.executable, str(script_path), "--database-url", db_url, "--init-db", "--json"]

    run1 = subprocess.run(cmd, capture_output=True, text=True, check=True)
    payload1 = json.loads(run1.stdout)
    assert payload1["matters_created"] == 3
    assert payload1["matters_total"] == 3
    assert payload1["documents_total"] == 4
    assert payload1["ethical_walls_total"] == 2
    assert payload1["obligations_total"] == 4
    assert all(payload1["audit_chains_verified"].values())

    run2 = subprocess.run(cmd, capture_output=True, text=True, check=True)
    payload2 = json.loads(run2.stdout)
    assert payload2["matters_created"] == 0
    assert payload2["documents_created"] == 0
    assert payload2["findings_created"] == 0
    assert payload2["audit_logs_created"] == 0
    assert payload2["audit_logs_total"] == payload1["audit_logs_total"]
    assert all(payload2["audit_chains_verified"].values())
