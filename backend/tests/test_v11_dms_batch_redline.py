import io
import json
import zipfile
from pathlib import Path

import pytest
from httpx import AsyncClient

from tests.conftest import register_and_login


async def test_sharepoint_s3_readonly_dms_and_batch_redline_zip(
    async_client: AsyncClient,
    raw_client: AsyncClient,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sp_dir = tmp_path / "sharepoint_docs"
    s3_dir = tmp_path / "s3_docs"
    sp_dir.mkdir()
    s3_dir.mkdir()
    (sp_dir / "vendor_msa.txt").write_text(
        "MASTER SERVICES AGREEMENT\nSection 9 Liability cap is $50,000.\n",
        encoding="utf-8",
    )
    (s3_dir / "nda_mutual.txt").write_text(
        "MUTUAL NON-DISCLOSURE AGREEMENT\nTerm: 3 years from Effective Date.\n",
        encoding="utf-8",
    )

    monkeypatch.setenv("SHAREPOINT_LOCAL_FIXTURE_DIR", str(sp_dir))
    monkeypatch.setenv("S3_LOCAL_FIXTURE_DIR", str(s3_dir))

    provs = await async_client.get("/api/v1/integrations/dms/providers")
    assert provs.status_code == 200
    prov_map = {p["provider"]: p["configured"] for p in provs.json()}
    assert prov_map["sharepoint"] is True
    assert prov_map["s3"] is True

    sp_files = await async_client.get("/api/v1/integrations/dms/sharepoint/files")
    assert sp_files.status_code == 200
    assert sp_files.json()[0]["name"] == "vendor_msa.txt"

    s3_files = await async_client.get("/api/v1/integrations/dms/s3/files")
    assert s3_files.status_code == 200
    assert s3_files.json()[0]["name"] == "nda_mutual.txt"

    m1 = await async_client.post(
        "/api/v1/matters",
        json={"title": "SharePoint Deal Matter", "client_name": "Acme Corp"},
    )
    assert m1.status_code == 201
    m1_id = m1.json()["id"]

    m2 = await async_client.post(
        "/api/v1/matters",
        json={"title": "S3 Vault Matter", "client_name": "Beacon Inc"},
    )
    assert m2.status_code == 201
    m2_id = m2.json()["id"]

    imp_sp = await async_client.post(
        f"/api/v1/matters/{m1_id}/integrations/dms/import",
        json={"provider": "sharepoint", "external_id": "vendor_msa.txt"},
    )
    assert imp_sp.status_code == 202
    assert imp_sp.json()["document"]["metadata_json"]["dms_source_provider"] == "sharepoint"

    imp_s3 = await async_client.post(
        f"/api/v1/matters/{m2_id}/integrations/dms/import",
        json={"provider": "s3", "external_id": "nda_mutual.txt"},
    )
    assert imp_s3.status_code == 202
    assert imp_s3.json()["document"]["metadata_json"]["dms_source_provider"] == "s3"

    # Non-attorney role (paralegal) is blocked with 403
    paralegal_token, _ = await register_and_login(
        raw_client,
        email="paralegal_batch@firm.example.com",
        full_name="Pat Paralegal",
        role="paralegal",
    )
    forbidden = await raw_client.post(
        "/api/v1/exports/redline-bundle.zip",
        headers={"Authorization": f"Bearer {paralegal_token}"},
        json={"matter_ids": [m1_id, m2_id], "attorney_signoff": True},
    )
    assert forbidden.status_code == 403

    # Missing attorney sign-off returns 409 Conflict
    unsigned = await async_client.post(
        "/api/v1/exports/redline-bundle.zip",
        json={"matter_ids": [m1_id, m2_id], "attorney_signoff": False},
    )
    assert unsigned.status_code == 409

    # Valid attorney sign-off returns ZIP archive containing .docx files + manifest.json
    bundle = await async_client.post(
        "/api/v1/exports/redline-bundle.zip",
        json={
            "matter_ids": [m1_id, m2_id],
            "attorney_signoff": True,
            "signoff_note": "Partner approved batch redlines for delivery",
            "require_approved_findings": True,
        },
    )
    assert bundle.status_code == 200
    assert bundle.headers["content-type"].startswith("application/zip")

    with zipfile.ZipFile(io.BytesIO(bundle.content), "r") as zf:
        names = set(zf.namelist())
        assert "manifest.json" in names
        assert len([n for n in names if n.endswith(".docx")]) == 2
        manifest = json.loads(zf.read("manifest.json").decode("utf-8"))
        assert manifest["signed_off_by"] == "partner@firm.example.com"
        assert len(manifest["documents"]) == 2
