"""Comprehensive Enterprise DMS Connector Test Suite (SharePoint & Amazon S3).

Covers:
1. Read-only enforcement (no write/delete operations, GET-only HTTP, read-only S3 ops)
2. SSRF, private IP, IPv4-mapped IPv6, and cloud metadata host blocking (incl. redirects & nextLink)
3. Path traversal, encoded traversal, symlink escape, Graph ID injection & S3 prefix escape
4. Multi-page pagination (@odata.nextLink, S3 ContinuationToken) & extension/search/limit filtering
5. Transient retry/backoff (429/5xx/SlowDown/Timeout), non-retryable fail-fast, and DMSTimeoutError
6. SHA-256 content hashing, tamper verification, and persisted audit chain integrity
7. Multi-tenant organization isolation, ethical-wall conflict screens, and RBAC enforcement
"""

from __future__ import annotations

import hashlib
import io
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest
from httpx import AsyncClient
from sqlalchemy import select

from app.core.security import create_access_token, hash_password
from app.db.session import get_session_factory
from app.models.organization import Organization
from app.models.user import User
from app.services.integrations.dms import (
    DMSPathTraversalError,
    DMSReadOnlyViolationError,
    DMSSecurityError,
    DMSSSRFError,
    DMSTimeoutError,
    S3ReadOnlyConnector,
    SharePointConnector,
    compute_content_sha256,
    validate_dms_url,
)
from tests.conftest import register_and_login


class _FakeS3ClientError(Exception):
    """Minimal botocore-compatible client error carrying an AWS response dict."""

    def __init__(self, code: str, status_code: int = 500) -> None:
        super().__init__(f"S3 error {code} ({status_code})")
        self.response = {
            "Error": {"Code": code, "Message": code},
            "ResponseMetadata": {"HTTPStatusCode": status_code},
        }


class _InMemoryS3Stub:
    """In-memory S3 protocol stub recording invoked operations and simulating pagination/errors."""

    def __init__(
        self,
        objects: dict[str, tuple[bytes, str]],
        *,
        page_size: int = 2,
        list_failures: list[Exception] | None = None,
        get_failures: list[Exception] | None = None,
    ) -> None:
        self.objects = objects
        self.page_size = page_size
        self.list_failures = list(list_failures or [])
        self.get_failures = list(get_failures or [])
        self.invoked_ops: list[str] = []

    def list_objects_v2(
        self,
        *,
        Bucket: str,
        Prefix: str = "",
        MaxKeys: int = 50,
        ContinuationToken: str | None = None,
    ) -> dict[str, Any]:
        _ = (Bucket, MaxKeys)
        self.invoked_ops.append("list_objects_v2")
        if self.list_failures:
            raise self.list_failures.pop(0)

        matched_keys = sorted(k for k in self.objects if k.startswith(Prefix))
        start = int(ContinuationToken) if ContinuationToken is not None else 0
        end = start + self.page_size
        page_keys = matched_keys[start:end]
        is_truncated = end < len(matched_keys)
        now = datetime(2026, 2, 15, 12, 0, tzinfo=UTC)
        resp: dict[str, Any] = {
            "Contents": [
                {
                    "Key": key,
                    "Size": len(self.objects[key][0]),
                    "LastModified": now,
                }
                for key in page_keys
            ],
            "IsTruncated": is_truncated,
        }
        if is_truncated:
            resp["NextContinuationToken"] = str(end)
        return resp

    def get_object(self, *, Bucket: str, Key: str) -> dict[str, Any]:
        _ = Bucket
        self.invoked_ops.append("get_object")
        if self.get_failures:
            raise self.get_failures.pop(0)
        if Key not in self.objects:
            raise _FakeS3ClientError("NoSuchKey", 404)
        payload, content_type = self.objects[Key]
        return {"Body": io.BytesIO(payload), "ContentType": content_type}


# =====================================================================
# 1. Read-Only Enforcement
# =====================================================================


async def test_dms_connectors_enforce_strict_read_only_mode(tmp_path: Path) -> None:
    sp = SharePointConnector(fixture_dir=str(tmp_path))
    s3 = S3ReadOnlyConnector(fixture_dir=str(tmp_path))

    for conn in (sp, s3):
        assert conn.read_only is True
        conn.assert_read_only_http_method("GET")
        for forbidden_method in ("POST", "PUT", "PATCH", "DELETE"):
            with pytest.raises(DMSReadOnlyViolationError):
                conn.assert_read_only_http_method(forbidden_method)
        with pytest.raises(DMSReadOnlyViolationError):
            await conn.upload_file("doc.txt", b"data")
        with pytest.raises(DMSReadOnlyViolationError):
            await conn.delete_file("doc.txt")

    # S3 connector blocks any mutating boto3 operation at dispatch boundary
    s3_stub = _InMemoryS3Stub({"contracts/msa.txt": (b"MSA", "text/plain")})
    s3_live = S3ReadOnlyConnector(bucket="legal-vault", s3_client=s3_stub)
    for forbidden_s3_op in ("put_object", "delete_object", "delete_objects", "copy_object"):
        with pytest.raises(DMSReadOnlyViolationError):
            await s3_live._call_s3_readonly(forbidden_s3_op, Bucket="legal-vault", Key="a.txt")

    await s3_live.list_files()
    await s3_live.download_file("contracts/msa.txt")
    assert set(s3_stub.invoked_ops) == {"list_objects_v2", "get_object"}


# =====================================================================
# 2. SSRF / Private IP / Cloud Metadata Blocking
# =====================================================================


@pytest.mark.parametrize(
    "blocked_url",
    [
        "https://169.254.169.254/latest/meta-data/",
        "http://169.254.169.254/latest/meta-data/iam/security-credentials/",
        "https://169.254.170.2/v2/credentials",
        "https://metadata.google.internal/computeMetadata/v1/",
        "https://metadata.goog/computeMetadata/v1/",
        "https://100.100.100.200/latest/meta-data/",
        "https://127.0.0.1/v1.0/drives",
        "https://[::1]/v1.0/drives",
        "https://[::ffff:169.254.169.254]/latest/meta-data/",
        "https://[::ffff:127.0.0.1]/admin",
        "https://10.0.0.5/internal",
        "https://172.16.4.12/internal",
        "https://192.168.1.1/router",
        "https://localhost/v1.0",
        "https://api.corp.internal/secret",
        "https://printer.local/status",
        "http://graph.microsoft.com/v1.0/drives",
        "file:///etc/passwd",
        "ftp://files.example.com/secret.pdf",
        "gopher://127.0.0.1:6379/_INFO",
        "https://user:pass@graph.microsoft.com/v1.0",
    ],
)
def test_validate_dms_url_blocks_ssrf_private_ips_and_metadata_hosts(blocked_url: str) -> None:
    with pytest.raises(DMSSSRFError):
        validate_dms_url(blocked_url)


async def test_sharepoint_blocks_ssrf_base_url_nextlink_and_redirects() -> None:
    # 1. Blocked base_url
    sp_bad_base = SharePointConnector(
        access_token="tok",
        drive_id="drv-1",
        base_url="https://169.254.169.254/latest/meta-data",
    )
    with pytest.raises(DMSSSRFError):
        await sp_bad_base.list_files()

    # 2. Poisoned @odata.nextLink pointing to GCP metadata host
    def _poisoned_nextlink_handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "value": [
                    {
                        "id": "item-1",
                        "name": "msa.txt",
                        "size": 10,
                        "file": {"mimeType": "text/plain"},
                    }
                ],
                "@odata.nextLink": "https://metadata.google.internal/computeMetadata/v1/",
            },
        )

    sp_nextlink = SharePointConnector(
        access_token="tok",
        drive_id="drv-1",
        http_transport=httpx.MockTransport(_poisoned_nextlink_handler),
    )
    with pytest.raises(DMSSSRFError):
        await sp_nextlink.list_files()

    # 3. Poisoned 302 redirect on /content pointing to AWS IMDS metadata IP
    def _ssrf_redirect_handler(req: httpx.Request) -> httpx.Response:
        if req.url.path.endswith("/content"):
            return httpx.Response(
                302,
                headers={"Location": "https://169.254.169.254/latest/meta-data/"},
            )
        return httpx.Response(
            200,
            json={"id": "item-1", "name": "msa.txt", "file": {"mimeType": "text/plain"}},
        )

    sp_redirect = SharePointConnector(
        access_token="secret-bearer-token",
        drive_id="drv-1",
        http_transport=httpx.MockTransport(_ssrf_redirect_handler),
    )
    with pytest.raises(DMSSSRFError):
        await sp_redirect.download_file("item-1")

    # 4. Safe cross-origin HTTPS redirect succeeds AND strips Authorization Bearer header
    seen_requests: list[httpx.Request] = []

    def _safe_redirect_handler(req: httpx.Request) -> httpx.Response:
        seen_requests.append(req)
        assert req.method == "GET"
        if req.url.host == "graph.microsoft.com" and req.url.path.endswith("/content"):
            return httpx.Response(
                302,
                headers={"Location": "https://downloads.sharepoint-cdn.example.com/blob/item-1"},
            )
        if req.url.host == "downloads.sharepoint-cdn.example.com":
            assert "authorization" not in {k.lower() for k in req.headers}
            return httpx.Response(200, content=b"SAFE REDIRECT CONTENT")
        return httpx.Response(
            200,
            json={"id": "item-1", "name": "msa.txt", "file": {"mimeType": "text/plain"}},
        )

    sp_safe_redir = SharePointConnector(
        access_token="secret-bearer-token",
        drive_id="drv-1",
        http_transport=httpx.MockTransport(_safe_redirect_handler),
    )
    fname, ctype, payload = await sp_safe_redir.download_file("item-1")
    assert fname == "msa.txt"
    assert ctype == "text/plain"
    assert payload == b"SAFE REDIRECT CONTENT"
    assert len(seen_requests) == 3


async def test_s3_connector_blocks_ssrf_endpoint_url() -> None:
    for bad_endpoint in (
        "https://169.254.169.254",
        "https://10.1.2.3:9000",
        "http://127.0.0.1:9000",
        "https://metadata.google.internal",
    ):
        s3 = S3ReadOnlyConnector(bucket="legal-vault", endpoint_url=bad_endpoint)
        with pytest.raises(DMSSSRFError):
            await s3.list_files()
        with pytest.raises(DMSSSRFError):
            await s3.download_file("contracts/msa.txt")


# =====================================================================
# 3. Path Traversal, Symlink Escape & Prefix Containment
# =====================================================================


@pytest.mark.parametrize(
    "bad_path",
    [
        "../outside.txt",
        "../../etc/passwd",
        "subdir/../../outside.txt",
        "%2e%2e/outside.txt",
        "%252e%252e/outside.txt",
        "..\\outside.txt",
        "/etc/passwd",
        "C:\\Windows\\System32\\drivers\\etc\\hosts",
        "valid.txt\x00.pdf",
    ],
)
async def test_sharepoint_and_s3_fixture_reject_path_traversal(
    tmp_path: Path, bad_path: str
) -> None:
    vault = tmp_path / "vault"
    vault.mkdir()
    (tmp_path / "outside.txt").write_text("TOP SECRET OUTSIDE VAULT", encoding="utf-8")
    (vault / "allowed.txt").write_text("ALLOWED", encoding="utf-8")

    sp = SharePointConnector(fixture_dir=str(vault))
    s3 = S3ReadOnlyConnector(fixture_dir=str(vault))

    for conn in (sp, s3):
        with pytest.raises(DMSPathTraversalError):
            await conn.list_files(folder_id=bad_path)
        with pytest.raises(DMSPathTraversalError):
            await conn.download_file(bad_path)


async def test_fixture_symlink_escape_and_live_id_prefix_traversal_blocked(
    tmp_path: Path,
) -> None:
    outside = tmp_path / "outside_secret.txt"
    outside.write_text("SECRET OUTSIDE ROOT", encoding="utf-8")

    vault = tmp_path / "vault"
    vault.mkdir()
    (vault / "safe.txt").write_text("SAFE CONTRACT", encoding="utf-8")
    symlink_path = vault / "escape_link.txt"
    symlink_path.symlink_to(outside)

    connectors = (
        SharePointConnector(fixture_dir=str(vault)),
        S3ReadOnlyConnector(fixture_dir=str(vault)),
    )
    for conn in connectors:
        listed = await conn.list_files()
        assert [item.name for item in listed] == ["safe.txt"]
        with pytest.raises(DMSPathTraversalError):
            await conn.download_file("escape_link.txt")

    # Live SharePoint Graph ID injection rejected before any network call
    sp_live = SharePointConnector(
        access_token="tok",
        drive_id="drv-1",
        http_transport=httpx.MockTransport(lambda _r: httpx.Response(500)),
    )
    for bad_graph_id in ("../other-drive", "item/children", "item?select=all", "item#frag"):
        with pytest.raises(DMSPathTraversalError):
            await sp_live.download_file(bad_graph_id)
        with pytest.raises(DMSPathTraversalError):
            await sp_live.list_files(folder_id=bad_graph_id)

    # Live S3 prefix escape rejected before boto3 call
    s3_stub = _InMemoryS3Stub(
        {
            "tenant-a/msa.txt": (b"TENANT A", "text/plain"),
            "tenant-b/secret.txt": (b"TENANT B", "text/plain"),
        }
    )
    s3_prefixed = S3ReadOnlyConnector(
        bucket="legal-vault",
        prefix="tenant-a",
        s3_client=s3_stub,
    )
    with pytest.raises(DMSPathTraversalError):
        await s3_prefixed.download_file("tenant-b/secret.txt")
    assert s3_stub.invoked_ops == []


# =====================================================================
# 4. Multi-Page Pagination & Filtering
# =====================================================================


async def test_sharepoint_graph_pagination_and_filtering() -> None:
    pages_requested: list[str] = []

    def _paginated_graph_handler(req: httpx.Request) -> httpx.Response:
        assert req.method == "GET"
        pages_requested.append(str(req.url))
        if "page=2" in str(req.url):
            return httpx.Response(
                200,
                json={
                    "value": [
                        {
                            "id": "sp-3",
                            "name": "Apex_MSA_Redline.pdf",
                            "size": 2048,
                            "file": {"mimeType": "application/pdf"},
                            "lastModifiedDateTime": "2026-02-14T10:00:00Z",
                            "webUrl": "https://contoso.sharepoint.com/Apex_MSA_Redline.pdf",
                        },
                        {
                            "id": "sp-folder",
                            "name": "Subfolder",
                            "folder": {"childCount": 3},
                        },
                    ],
                    "@odata.nextLink": (
                        "https://graph.microsoft.com/v1.0/drives/drv-1/root/children?page=3"
                    ),
                },
            )
        if "page=3" in str(req.url):
            docx_mime = (
                "application/vnd.openxmlformats-officedocument"
                ".wordprocessingml.document"
            )
            return httpx.Response(
                200,
                json={
                    "value": [
                        {
                            "id": "sp-4",
                            "name": "Apex_MSA_Final.docx",
                            "size": 4096,
                            "file": {"mimeType": docx_mime},
                            "lastModifiedDateTime": "2026-02-15T10:00:00Z",
                            "webUrl": "https://contoso.sharepoint.com/Apex_MSA_Final.docx",
                        }
                    ]
                },
            )
        return httpx.Response(
            200,
            json={
                "value": [
                    {
                        "id": "sp-1",
                        "name": "notes.txt",
                        "size": 120,
                        "file": {"mimeType": "text/plain"},
                        "lastModifiedDateTime": "2026-02-12T10:00:00Z",
                        "webUrl": "https://contoso.sharepoint.com/notes.txt",
                    },
                    {
                        "id": "sp-2",
                        "name": "Vendor_NDA.pdf",
                        "size": 512,
                        "file": {"mimeType": "application/pdf"},
                        "lastModifiedDateTime": "2026-02-13T10:00:00Z",
                        "webUrl": "https://contoso.sharepoint.com/Vendor_NDA.pdf",
                    },
                ],
                "@odata.nextLink": (
                    "https://graph.microsoft.com/v1.0/drives/drv-1/root/children?page=2"
                ),
            },
        )

    sp = SharePointConnector(
        access_token="tok",
        drive_id="drv-1",
        http_transport=httpx.MockTransport(_paginated_graph_handler),
    )

    all_items = await sp.list_files()
    assert len(pages_requested) == 3
    assert [i.external_id for i in all_items] == ["sp-1", "sp-2", "sp-3", "sp-4"]

    # Extension + name_contains filter across pages
    msa_docs = await sp.list_files(extensions=[".pdf", "docx"], name_contains="msa")
    assert [i.name for i in msa_docs] == ["Apex_MSA_Redline.pdf", "Apex_MSA_Final.docx"]

    # Limit stops pagination early
    limited = await sp.list_files(limit=2)
    assert len(limited) == 2


async def test_s3_continuation_token_pagination_and_filtering() -> None:
    docx_mime = (
        "application/vnd.openxmlformats-officedocument"
        ".wordprocessingml.document"
    )
    s3_stub = _InMemoryS3Stub(
        {
            "deal-room/": (b"", "application/x-directory"),
            "deal-room/01_msa_draft.pdf": (b"%PDF-1.4 msa", "application/pdf"),
            "deal-room/02_nda_mutual.txt": (b"NDA", "text/plain"),
            "deal-room/03_msa_final.docx": (b"PK\x03\x04", docx_mime),
            "deal-room/04_invoice.pdf": (b"%PDF-1.4 inv", "application/pdf"),
            "deal-room/05_msa_amendment.pdf": (b"%PDF-1.4 amend", "application/pdf"),
        },
        page_size=2,
    )
    s3 = S3ReadOnlyConnector(bucket="legal-vault", prefix="deal-room", s3_client=s3_stub)

    all_files = await s3.list_files()
    assert len(all_files) == 5  # directory marker skipped
    assert all(f.source_uri.startswith("s3://legal-vault/deal-room/") for f in all_files)

    filtered = await s3.list_files(extensions=[".pdf"], name_contains="msa")
    assert [f.name for f in filtered] == ["01_msa_draft.pdf", "05_msa_amendment.pdf"]

    limited = await s3.list_files(limit=2)
    assert len(limited) == 2


# =====================================================================
# 5. Retry & Timeout Handling
# =====================================================================


async def test_sharepoint_retries_transient_429_503_and_timeout_and_fails_fast_on_403() -> None:
    # 1. Transient 429 -> 503 -> 200 succeeds on attempt 3
    attempts = 0

    def _flaky_handler(_req: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            return httpx.Response(429, headers={"Retry-After": "0"})
        if attempts == 2:
            return httpx.Response(503)
        return httpx.Response(
            200,
            json={
                "value": [
                    {
                        "id": "ok-1",
                        "name": "recovered.txt",
                        "size": 12,
                        "file": {"mimeType": "text/plain"},
                    }
                ]
            },
        )

    sp_flaky = SharePointConnector(
        access_token="tok",
        drive_id="drv-1",
        max_retries=3,
        retry_backoff_seconds=0.0,
        http_transport=httpx.MockTransport(_flaky_handler),
    )
    files = await sp_flaky.list_files()
    assert attempts == 3
    assert [f.name for f in files] == ["recovered.txt"]

    # 2. Non-retryable 403 fails fast after 1 attempt
    forbidden_attempts = 0

    def _forbidden_handler(_req: httpx.Request) -> httpx.Response:
        nonlocal forbidden_attempts
        forbidden_attempts += 1
        return httpx.Response(403, json={"error": "accessDenied"})

    sp_403 = SharePointConnector(
        access_token="tok",
        drive_id="drv-1",
        max_retries=3,
        retry_backoff_seconds=0.0,
        http_transport=httpx.MockTransport(_forbidden_handler),
    )
    with pytest.raises(httpx.HTTPStatusError):
        await sp_403.list_files()
    assert forbidden_attempts == 1

    # 3. Exhausted ReadTimeout raises DMSTimeoutError after max_retries
    timeout_attempts = 0

    def _timeout_handler(req: httpx.Request) -> httpx.Response:
        nonlocal timeout_attempts
        timeout_attempts += 1
        raise httpx.ReadTimeout("simulated timeout", request=req)

    sp_timeout = SharePointConnector(
        access_token="tok",
        drive_id="drv-1",
        max_retries=3,
        retry_backoff_seconds=0.0,
        http_transport=httpx.MockTransport(_timeout_handler),
    )
    with pytest.raises(DMSTimeoutError):
        await sp_timeout.list_files()
    assert timeout_attempts == 3


async def test_s3_retries_slowdown_maps_404_and_raises_timeout_error() -> None:
    # 1. Transient SlowDown + ServiceUnavailable recovers cleanly
    s3_flaky = _InMemoryS3Stub(
        {"contracts/msa.txt": (b"RECOVERED S3 PAYLOAD", "text/plain")},
        list_failures=[
            _FakeS3ClientError("SlowDown", 503),
            _FakeS3ClientError("ServiceUnavailable", 503),
        ],
        get_failures=[TimeoutError("read timed out")],
    )
    conn = S3ReadOnlyConnector(
        bucket="legal-vault",
        max_retries=3,
        retry_backoff_seconds=0.0,
        s3_client=s3_flaky,
    )
    items = await conn.list_files()
    assert len(items) == 1
    fname, _ctype, body = await conn.download_file("contracts/msa.txt")
    assert fname == "msa.txt"
    assert body == b"RECOVERED S3 PAYLOAD"

    # 2. Missing key maps cleanly to FileNotFoundError without unnecessary retries
    with pytest.raises(FileNotFoundError):
        await conn.download_file("contracts/does_not_exist.txt")

    # 3. Persistent TimeoutError raises DMSTimeoutError
    s3_timeout = _InMemoryS3Stub(
        {"contracts/msa.txt": (b"X", "text/plain")},
        get_failures=[TimeoutError("t1"), TimeoutError("t2")],
    )
    conn_timeout = S3ReadOnlyConnector(
        bucket="legal-vault",
        max_retries=2,
        retry_backoff_seconds=0.0,
        s3_client=s3_timeout,
    )
    with pytest.raises(DMSTimeoutError):
        await conn_timeout.download_file("contracts/msa.txt")


# =====================================================================
# 6. SHA-256 Content Hashing & Verification
# =====================================================================


async def test_dms_sha256_content_hashing_and_tamper_detection(tmp_path: Path) -> None:
    content = b"MASTER SERVICES AGREEMENT\nLiability cap: $240,000.\n"
    expected_digest = hashlib.sha256(content).hexdigest()
    assert compute_content_sha256(content) == expected_digest

    sp_dir = tmp_path / "sp"
    s3_dir = tmp_path / "s3"
    sp_dir.mkdir()
    s3_dir.mkdir()
    (sp_dir / "msa.txt").write_bytes(content)
    (s3_dir / "msa.txt").write_bytes(content)

    for conn in (
        SharePointConnector(fixture_dir=str(sp_dir)),
        S3ReadOnlyConnector(fixture_dir=str(s3_dir)),
    ):
        listed = await conn.list_files()
        assert listed[0].sha256_hash == expected_digest

        fname, _ctype, raw, digest = await conn.download_file_verified(
            "msa.txt", expected_sha256=expected_digest
        )
        assert fname == "msa.txt"
        assert raw == content
        assert digest == expected_digest

        with pytest.raises(DMSSecurityError, match="SHA-256 content mismatch"):
            await conn.download_file_verified("msa.txt", expected_sha256="0" * 64)


# =====================================================================
# 7. End-to-End API: SHA-256 Audit, Path Traversal, Ethical Wall & Tenant Isolation
# =====================================================================


async def test_dms_api_ethical_wall_tenant_isolation_filtering_and_audit_hash(
    async_client: AsyncClient,
    raw_client: AsyncClient,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sp_dir = tmp_path / "sp_vault"
    s3_dir = tmp_path / "s3_vault"
    sp_dir.mkdir()
    s3_dir.mkdir()

    sp_payload = b"SHAREPOINT MSA\nSection 7: Cap is $100,000.\n"
    s3_payload = b"S3 NDA\nMutual confidentiality for 5 years.\n"
    (sp_dir / "apex_msa.txt").write_bytes(sp_payload)
    (sp_dir / "notes.md").write_text("# Internal notes\n", encoding="utf-8")
    (s3_dir / "mutual_nda.txt").write_bytes(s3_payload)
    (s3_dir / "exhibit_a.pdf").write_bytes(b"%PDF-1.4\n%%EOF\n")

    monkeypatch.setenv("SHAREPOINT_LOCAL_FIXTURE_DIR", str(sp_dir))
    monkeypatch.setenv("S3_LOCAL_FIXTURE_DIR", str(s3_dir))

    # Filtering & limit via HTTP API
    filtered = await async_client.get(
        "/api/v1/integrations/dms/sharepoint/files",
        params={"extensions": ".txt", "search": "apex", "limit": 1},
    )
    assert filtered.status_code == 200
    assert len(filtered.json()) == 1
    assert filtered.json()[0]["name"] == "apex_msa.txt"
    assert filtered.json()[0]["sha256_hash"] == hashlib.sha256(sp_payload).hexdigest()

    # Path traversal via API returns 400 Bad Request
    bad_list = await async_client.get(
        "/api/v1/integrations/dms/sharepoint/files",
        params={"folder_id": "../../etc"},
    )
    assert bad_list.status_code == 400

    # Create matter as Org A Partner
    matter_resp = await async_client.post(
        "/api/v1/matters",
        json={"title": "DMS Security Verification Matter", "client_name": "Meridian Client"},
    )
    assert matter_resp.status_code == 201
    matter_id = matter_resp.json()["id"]

    # Traversal on import returns 400 Bad Request
    bad_import = await async_client.post(
        f"/api/v1/matters/{matter_id}/integrations/dms/import",
        json={"provider": "s3", "external_id": "../sp_vault/apex_msa.txt"},
    )
    assert bad_import.status_code == 400

    # Authorized Partner import records exact SHA-256 and intact hash-chained audit entry
    ok_import = await async_client.post(
        f"/api/v1/matters/{matter_id}/integrations/dms/import",
        json={"provider": "sharepoint", "external_id": "apex_msa.txt"},
    )
    assert ok_import.status_code == 202
    doc_json = ok_import.json()["document"]
    expected_sp_hash = hashlib.sha256(sp_payload).hexdigest()
    assert doc_json["sha256_hash"] == expected_sp_hash
    assert doc_json["metadata_json"]["dms_content_sha256"] == expected_sp_hash

    verify_resp = await async_client.get(f"/api/v1/matters/{matter_id}/audit-logs/verify")
    assert verify_resp.status_code == 200
    assert verify_resp.json()["verified"] is True

    # Register an Associate in Org A, grant editor membership, then erect an Ethical Wall
    assoc_token, assoc_user = await register_and_login(
        raw_client,
        email="walled_dms_assoc@firm.example.com",
        full_name="Walled Associate",
        role="associate",
    )
    add_member = await async_client.post(
        f"/api/v1/matters/{matter_id}/members",
        json={"user_id": assoc_user["id"], "access_level": "editor"},
    )
    assert add_member.status_code in {200, 201}

    # Before ethical wall: Associate can import from S3
    assoc_ok = await raw_client.post(
        f"/api/v1/matters/{matter_id}/integrations/dms/import",
        headers={"Authorization": f"Bearer {assoc_token}"},
        json={"provider": "s3", "external_id": "mutual_nda.txt"},
    )
    assert assoc_ok.status_code == 202
    assert assoc_ok.json()["document"]["sha256_hash"] == hashlib.sha256(s3_payload).hexdigest()

    # Erect Ethical Wall against Associate
    wall_resp = await async_client.post(
        f"/api/v1/matters/{matter_id}/ethical-walls",
        json={
            "user_id": assoc_user["id"],
            "reason": "Conflict with adverse party discovered during intake",
        },
    )
    assert wall_resp.status_code == 201

    # After ethical wall: Associate's DMS import is strictly blocked with 403
    assoc_blocked = await raw_client.post(
        f"/api/v1/matters/{matter_id}/integrations/dms/import",
        headers={"Authorization": f"Bearer {assoc_token}"},
        json={"provider": "s3", "external_id": "mutual_nda.txt"},
    )
    assert assoc_blocked.status_code == 403
    assert "ethical wall" in assoc_blocked.json()["detail"].lower()

    # Auditor (read-only) is also blocked from importing into the matter
    auditor_token, _ = await register_and_login(
        raw_client,
        email="auditor_dms@firm.example.com",
        full_name="Compliance Auditor",
        role="auditor",
    )
    auditor_blocked = await raw_client.post(
        f"/api/v1/matters/{matter_id}/integrations/dms/import",
        headers={"Authorization": f"Bearer {auditor_token}"},
        json={"provider": "s3", "external_id": "mutual_nda.txt"},
    )
    assert auditor_blocked.status_code == 403

    # Multi-tenant isolation: Partner from Organization B is blocked from Org A's matter
    from app.core.config import get_settings  # noqa: PLC0415

    async with get_session_factory()() as session:
        org_b = Organization(
            id=uuid.uuid4(),
            slug="rival-firm-b",
            name="Rival Legal LLP",
            retention_days=2555,
            is_active=True,
        )
        session.add(org_b)
        await session.flush()
        org_b_partner = User(
            id=uuid.uuid4(),
            organization_id=org_b.id,
            email="partner@rival-firm.example.com",
            full_name="Rival Partner",
            role="partner",
            password_hash=hash_password("StrongTestPass123!"),
            is_active=True,
        )
        session.add(org_b_partner)
        await session.commit()
        org_b_token = create_access_token(
            user_id=str(org_b_partner.id),
            email=org_b_partner.email,
            full_name=org_b_partner.full_name,
            role=org_b_partner.role,
            settings=get_settings(),
        )
        # Ensure Org B user exists cleanly
        found_b = (
            await session.execute(select(User).where(User.email == org_b_partner.email))
        ).scalar_one()
        assert found_b.organization_id == org_b.id

    tenant_blocked = await raw_client.post(
        f"/api/v1/matters/{matter_id}/integrations/dms/import",
        headers={"Authorization": f"Bearer {org_b_token}"},
        json={"provider": "sharepoint", "external_id": "apex_msa.txt"},
    )
    assert tenant_blocked.status_code == 403
    assert "organization tenant" in tenant_blocked.json()["detail"].lower()
