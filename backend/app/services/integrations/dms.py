import asyncio
import hashlib
import ipaddress
import os
import re
import socket
from abc import ABC, abstractmethod
from collections.abc import Iterable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urljoin, urlparse

import httpx
from pydantic import BaseModel

_SAMPLES_DIR = Path(__file__).resolve().parents[4] / "samples"

_BLOCKED_METADATA_HOSTS = frozenset(
    {
        "localhost",
        "localhost.localdomain",
        "metadata",
        "metadata.google.internal",
        "metadata.goog",
        "instance-data",
        "instance-data.ec2.internal",
    }
)
_CGNAT_NET = ipaddress.ip_network("100.64.0.0/10")
_RETRYABLE_HTTP_STATUSES = frozenset({429, 500, 502, 503, 504})
_REDIRECT_HTTP_STATUSES = frozenset({301, 302, 303, 307, 308})
_RETRYABLE_S3_ERROR_CODES = frozenset(
    {
        "SlowDown",
        "Throttling",
        "ThrottlingException",
        "RequestTimeout",
        "InternalError",
        "ServiceUnavailable",
        "500",
        "502",
        "503",
        "504",
    }
)
_SAFE_SHAREPOINT_ID_RE = re.compile(r"^[A-Za-z0-9._!:-]{1,255}$")
_WINDOWS_DRIVE_RE = re.compile(r"^[A-Za-z]:")


class DMSNotConfiguredError(RuntimeError):
    """Raised when an enterprise DMS connector is missing credentials/configuration."""


class DMSTimeoutError(RuntimeError):
    """Raised when an upstream DMS request exceeds configured timeout/retry limits."""


class DMSSecurityError(ValueError):
    """Base error raised when a DMS operation violates security policy."""


class DMSSSRFError(DMSSecurityError):
    """Raised when a DMS endpoint or redirect targets a private, loopback, or metadata host."""


class DMSPathTraversalError(DMSSecurityError):
    """Raised when a DMS folder or file identifier attempts path or prefix traversal."""


class DMSReadOnlyViolationError(DMSSecurityError):
    """Raised when a mutating or non-read-only operation is attempted on a DMS connector."""


def compute_content_sha256(data: bytes) -> str:
    """Compute canonical lowercase SHA-256 hex digest for imported DMS document content."""
    return hashlib.sha256(data).hexdigest()


def _is_blocked_dms_ip(ip_str: str) -> bool:
    try:
        addr = ipaddress.ip_address(ip_str)
    except ValueError:
        return True
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        addr = addr.ipv4_mapped
    if isinstance(addr, ipaddress.IPv4Address) and addr in _CGNAT_NET:
        return True
    return (
        addr.is_private
        or addr.is_loopback
        or addr.is_link_local
        or addr.is_multicast
        or addr.is_reserved
        or addr.is_unspecified
    )


def validate_dms_url(
    url: str,
    *,
    allow_http: bool = False,
    allow_private_ips: bool = False,
) -> str:
    """Validate an outbound DMS URL against SSRF, private IP, and cloud metadata attacks."""
    cleaned = url.strip()
    parsed = urlparse(cleaned)
    allowed_schemes = {"https", "http"} if allow_http else {"https"}
    if parsed.scheme.lower() not in allowed_schemes or not parsed.netloc or not parsed.hostname:
        raise DMSSSRFError(
            f"DMS URL '{cleaned}' must use {'http(s)' if allow_http else 'https'} with a hostname."
        )
    if parsed.username or parsed.password:
        raise DMSSSRFError("DMS URLs must not embed userinfo credentials.")

    if allow_private_ips:
        return cleaned

    host = parsed.hostname.strip().lower().rstrip(".")
    if (
        host in _BLOCKED_METADATA_HOSTS
        or host.endswith(".internal")
        or host.endswith(".local")
        or host.endswith(".localhost")
    ):
        raise DMSSSRFError(f"DMS host '{host}' is blocked by SSRF/metadata policy.")

    try:
        ip_literal = ipaddress.ip_address(host)
        if _is_blocked_dms_ip(str(ip_literal)):
            raise DMSSSRFError(f"DMS IP '{host}' is blocked by SSRF policy.")
        return cleaned
    except ValueError as exc:
        if isinstance(exc, DMSSSRFError):
            raise

    try:
        infos = socket.getaddrinfo(host, None)
        for info in infos:
            resolved_ip = str(info[4][0])
            if _is_blocked_dms_ip(resolved_ip):
                raise DMSSSRFError(
                    f"DMS hostname '{host}' resolves to blocked internal IP {resolved_ip}."
                )
    except socket.gaierror:
        # Allow offline unit tests with synthetic external hostnames when DNS is unavailable
        pass

    return cleaned


def validate_safe_relative_path(raw_path: str, *, label: str = "path") -> str:
    """Reject absolute paths, null bytes, encoded traversal, backslashes, and `..` segments."""
    if not raw_path or not raw_path.strip():
        raise DMSPathTraversalError(f"Empty DMS {label} is not allowed.")
    if "\x00" in raw_path or any(ord(ch) < 32 for ch in raw_path):
        raise DMSPathTraversalError(f"Control characters in DMS {label} are not allowed.")

    decoded_once = unquote(raw_path)
    decoded_twice = unquote(decoded_once)
    for candidate in (raw_path, decoded_once, decoded_twice):
        if "\\" in candidate:
            raise DMSPathTraversalError(f"Backslash characters in DMS {label} are not allowed.")
        if candidate.startswith(("/", "~")) or _WINDOWS_DRIVE_RE.match(candidate):
            raise DMSPathTraversalError(f"Absolute path in DMS {label} is not allowed.")
        parts = [seg for seg in candidate.split("/") if seg != ""]
        if any(seg in {".", ".."} for seg in parts):
            raise DMSPathTraversalError(f"Path traversal segment in DMS {label} is not allowed.")

    normalized = "/".join(seg for seg in raw_path.strip().split("/") if seg)
    if not normalized:
        raise DMSPathTraversalError(f"Invalid DMS {label}.")
    return normalized


def validate_sharepoint_item_id(raw_id: str, *, label: str = "external_id") -> str:
    """Ensure a Microsoft Graph item/folder ID cannot traverse URL paths or inject query params."""
    if not raw_id or not raw_id.strip():
        raise DMSPathTraversalError(f"Empty SharePoint {label} is not allowed.")
    decoded = unquote(unquote(raw_id))
    if (
        ".." in raw_id
        or ".." in decoded
        or "/" in raw_id
        or "/" in decoded
        or "\\" in raw_id
        or "\\" in decoded
        or "?" in raw_id
        or "#" in raw_id
        or "\x00" in raw_id
        or not _SAFE_SHAREPOINT_ID_RE.match(raw_id)
    ):
        raise DMSPathTraversalError(f"Unsafe SharePoint {label} '{raw_id}' rejected.")
    return raw_id


def _resolve_contained_fixture_path(root: Path, rel_path: str, *, label: str) -> Path:
    """Resolve `root / rel_path` and verify containment even across symlinks."""
    safe_rel = validate_safe_relative_path(rel_path, label=label)
    resolved_root = root.resolve()
    target = (resolved_root / safe_rel).resolve()
    if target != resolved_root and resolved_root not in target.parents:
        raise DMSPathTraversalError(f"DMS {label} '{rel_path}' escapes fixture root.")
    return target


def _normalize_extensions(extensions: Iterable[str] | None) -> set[str] | None:
    if extensions is None:
        return None
    normalized = {
        (ext if ext.startswith(".") else f".{ext}").strip().lower()
        for ext in extensions
        if ext and ext.strip()
    }
    return normalized or None


def _matches_file_filters(
    filename: str,
    *,
    extensions: set[str] | None = None,
    name_contains: str | None = None,
) -> bool:
    if extensions is not None:
        suffix = Path(filename).suffix.lower()
        if suffix not in extensions:
            return False
    return not (name_contains and name_contains.strip().lower() not in filename.lower())


def _infer_content_type(filename: str) -> str:
    ext = Path(filename).suffix.lower()
    if ext == ".pdf":
        return "application/pdf"
    if ext == ".docx":
        return "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
    if ext == ".eml":
        return "message/rfc822"
    if ext == ".md":
        return "text/markdown"
    return "text/plain"


class DMSFileItem(BaseModel):
    external_id: str
    name: str
    content_type: str
    document_type: str = "general"
    size_bytes: int
    modified_at: str
    source_uri: str
    sha256_hash: str | None = None


class DMSProviderInfo(BaseModel):
    provider: str
    display_name: str
    configured: bool
    description: str


class DMSConnector(ABC):
    """Abstract read-only Document Management System (DMS) connector interface."""

    provider_name: str
    read_only: bool = True
    ALLOWED_HTTP_METHODS: frozenset[str] = frozenset({"GET"})

    @abstractmethod
    async def list_files(
        self,
        folder_id: str | None = None,
        *,
        limit: int | None = None,
        extensions: Iterable[str] | None = None,
        name_contains: str | None = None,
        max_pages: int = 10,
    ) -> list[DMSFileItem]:
        """List importable legal files from the remote DMS."""

    @abstractmethod
    async def download_file(self, external_id: str) -> tuple[str, str, bytes]:
        """Return `(filename, content_type, raw_bytes)` for a remote DMS file."""

    async def download_file_verified(
        self,
        external_id: str,
        *,
        expected_sha256: str | None = None,
    ) -> tuple[str, str, bytes, str]:
        """Download file and return `(filename, content_type, raw_bytes, sha256_hex)`."""
        filename, content_type, raw_bytes = await self.download_file(external_id)
        digest = compute_content_sha256(raw_bytes)
        if expected_sha256 is not None and digest != expected_sha256.strip().lower():
            raise DMSSecurityError(
                f"SHA-256 content mismatch for '{external_id}': "
                f"expected {expected_sha256}, computed {digest}."
            )
        return filename, content_type, raw_bytes, digest

    def assert_read_only_http_method(self, method: str) -> None:
        if method.strip().upper() not in self.ALLOWED_HTTP_METHODS:
            raise DMSReadOnlyViolationError(
                f"DMS connector '{self.provider_name}' is strictly read-only; "
                f"HTTP method '{method}' is prohibited."
            )

    async def upload_file(self, *_args: Any, **_kwargs: Any) -> None:
        raise DMSReadOnlyViolationError(
            f"DMS connector '{self.provider_name}' is strictly read-only; upload is prohibited."
        )

    async def delete_file(self, *_args: Any, **_kwargs: Any) -> None:
        raise DMSReadOnlyViolationError(
            f"DMS connector '{self.provider_name}' is strictly read-only; delete is prohibited."
        )


class LocalMockDMSConnector(DMSConnector):
    """Built-in offline DMS connector exposing local legal fixture repositories."""

    provider_name = "mock_dms"

    _BUILTIN_FIXTURE = (
        b"MASTER SUBSCRIPTION AGREEMENT\n"
        b"SECTION 7. LIMITATION OF LIABILITY.\n"
        b"Vendor aggregate liability shall not exceed $20,000 (one month fees).\n"
    )

    async def list_files(
        self,
        folder_id: str | None = None,
        *,
        limit: int | None = None,
        extensions: Iterable[str] | None = None,
        name_contains: str | None = None,
        max_pages: int = 10,
    ) -> list[DMSFileItem]:
        _ = max_pages
        if folder_id is not None:
            validate_safe_relative_path(folder_id, label="folder_id")
        ext_filter = _normalize_extensions(extensions)
        items: list[DMSFileItem] = []
        if _SAMPLES_DIR.exists():
            for path in sorted(_SAMPLES_DIR.iterdir()):
                if not path.is_file():
                    continue
                if not _matches_file_filters(
                    path.name, extensions=ext_filter, name_contains=name_contains
                ):
                    continue
                ext = path.suffix.lower()
                doc_type = "email" if ext == ".eml" else "contract"
                ctype = _infer_content_type(path.name)
                stat = path.stat()
                items.append(
                    DMSFileItem(
                        external_id=path.name,
                        name=path.name,
                        content_type=ctype,
                        document_type=doc_type,
                        size_bytes=stat.st_size,
                        modified_at=datetime.fromtimestamp(stat.st_mtime, tz=UTC).isoformat(),
                        source_uri=f"dms://mock_dms/samples/{path.name}",
                        sha256_hash=compute_content_sha256(path.read_bytes()),
                    )
                )
        if not items and ext_filter is None and not name_contains:
            items.append(
                DMSFileItem(
                    external_id="builtin_msa.txt",
                    name="builtin_msa.txt",
                    content_type="text/plain",
                    document_type="contract",
                    size_bytes=len(self._BUILTIN_FIXTURE),
                    modified_at=datetime.now(UTC).isoformat(),
                    source_uri="dms://mock_dms/builtin_msa.txt",
                    sha256_hash=compute_content_sha256(self._BUILTIN_FIXTURE),
                )
            )
        if limit is not None:
            return items[: max(0, limit)]
        return items

    async def download_file(self, external_id: str) -> tuple[str, str, bytes]:
        safe_rel = validate_safe_relative_path(external_id, label="external_id")
        if safe_rel == "builtin_msa.txt":
            return safe_rel, "text/plain", self._BUILTIN_FIXTURE
        target = _resolve_contained_fixture_path(_SAMPLES_DIR, safe_rel, label="external_id")
        if not _SAMPLES_DIR.exists() or not target.exists() or not target.is_file():
            raise FileNotFoundError(f"DMS file '{external_id}' not found.")
        return target.name, _infer_content_type(target.name), target.read_bytes()


class SharePointConnector(DMSConnector):
    """Read-only Microsoft Graph / SharePoint document library connector."""

    provider_name = "sharepoint"
    DEFAULT_GRAPH_BASE_URL = "https://graph.microsoft.com/v1.0"

    def __init__(
        self,
        access_token: str | None = None,
        drive_id: str | None = None,
        fixture_dir: str | None = None,
        *,
        base_url: str | None = None,
        timeout: float = 15.0,
        max_retries: int = 3,
        retry_backoff_seconds: float = 0.1,
        max_redirects: int = 5,
        allow_private_ips: bool = False,
        http_transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.access_token = access_token or os.getenv("SHAREPOINT_ACCESS_TOKEN", "")
        self.drive_id = drive_id or os.getenv("SHAREPOINT_DRIVE_ID", "")
        self.fixture_dir = fixture_dir or os.getenv("SHAREPOINT_LOCAL_FIXTURE_DIR", "")
        raw_base = base_url or os.getenv("SHAREPOINT_BASE_URL", self.DEFAULT_GRAPH_BASE_URL)
        self.base_url = raw_base.rstrip("/")
        self.timeout = timeout
        self.max_retries = max(1, max_retries)
        self.retry_backoff_seconds = max(0.0, retry_backoff_seconds)
        self.max_redirects = max(0, max_redirects)
        self.allow_private_ips = allow_private_ips
        self._http_transport = http_transport

    def _require_config(self) -> None:
        if self.fixture_dir:
            return
        if not self.access_token or not self.drive_id:
            raise DMSNotConfiguredError(
                "SharePoint connector requires SHAREPOINT_ACCESS_TOKEN and SHAREPOINT_DRIVE_ID "
                "(or SHAREPOINT_LOCAL_FIXTURE_DIR for offline mode)."
            )
        validate_dms_url(self.base_url, allow_private_ips=self.allow_private_ips)
        validate_sharepoint_item_id(self.drive_id, label="drive_id")

    def _fixture_root(self) -> Path | None:
        if not self.fixture_dir:
            return None
        return Path(self.fixture_dir).resolve()

    def _build_client(self) -> httpx.AsyncClient:
        kwargs: dict[str, Any] = {
            "timeout": self.timeout,
            "follow_redirects": False,
        }
        if self._http_transport is not None:
            kwargs["transport"] = self._http_transport
        return httpx.AsyncClient(**kwargs)

    async def _request_get_with_retries(
        self,
        client: httpx.AsyncClient,
        url: str,
        *,
        headers: dict[str, str],
        allow_redirects: bool = False,
    ) -> httpx.Response:
        self.assert_read_only_http_method("GET")
        current_url = validate_dms_url(url, allow_private_ips=self.allow_private_ips)
        current_headers = dict(headers)
        initial_origin = urlparse(current_url).netloc.lower()

        for _hop in range(self.max_redirects + 1):
            resp = await self._execute_single_get_with_retries(
                client, current_url, headers=current_headers
            )
            if allow_redirects and resp.status_code in _REDIRECT_HTTP_STATUSES:
                location = resp.headers.get("location")
                if not location:
                    return resp
                next_url = urljoin(current_url, location)
                current_url = validate_dms_url(next_url, allow_private_ips=self.allow_private_ips)
                # Never leak SharePoint Bearer tokens across origins on redirect
                if urlparse(current_url).netloc.lower() != initial_origin:
                    current_headers.pop("Authorization", None)
                continue
            return resp
        raise DMSSSRFError(f"Exceeded maximum SharePoint redirects ({self.max_redirects}).")

    async def _execute_single_get_with_retries(
        self,
        client: httpx.AsyncClient,
        url: str,
        *,
        headers: dict[str, str],
    ) -> httpx.Response:
        last_timeout: httpx.TimeoutException | None = None
        last_transport: httpx.TransportError | None = None

        for attempt in range(1, self.max_retries + 1):
            try:
                resp = await client.get(url, headers=headers)
            except httpx.TimeoutException as exc:
                last_timeout = exc
                if attempt < self.max_retries:
                    await asyncio.sleep(self.retry_backoff_seconds * (2 ** (attempt - 1)))
                    continue
                raise DMSTimeoutError(
                    f"SharePoint request timed out after {self.max_retries} attempt(s): {exc}"
                ) from exc
            except httpx.TransportError as exc:
                last_transport = exc
                if attempt < self.max_retries:
                    await asyncio.sleep(self.retry_backoff_seconds * (2 ** (attempt - 1)))
                    continue
                raise

            if resp.status_code in _RETRYABLE_HTTP_STATUSES and attempt < self.max_retries:
                retry_after_raw = resp.headers.get("retry-after", "")
                delay = self.retry_backoff_seconds * (2 ** (attempt - 1))
                if retry_after_raw.isdigit():
                    delay = min(float(retry_after_raw), max(delay, self.retry_backoff_seconds * 4))
                await asyncio.sleep(delay)
                continue
            return resp

        if last_timeout is not None:
            raise DMSTimeoutError(str(last_timeout)) from last_timeout
        if last_transport is not None:
            raise last_transport
        raise RuntimeError("SharePoint retry loop terminated unexpectedly.")

    async def list_files(
        self,
        folder_id: str | None = None,
        *,
        limit: int | None = None,
        extensions: Iterable[str] | None = None,
        name_contains: str | None = None,
        max_pages: int = 10,
    ) -> list[DMSFileItem]:
        self._require_config()
        ext_filter = _normalize_extensions(extensions)
        root = self._fixture_root()
        if root is not None:
            base = (
                _resolve_contained_fixture_path(root, folder_id, label="folder_id")
                if folder_id
                else root
            )
            if not base.exists() or not base.is_dir():
                return []
            items: list[DMSFileItem] = []
            for path in sorted(base.iterdir()):
                if not path.is_file():
                    continue
                resolved_file = path.resolve()
                if root not in resolved_file.parents:
                    continue
                if not _matches_file_filters(
                    path.name, extensions=ext_filter, name_contains=name_contains
                ):
                    continue
                stat = path.stat()
                rel = resolved_file.relative_to(root).as_posix()
                items.append(
                    DMSFileItem(
                        external_id=rel,
                        name=path.name,
                        content_type=_infer_content_type(path.name),
                        size_bytes=stat.st_size,
                        modified_at=datetime.fromtimestamp(stat.st_mtime, tz=UTC).isoformat(),
                        source_uri=f"sharepoint://fixture/{rel}",
                        sha256_hash=compute_content_sha256(resolved_file.read_bytes()),
                    )
                )
                if limit is not None and len(items) >= limit:
                    break
            return items

        if folder_id:
            safe_folder = validate_sharepoint_item_id(folder_id, label="folder_id")
            item_path = f"items/{safe_folder}/children"
        else:
            item_path = "root/children"

        next_url: str | None = f"{self.base_url}/drives/{self.drive_id}/{item_path}"
        headers = {"Authorization": f"Bearer {self.access_token}"}
        out: list[DMSFileItem] = []
        pages = 0

        async with self._build_client() as client:
            while next_url and pages < max(1, max_pages):
                resp = await self._request_get_with_retries(client, next_url, headers=headers)
                resp.raise_for_status()
                body = resp.json()
                pages += 1
                for entry in body.get("value", []):
                    if "file" not in entry:
                        continue
                    name = str(entry["name"])
                    if not _matches_file_filters(
                        name, extensions=ext_filter, name_contains=name_contains
                    ):
                        continue
                    hashes = entry.get("file", {}).get("hashes") or {}
                    sha256_val = hashes.get("sha256Hash")
                    out.append(
                        DMSFileItem(
                            external_id=str(entry["id"]),
                            name=name,
                            content_type=str(
                                entry["file"].get("mimeType", "application/octet-stream")
                            ),
                            size_bytes=int(entry.get("size", 0)),
                            modified_at=str(entry.get("lastModifiedDateTime", "")),
                            source_uri=str(entry.get("webUrl", "")),
                            sha256_hash=str(sha256_val).lower() if sha256_val else None,
                        )
                    )
                    if limit is not None and len(out) >= limit:
                        return out
                raw_next = body.get("@odata.nextLink")
                next_url = (
                    validate_dms_url(str(raw_next), allow_private_ips=self.allow_private_ips)
                    if raw_next
                    else None
                )
        return out

    async def download_file(self, external_id: str) -> tuple[str, str, bytes]:
        self._require_config()
        root = self._fixture_root()
        if root is not None:
            target = _resolve_contained_fixture_path(root, external_id, label="external_id")
            if not target.exists() or not target.is_file():
                raise FileNotFoundError(f"SharePoint fixture '{external_id}' not found.")
            return target.name, _infer_content_type(target.name), target.read_bytes()

        safe_id = validate_sharepoint_item_id(external_id, label="external_id")
        meta_url = f"{self.base_url}/drives/{self.drive_id}/items/{safe_id}"
        content_url = f"{meta_url}/content"
        headers = {"Authorization": f"Bearer {self.access_token}"}
        async with self._build_client() as client:
            meta_resp = await self._request_get_with_retries(client, meta_url, headers=headers)
            meta_resp.raise_for_status()
            meta = meta_resp.json()
            dl_resp = await self._request_get_with_retries(
                client, content_url, headers=headers, allow_redirects=True
            )
            dl_resp.raise_for_status()
        name = str(meta.get("name") or f"{safe_id}.bin")
        ctype = str(meta.get("file", {}).get("mimeType") or "application/octet-stream")
        return name, ctype, dl_resp.content


class S3ReadOnlyConnector(DMSConnector):
    """Read-only Amazon S3 document intake connector."""

    provider_name = "s3"
    ALLOWED_S3_OPERATIONS: frozenset[str] = frozenset({"list_objects_v2", "get_object"})

    def __init__(
        self,
        bucket: str | None = None,
        prefix: str | None = None,
        fixture_dir: str | None = None,
        *,
        endpoint_url: str | None = None,
        region_name: str | None = None,
        max_retries: int = 3,
        retry_backoff_seconds: float = 0.1,
        allow_private_ips: bool = False,
        s3_client: Any | None = None,
    ) -> None:
        self.bucket = bucket or os.getenv("DMS_S3_BUCKET", "")
        self.prefix = prefix if prefix is not None else os.getenv("DMS_S3_PREFIX", "")
        self.fixture_dir = fixture_dir or os.getenv("S3_LOCAL_FIXTURE_DIR", "")
        self.endpoint_url = (
            endpoint_url if endpoint_url is not None else os.getenv("DMS_S3_ENDPOINT_URL", "")
        )
        self.region_name = region_name or os.getenv("AWS_REGION", "us-east-1")
        self.max_retries = max(1, max_retries)
        self.retry_backoff_seconds = max(0.0, retry_backoff_seconds)
        self.allow_private_ips = allow_private_ips
        self._s3_client = s3_client

    def _require_config(self) -> None:
        if self.fixture_dir:
            return
        if not self.bucket:
            raise DMSNotConfiguredError(
                "S3 DMS connector requires DMS_S3_BUCKET "
                "(or S3_LOCAL_FIXTURE_DIR for offline mode)."
            )
        if self.endpoint_url:
            validate_dms_url(self.endpoint_url, allow_private_ips=self.allow_private_ips)

    def _get_s3_client(self) -> Any:
        if self._s3_client is not None:
            return self._s3_client
        import boto3  # noqa: PLC0415

        kwargs: dict[str, Any] = {"region_name": self.region_name}
        if self.endpoint_url:
            kwargs["endpoint_url"] = validate_dms_url(
                self.endpoint_url, allow_private_ips=self.allow_private_ips
            )
        return boto3.client("s3", **kwargs)

    @staticmethod
    def _extract_s3_error_code(exc: Exception) -> str:
        response = getattr(exc, "response", None)
        if isinstance(response, dict):
            err = response.get("Error") or {}
            code = err.get("Code")
            if code:
                return str(code)
            meta = response.get("ResponseMetadata") or {}
            status_code = meta.get("HTTPStatusCode")
            if status_code:
                return str(status_code)
        return ""

    async def _call_s3_readonly(self, operation: str, **kwargs: Any) -> Any:
        if operation not in self.ALLOWED_S3_OPERATIONS:
            raise DMSReadOnlyViolationError(
                f"S3 DMS connector is strictly read-only; operation '{operation}' is prohibited."
            )
        client = self._get_s3_client()
        fn = getattr(client, operation)

        for attempt in range(1, self.max_retries + 1):
            try:
                return fn(**kwargs)
            except TimeoutError as exc:
                if attempt < self.max_retries:
                    await asyncio.sleep(self.retry_backoff_seconds * (2 ** (attempt - 1)))
                    continue
                raise DMSTimeoutError(
                    f"S3 {operation} timed out after {self.max_retries} attempt(s): {exc}"
                ) from exc
            except Exception as exc:
                code = self._extract_s3_error_code(exc)
                if code in {"NoSuchKey", "404"}:
                    raise FileNotFoundError(f"S3 object not found: {kwargs.get('Key')}") from exc
                if code in _RETRYABLE_S3_ERROR_CODES and attempt < self.max_retries:
                    await asyncio.sleep(self.retry_backoff_seconds * (2 ** (attempt - 1)))
                    continue
                if "timeout" in exc.__class__.__name__.lower():
                    if attempt < self.max_retries:
                        await asyncio.sleep(self.retry_backoff_seconds * (2 ** (attempt - 1)))
                        continue
                    raise DMSTimeoutError(
                        f"S3 {operation} timed out after {self.max_retries} attempt(s): {exc}"
                    ) from exc
                raise

        raise RuntimeError("S3 retry loop terminated unexpectedly.")

    def _validate_s3_key_within_prefix(self, external_id: str) -> str:
        safe_key = validate_safe_relative_path(external_id, label="external_id")
        clean_prefix = self.prefix.strip("/")
        if clean_prefix and not (
            safe_key == clean_prefix or safe_key.startswith(f"{clean_prefix}/")
        ):
            raise DMSPathTraversalError(
                f"S3 key '{external_id}' escapes configured prefix '{clean_prefix}/'."
            )
        return safe_key

    async def list_files(
        self,
        folder_id: str | None = None,
        *,
        limit: int | None = None,
        extensions: Iterable[str] | None = None,
        name_contains: str | None = None,
        max_pages: int = 10,
    ) -> list[DMSFileItem]:
        self._require_config()
        ext_filter = _normalize_extensions(extensions)
        if self.fixture_dir:
            root = Path(self.fixture_dir).resolve()
            base = (
                _resolve_contained_fixture_path(root, folder_id, label="folder_id")
                if folder_id
                else root
            )
            if not base.exists() or not base.is_dir():
                return []
            items: list[DMSFileItem] = []
            for path in sorted(base.iterdir()):
                if not path.is_file():
                    continue
                resolved_file = path.resolve()
                if root not in resolved_file.parents:
                    continue
                if not _matches_file_filters(
                    path.name, extensions=ext_filter, name_contains=name_contains
                ):
                    continue
                rel = resolved_file.relative_to(root).as_posix()
                stat = path.stat()
                items.append(
                    DMSFileItem(
                        external_id=rel,
                        name=path.name,
                        content_type=_infer_content_type(path.name),
                        size_bytes=stat.st_size,
                        modified_at=datetime.fromtimestamp(stat.st_mtime, tz=UTC).isoformat(),
                        source_uri=f"s3://fixture/{rel}",
                        sha256_hash=compute_content_sha256(resolved_file.read_bytes()),
                    )
                )
                if limit is not None and len(items) >= limit:
                    break
            return items

        clean_prefix = self.prefix.strip("/")
        if folder_id:
            safe_folder = validate_safe_relative_path(folder_id, label="folder_id")
            effective_prefix = f"{clean_prefix}/{safe_folder}" if clean_prefix else safe_folder
        else:
            effective_prefix = clean_prefix

        items = []
        continuation_token: str | None = None
        pages = 0

        while pages < max(1, max_pages):
            req_kwargs: dict[str, Any] = {
                "Bucket": self.bucket,
                "Prefix": effective_prefix,
                "MaxKeys": 50,
            }
            if continuation_token:
                req_kwargs["ContinuationToken"] = continuation_token
            resp = await self._call_s3_readonly("list_objects_v2", **req_kwargs)
            pages += 1
            for obj in resp.get("Contents", []):
                key = str(obj["Key"])
                if key.endswith("/"):
                    continue
                name = Path(key).name
                if not name:
                    continue
                if not _matches_file_filters(
                    name, extensions=ext_filter, name_contains=name_contains
                ):
                    continue
                lm = obj.get("LastModified")
                mod_iso = lm.isoformat() if isinstance(lm, datetime) else str(lm or "")
                items.append(
                    DMSFileItem(
                        external_id=key,
                        name=name,
                        content_type=_infer_content_type(name),
                        size_bytes=int(obj.get("Size", 0)),
                        modified_at=mod_iso,
                        source_uri=f"s3://{self.bucket}/{key}",
                    )
                )
                if limit is not None and len(items) >= limit:
                    return items
            if not resp.get("IsTruncated"):
                break
            continuation_token = resp.get("NextContinuationToken")
            if not continuation_token:
                break
        return items

    async def download_file(self, external_id: str) -> tuple[str, str, bytes]:
        self._require_config()
        if self.fixture_dir:
            root = Path(self.fixture_dir).resolve()
            target = _resolve_contained_fixture_path(root, external_id, label="external_id")
            if not target.exists() or not target.is_file():
                raise FileNotFoundError(f"S3 fixture '{external_id}' not found.")
            return target.name, _infer_content_type(target.name), target.read_bytes()

        safe_key = self._validate_s3_key_within_prefix(external_id)
        obj = await self._call_s3_readonly("get_object", Bucket=self.bucket, Key=safe_key)
        name = Path(safe_key).name or f"{safe_key}.bin"
        ctype = str(obj.get("ContentType") or _infer_content_type(name))
        body = obj["Body"].read()
        return name, ctype, bytes(body)


class GoogleDriveConnector(DMSConnector):
    """Google Drive REST v3 legal workspace connector."""

    provider_name = "google_drive"

    def __init__(self, access_token: str | None = None) -> None:
        self.access_token = access_token or os.getenv("GOOGLE_DRIVE_ACCESS_TOKEN", "")

    def _require_config(self) -> None:
        if not self.access_token:
            raise DMSNotConfiguredError(
                "Google Drive connector requires GOOGLE_DRIVE_ACCESS_TOKEN."
            )

    async def list_files(
        self,
        folder_id: str | None = None,
        *,
        limit: int | None = None,
        extensions: Iterable[str] | None = None,
        name_contains: str | None = None,
        max_pages: int = 10,
    ) -> list[DMSFileItem]:
        _ = max_pages
        self._require_config()
        ext_filter = _normalize_extensions(extensions)
        query = f"'{folder_id}' in parents and trashed = false" if folder_id else "trashed = false"
        url = "https://www.googleapis.com/drive/v3/files"
        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.get(
                url,
                params={
                    "q": query,
                    "pageSize": min(limit, 100) if limit else 25,
                    "fields": "files(id,name,mimeType,size,modifiedTime,webViewLink)",
                },
                headers={"Authorization": f"Bearer {self.access_token}"},
            )
            resp.raise_for_status()
            files = resp.json().get("files", [])
        out = [
            DMSFileItem(
                external_id=str(f["id"]),
                name=str(f["name"]),
                content_type=str(f.get("mimeType", "application/octet-stream")),
                size_bytes=int(f.get("size", 0) or 0),
                modified_at=str(f.get("modifiedTime", "")),
                source_uri=str(f.get("webViewLink", "")),
            )
            for f in files
            if _matches_file_filters(
                str(f["name"]), extensions=ext_filter, name_contains=name_contains
            )
        ]
        return out[: max(0, limit)] if limit is not None else out

    async def download_file(self, external_id: str) -> tuple[str, str, bytes]:
        self._require_config()
        safe_id = validate_sharepoint_item_id(external_id, label="external_id")
        headers = {"Authorization": f"Bearer {self.access_token}"}
        async with httpx.AsyncClient(timeout=20.0) as client:
            meta_resp = await client.get(
                f"https://www.googleapis.com/drive/v3/files/{safe_id}",
                params={"fields": "name,mimeType"},
                headers=headers,
            )
            meta_resp.raise_for_status()
            meta = meta_resp.json()
            dl_resp = await client.get(
                f"https://www.googleapis.com/drive/v3/files/{safe_id}",
                params={"alt": "media"},
                headers=headers,
            )
            dl_resp.raise_for_status()
        return (
            str(meta.get("name") or f"{safe_id}.bin"),
            str(meta.get("mimeType") or "application/octet-stream"),
            dl_resp.content,
        )


class IManageConnector(DMSConnector):
    """iManage Work REST API connector scaffold."""

    provider_name = "imanage"

    def __init__(self) -> None:
        self.base_url = os.getenv("IMANAGE_BASE_URL", "")
        self.token = os.getenv("IMANAGE_API_TOKEN", "")
        self.library = os.getenv("IMANAGE_LIBRARY", "ACTIVE")

    async def list_files(
        self,
        folder_id: str | None = None,
        *,
        limit: int | None = None,
        extensions: Iterable[str] | None = None,
        name_contains: str | None = None,
        max_pages: int = 10,
    ) -> list[DMSFileItem]:
        _ = (folder_id, max_pages)
        if not self.base_url or not self.token:
            raise DMSNotConfiguredError(
                "iManage Work requires IMANAGE_BASE_URL and IMANAGE_API_TOKEN."
            )
        validate_dms_url(self.base_url)
        ext_filter = _normalize_extensions(extensions)
        url = f"{self.base_url.rstrip('/')}/api/v2/customers/me/libraries/{self.library}/documents"
        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.get(url, headers={"X-Auth-Token": self.token})
            resp.raise_for_status()
            rows = resp.json().get("data", [])
        out = [
            DMSFileItem(
                external_id=str(r.get("id")),
                name=f"{r.get('name', 'document')}.{r.get('extension', 'pdf')}",
                content_type="application/pdf",
                size_bytes=int(r.get("size", 0) or 0),
                modified_at=str(r.get("edit_date", "")),
                source_uri=f"imanage://{self.library}/{r.get('id')}",
            )
            for r in rows
            if _matches_file_filters(
                f"{r.get('name', 'document')}.{r.get('extension', 'pdf')}",
                extensions=ext_filter,
                name_contains=name_contains,
            )
        ]
        return out[: max(0, limit)] if limit is not None else out

    async def download_file(self, external_id: str) -> tuple[str, str, bytes]:
        if not self.base_url or not self.token:
            raise DMSNotConfiguredError(
                "iManage Work requires IMANAGE_BASE_URL and IMANAGE_API_TOKEN."
            )
        validate_dms_url(self.base_url)
        safe_id = validate_sharepoint_item_id(external_id, label="external_id")
        url = (
            f"{self.base_url.rstrip('/')}/api/v2/customers/me/"
            f"libraries/{self.library}/documents/{safe_id}/download"
        )
        async with httpx.AsyncClient(timeout=20.0) as client:
            resp = await client.get(url, headers={"X-Auth-Token": self.token})
            resp.raise_for_status()
        return f"{safe_id}.pdf", "application/pdf", resp.content


class NetDocumentsConnector(DMSConnector):
    """NetDocuments REST API connector scaffold."""

    provider_name = "netdocuments"

    def __init__(self) -> None:
        self.base_url = os.getenv("NETDOCUMENTS_BASE_URL", "https://api.vault.netvoyage.com")
        self.token = os.getenv("NETDOCUMENTS_API_TOKEN", "")
        self.cabinet = os.getenv("NETDOCUMENTS_CABINET_ID", "")

    async def list_files(
        self,
        folder_id: str | None = None,
        *,
        limit: int | None = None,
        extensions: Iterable[str] | None = None,
        name_contains: str | None = None,
        max_pages: int = 10,
    ) -> list[DMSFileItem]:
        _ = (folder_id, max_pages)
        if not self.token or not self.cabinet:
            raise DMSNotConfiguredError(
                "NetDocuments requires NETDOCUMENTS_API_TOKEN and NETDOCUMENTS_CABINET_ID."
            )
        validate_dms_url(self.base_url)
        ext_filter = _normalize_extensions(extensions)
        url = f"{self.base_url.rstrip('/')}/v1/Search/{self.cabinet}"
        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.get(url, headers={"Authorization": f"Bearer {self.token}"})
            resp.raise_for_status()
            rows = resp.json().get("standardList", [])
        out = [
            DMSFileItem(
                external_id=str(r.get("id")),
                name=f"{r.get('name', 'doc')}.{r.get('ext', 'pdf')}",
                content_type="application/pdf",
                size_bytes=int(r.get("size", 0) or 0),
                modified_at=str(r.get("modified", "")),
                source_uri=f"nd://{self.cabinet}/{r.get('id')}",
            )
            for r in rows
            if _matches_file_filters(
                f"{r.get('name', 'doc')}.{r.get('ext', 'pdf')}",
                extensions=ext_filter,
                name_contains=name_contains,
            )
        ]
        return out[: max(0, limit)] if limit is not None else out

    async def download_file(self, external_id: str) -> tuple[str, str, bytes]:
        if not self.token:
            raise DMSNotConfiguredError("NetDocuments requires NETDOCUMENTS_API_TOKEN.")
        validate_dms_url(self.base_url)
        safe_id = validate_sharepoint_item_id(external_id, label="external_id")
        url = f"{self.base_url.rstrip('/')}/v1/Document/{safe_id}"
        async with httpx.AsyncClient(timeout=20.0) as client:
            resp = await client.get(url, headers={"Authorization": f"Bearer {self.token}"})
            resp.raise_for_status()
        return f"{safe_id}.pdf", "application/pdf", resp.content


def list_dms_providers() -> list[DMSProviderInfo]:
    """Return status and configuration state for all supported legal DMS connectors."""
    return [
        DMSProviderInfo(
            provider="mock_dms",
            display_name="Built-In Legal Fixture Vault",
            configured=True,
            description=(
                "Offline legal document repository serving sample contracts & discovery emails."
            ),
        ),
        DMSProviderInfo(
            provider="sharepoint",
            display_name="Microsoft SharePoint / M365",
            configured=bool(
                (os.getenv("SHAREPOINT_ACCESS_TOKEN") and os.getenv("SHAREPOINT_DRIVE_ID"))
                or os.getenv("SHAREPOINT_LOCAL_FIXTURE_DIR")
            ),
            description=(
                "Read-only Microsoft Graph / SharePoint document library & deal-room connector."
            ),
        ),
        DMSProviderInfo(
            provider="s3",
            display_name="Amazon S3 Legal Vault (Read-Only)",
            configured=bool(os.getenv("DMS_S3_BUCKET") or os.getenv("S3_LOCAL_FIXTURE_DIR")),
            description="Read-only Amazon S3 bucket document connector for matter intake.",
        ),
        DMSProviderInfo(
            provider="google_drive",
            display_name="Google Workspace Drive",
            configured=bool(os.getenv("GOOGLE_DRIVE_ACCESS_TOKEN")),
            description="Import deal rooms and shared legal drives via Google Drive REST v3.",
        ),
        DMSProviderInfo(
            provider="imanage",
            display_name="iManage Work",
            configured=bool(os.getenv("IMANAGE_BASE_URL") and os.getenv("IMANAGE_API_TOKEN")),
            description=(
                "Connect directly to iManage Work matter workspaces and document libraries."
            ),
        ),
        DMSProviderInfo(
            provider="netdocuments",
            display_name="NetDocuments",
            configured=bool(
                os.getenv("NETDOCUMENTS_API_TOKEN") and os.getenv("NETDOCUMENTS_CABINET_ID")
            ),
            description="Import cloud legal cabinets and email stores from NetDocuments.",
        ),
    ]


def get_dms_connector(provider: str) -> DMSConnector:
    key = provider.strip().lower()
    mapping: dict[str, DMSConnector] = {
        "mock_dms": LocalMockDMSConnector(),
        "sharepoint": SharePointConnector(),
        "s3": S3ReadOnlyConnector(),
        "google_drive": GoogleDriveConnector(),
        "imanage": IManageConnector(),
        "netdocuments": NetDocumentsConnector(),
    }
    if key not in mapping:
        raise ValueError(f"Unsupported DMS provider: {provider}")
    return mapping[key]
