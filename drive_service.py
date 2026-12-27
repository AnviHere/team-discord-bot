from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime
import json
import logging
import os
from pathlib import Path
import re
import tempfile
import time
from typing import Any, Optional
from urllib.parse import quote
import uuid
import xml.etree.ElementTree as ET
from zoneinfo import ZoneInfo

try:
    import aiohttp
except ImportError:  # pragma: no cover - allows local/disabled/unit usage without aiohttp
    aiohttp = None  # type: ignore[assignment]

logger = logging.getLogger(__name__)

MANILA_TZ = ZoneInfo("Asia/Manila")

DRIVE_FILES_URL = "https://www.googleapis.com/drive/v3/files"
DRIVE_UPLOAD_URL = "https://www.googleapis.com/upload/drive/v3/files"
OAUTH2_TOKEN_URL = "https://oauth2.googleapis.com/token"
DRIVE_SCOPES = ("https://www.googleapis.com/auth/drive",)

DEFAULT_MAX_BYTES = 25 * 1024 * 1024  # 25 MiB (26,214,400 bytes)
DEFAULT_TIMEOUT_SECONDS = 30.0
DEFAULT_MAX_RETRIES = 3
DEFAULT_RETRY_BASE_DELAY = 0.5
TOKEN_REFRESH_MARGIN_SECONDS = 60.0
MAX_SLUG_LENGTH = 40

EXTENSION_TO_MIME: dict[str, str] = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
    ".svg": "image/svg+xml",
}

MIME_ALIASES: dict[str, str] = {
    "image/png": "image/png",
    "image/jpeg": "image/jpeg",
    "image/jpg": "image/jpeg",
    "image/pjpeg": "image/jpeg",
    "image/webp": "image/webp",
    "image/gif": "image/gif",
    "image/svg+xml": "image/svg+xml",
}

_SVG_FORBIDDEN_DECL_RE = re.compile(r"<!\s*(?:doctype|entity)\b", re.IGNORECASE)
_SVG_FORBIDDEN_TAGS = frozenset(
    {"script", "foreignobject", "iframe", "object", "embed", "link"}
)
_SVG_URI_ATTRS = frozenset({"href", "src"})
_SVG_FORBIDDEN_URI_SCHEMES = ("javascript:", "vbscript:", "data:text/html")
_ASCII_CTRL_WS_RE = re.compile(r"[\x00-\x20]+")
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_SAFE_STEM_RE = re.compile(r"[^A-Za-z0-9._-]+")
_SLUG_NON_ALNUM_RE = re.compile(r"[^a-z0-9]+")
_ID_SAFE_RE = re.compile(r"[^A-Za-z0-9-]+")


class DriveError(Exception):
    """Base exception for Google Drive integration errors."""


class DriveValidationError(DriveError):
    """Raised when image or folder input fails local validation."""


class DriveConfigError(DriveError):
    """Raised when Google Drive is disabled or misconfigured for an operation."""


class DriveAPIError(DriveError):
    """Raised when a Google Drive or OAuth2 API request fails."""

    def __init__(
        self,
        message: str,
        *,
        status_code: Optional[int] = None,
        reason: Optional[str] = None,
        response_body: Optional[str] = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.reason = reason
        self.response_body = response_body


@dataclass(frozen=True)
class DriveStatus:
    enabled: bool
    mode: str  # "oauth2" | "service_account" | "local" | "disabled"
    root_folder_id: Optional[str]
    reason: str


@dataclass(frozen=True)
class FolderRef:
    folder_id: str
    name: str
    web_view_link: str
    is_local: bool = False

    @property
    def local_path(self) -> Optional[Path]:
        return Path(self.folder_id) if self.is_local else None


@dataclass(frozen=True)
class UploadRef:
    file_id: str
    folder_id: str
    name: str
    mime_type: str
    size_bytes: int
    web_view_link: str
    is_local: bool = False

    @property
    def local_path(self) -> Optional[Path]:
        return Path(self.file_id) if self.is_local else None


def _parse_max_bytes_from_env() -> int:
    raw = os.getenv("GOOGLE_DRIVE_MAX_BYTES", "").strip()
    if not raw:
        return DEFAULT_MAX_BYTES
    try:
        value = int(raw)
        if value <= 0:
            raise ValueError("must be positive")
        return value
    except ValueError:
        logger.warning(
            "Invalid GOOGLE_DRIVE_MAX_BYTES=%r; falling back to default %d bytes.",
            raw,
            DEFAULT_MAX_BYTES,
        )
        return DEFAULT_MAX_BYTES


def _sanitize_slug(slug: str) -> str:
    cleaned = _SLUG_NON_ALNUM_RE.sub("-", (slug or "").lower()).strip("-")
    if len(cleaned) > MAX_SLUG_LENGTH:
        cleaned = cleaned[:MAX_SLUG_LENGTH].rstrip("-")
    return cleaned or "submission"


def _sanitize_id_part(value: Any, fallback: str = "0") -> str:
    if value is None:
        return fallback
    cleaned = _ID_SAFE_RE.sub("-", str(value).strip()).strip("-")
    return cleaned or fallback


def build_submission_folder_name(
    task_id: int | str,
    submission_id: int | str,
    slug: str,
    date_str: Optional[str] = None,
) -> str:
    """Build per-submission folder name: YYYY-MM-DD_task-<id>_sub-<id>_<slug>."""
    if date_str is None:
        effective_date = datetime.now(MANILA_TZ).strftime("%Y-%m-%d")
    else:
        effective_date = date_str.strip()
        if not _DATE_RE.fullmatch(effective_date):
            raise DriveValidationError(
                f"Invalid date_str {date_str!r}; expected YYYY-MM-DD."
            )
        # Ensure it's an actual calendar date.
        try:
            datetime.strptime(effective_date, "%Y-%m-%d")
        except ValueError as exc:
            raise DriveValidationError(
                f"Invalid calendar date_str {date_str!r}."
            ) from exc

    task_part = _sanitize_id_part(task_id, fallback="none")
    sub_part = _sanitize_id_part(submission_id, fallback="0")
    slug_part = _sanitize_slug(slug)
    return f"{effective_date}_task-{task_part}_sub-{sub_part}_{slug_part}"


def _xml_local_name(name: str) -> str:
    if "}" in name:
        name = name.rsplit("}", 1)[1]
    if ":" in name:
        name = name.rsplit(":", 1)[1]
    return name.lower()


def _validate_svg(data: bytes) -> None:
    if b"\x00" in data:
        raise DriveValidationError("SVG file contains invalid null byte.")
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise DriveValidationError("SVG file must be valid UTF-8.") from exc
    if _SVG_FORBIDDEN_DECL_RE.search(text):
        raise DriveValidationError(
            "SVG file must not contain DOCTYPE or ENTITY declarations."
        )
    try:
        root = ET.fromstring(text)
    except ET.ParseError as exc:
        raise DriveValidationError(f"SVG file is not valid XML: {exc}") from exc
    if _xml_local_name(root.tag) != "svg":
        raise DriveValidationError("SVG file root element must be <svg>.")
    for elem in root.iter():
        tag_local = _xml_local_name(elem.tag)
        if tag_local in _SVG_FORBIDDEN_TAGS:
            raise DriveValidationError(
                f"SVG file contains disallowed element <{tag_local}>."
            )
        for attr_name, attr_val in elem.attrib.items():
            attr_local = _xml_local_name(attr_name)
            if attr_local.startswith("on"):
                raise DriveValidationError(
                    f"SVG file contains disallowed event handler attribute {attr_name!r}."
                )
            if attr_local in _SVG_URI_ATTRS:
                normalized_uri = _ASCII_CTRL_WS_RE.sub("", attr_val).lower()
                if normalized_uri.startswith(_SVG_FORBIDDEN_URI_SCHEMES):
                    raise DriveValidationError(
                        f"SVG file contains disallowed URI scheme in {attr_name!r}."
                    )


def _matches_magic_bytes(canonical_mime: str, data: bytes) -> bool:
    if canonical_mime == "image/png":
        return data.startswith(b"\x89PNG\r\n\x1a\n")
    if canonical_mime == "image/jpeg":
        return data.startswith(b"\xff\xd8\xff")
    if canonical_mime == "image/gif":
        return data.startswith((b"GIF87a", b"GIF89a"))
    if canonical_mime == "image/webp":
        return len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP"
    if canonical_mime == "image/svg+xml":
        try:
            _validate_svg(data)
        except DriveValidationError:
            return False
        return True
    return False


def validate_image(
    filename: str,
    data: bytes,
    content_type: Optional[str] = None,
    *,
    max_bytes: Optional[int] = None,
) -> tuple[str, str]:
    """Validate an image upload's name, extension, MIME, magic bytes, and size.

    Returns ``(safe_filename, canonical_mime_type)`` or raises ``DriveValidationError``.
    """
    if not isinstance(filename, str) or not filename.strip():
        raise DriveValidationError("Filename must be a non-empty string.")
    if "\x00" in filename:
        raise DriveValidationError("Filename contains invalid null byte.")

    if isinstance(data, (bytearray, memoryview)):
        data = bytes(data)
    if not isinstance(data, bytes):
        raise DriveValidationError("Image data must be bytes.")
    if not data:
        raise DriveValidationError("Image data is empty.")

    limit = max_bytes if max_bytes is not None else _parse_max_bytes_from_env()
    if limit <= 0:
        raise DriveValidationError("Maximum image size limit must be positive.")
    if len(data) > limit:
        raise DriveValidationError(
            f"Image size ({len(data)} bytes) exceeds maximum allowed ({limit} bytes)."
        )

    base_name = Path(filename.replace("\\", "/")).name.strip()
    if not base_name or base_name in (".", ".."):
        raise DriveValidationError(f"Invalid filename: {filename!r}")

    ext = Path(base_name).suffix.lower()
    canonical_mime = EXTENSION_TO_MIME.get(ext)
    if canonical_mime is None:
        allowed = ", ".join(sorted(EXTENSION_TO_MIME))
        raise DriveValidationError(
            f"Unsupported image extension {ext or '(none)'!r}. Allowed: {allowed}."
        )

    if content_type is not None:
        normalized_ct = content_type.split(";", 1)[0].strip().lower()
        if normalized_ct:
            mapped_ct = MIME_ALIASES.get(normalized_ct)
            if mapped_ct != canonical_mime:
                raise DriveValidationError(
                    f"Content-Type {content_type!r} does not match extension {ext!r} "
                    f"(expected {canonical_mime})."
                )

    if canonical_mime == "image/svg+xml":
        _validate_svg(data)
    elif not _matches_magic_bytes(canonical_mime, data):
        raise DriveValidationError(
            f"File content does not match expected {canonical_mime} signature."
        )

    raw_stem = Path(base_name).stem
    safe_stem = _SAFE_STEM_RE.sub("_", raw_stem)
    safe_stem = re.sub(r"_+", "_", safe_stem).strip("._-")
    if len(safe_stem) > 80:
        safe_stem = safe_stem[:80].rstrip("._-")
    if not safe_stem:
        safe_stem = "image"

    safe_filename = f"{safe_stem}{ext}"
    return safe_filename, canonical_mime


def _parse_google_error(body: str) -> tuple[Optional[str], str]:
    """Extract (reason, message) from a Google API or OAuth2 error JSON body."""
    try:
        parsed = json.loads(body)
    except (TypeError, ValueError):
        snippet = (body or "").strip()[:300]
        return None, snippet or "Unknown error"

    if not isinstance(parsed, dict):
        return None, str(parsed)[:300]

    err = parsed.get("error")
    if isinstance(err, str):
        # OAuth2 token endpoint format: {"error": "invalid_grant", "error_description": "..."}
        desc = parsed.get("error_description") or err
        return err, str(desc)

    if isinstance(err, dict):
        message = str(err.get("message") or "Google Drive API error")
        reason: Optional[str] = None
        errors_list = err.get("errors")
        if isinstance(errors_list, list) and errors_list:
            first = errors_list[0]
            if isinstance(first, dict) and first.get("reason"):
                reason = str(first["reason"])
        if not reason and err.get("status"):
            reason = str(err["status"])
        return reason, message

    return None, (body or "").strip()[:300] or "Unknown error"


def _build_multipart_related(
    metadata: dict[str, Any],
    data: bytes,
    mime_type: str,
) -> tuple[str, bytes]:
    """Construct an RFC 2387 multipart/related payload for Drive uploadType=multipart."""
    boundary = f"drive_boundary_{uuid.uuid4().hex}"
    while boundary.encode("ascii") in data:
        boundary = f"drive_boundary_{uuid.uuid4().hex}"

    meta_bytes = json.dumps(metadata, separators=(",", ":")).encode("utf-8")
    b = boundary.encode("ascii")
    payload = b"".join(
        [
            b"--",
            b,
            b"\r\nContent-Type: application/json; charset=UTF-8\r\n\r\n",
            meta_bytes,
            b"\r\n--",
            b,
            b"\r\nContent-Type: ",
            mime_type.encode("ascii"),
            b"\r\n\r\n",
            data,
            b"\r\n--",
            b,
            b"--\r\n",
        ]
    )
    return f"multipart/related; boundary={boundary}", payload


def _load_service_account_info(
    credentials_json: str,
    credentials_file: str,
) -> tuple[Optional[dict[str, Any]], Optional[str]]:
    """Load and lightly validate Service Account JSON using stdlib json only."""
    raw_text: Optional[str] = None
    source_desc = ""

    if credentials_json:
        raw_text = credentials_json
        source_desc = "GOOGLE_DRIVE_CREDENTIALS_JSON"
    elif credentials_file:
        source_desc = f"GOOGLE_DRIVE_CREDENTIALS_FILE ({credentials_file})"
        cred_path = Path(credentials_file)
        if not cred_path.is_file():
            return None, f"{source_desc} does not exist or is not a file."
        try:
            raw_text = cred_path.read_text(encoding="utf-8")
        except OSError as exc:
            return None, f"Failed to read {source_desc}: {exc}"
    else:
        return None, None

    try:
        info = json.loads(raw_text)
    except ValueError as exc:
        return None, f"Invalid JSON in {source_desc}: {exc}"

    if not isinstance(info, dict):
        return None, f"{source_desc} must contain a JSON object."

    if not info.get("client_email") or not info.get("private_key"):
        return (
            None,
            f"{source_desc} is missing required service account fields (client_email/private_key).",
        )

    return info, None


class DriveService:
    """Async Google Drive v3 client (aiohttp) with OAuth2, Service Account, local fallback, and disabled modes."""

    def __init__(
        self,
        *,
        mode: str = "disabled",
        root_folder_id: Optional[str] = None,
        reason: str = "",
        oauth_refresh_token: Optional[str] = None,
        oauth_client_id: Optional[str] = None,
        oauth_client_secret: Optional[str] = None,
        service_account_info: Optional[dict[str, Any]] = None,
        local_fallback_dir: Optional[str | Path] = None,
        max_bytes: int = DEFAULT_MAX_BYTES,
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
        max_retries: int = DEFAULT_MAX_RETRIES,
        retry_base_delay: float = DEFAULT_RETRY_BASE_DELAY,
        session: Any = None,
    ) -> None:
        if mode not in ("oauth2", "service_account", "local", "disabled"):
            raise ValueError(f"Unsupported DriveService mode: {mode!r}")

        self._mode = mode
        self._root_folder_id = root_folder_id
        self._reason = reason
        self._oauth_refresh_token = oauth_refresh_token
        self._oauth_client_id = oauth_client_id
        self._oauth_client_secret = oauth_client_secret
        self._service_account_info = service_account_info
        self._local_fallback_dir = (
            Path(local_fallback_dir).expanduser().resolve()
            if local_fallback_dir
            else None
        )
        self.max_bytes = max_bytes if max_bytes > 0 else DEFAULT_MAX_BYTES
        self._timeout_seconds = timeout_seconds
        self._max_retries = max(1, int(max_retries))
        self._retry_base_delay = max(0.0, float(retry_base_delay))

        self._session = session
        self._owns_session = session is None

        self._access_token: Optional[str] = None
        self._token_expiry_monotonic: float = 0.0
        self._sa_credentials: Any = None
        self._token_lock = asyncio.Lock()

    async def __aenter__(self) -> DriveService:
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        await self.close()

    @classmethod
    def from_env(cls) -> DriveService:
        """Create a DriveService from environment variables without crashing on missing config.

        Auth priority:
          1. OAuth2 refresh token (GOOGLE_DRIVE_OAUTH_REFRESH_TOKEN + GOOGLE_CLIENT_ID + GOOGLE_CLIENT_SECRET)
          2. Service Account JSON (GOOGLE_DRIVE_CREDENTIALS_JSON or GOOGLE_DRIVE_CREDENTIALS_FILE)
          3. Local fallback directory (GOOGLE_DRIVE_LOCAL_FALLBACK_DIR)
          4. Disabled mode
        """
        root_folder_id = os.getenv("GOOGLE_DRIVE_ROOT_FOLDER_ID", "").strip() or None
        refresh_token = os.getenv("GOOGLE_DRIVE_OAUTH_REFRESH_TOKEN", "").strip()
        client_id = os.getenv("GOOGLE_CLIENT_ID", "").strip()
        client_secret = os.getenv("GOOGLE_CLIENT_SECRET", "").strip()
        creds_json = os.getenv("GOOGLE_DRIVE_CREDENTIALS_JSON", "").strip()
        creds_file = os.getenv("GOOGLE_DRIVE_CREDENTIALS_FILE", "").strip()
        local_dir = os.getenv("GOOGLE_DRIVE_LOCAL_FALLBACK_DIR", "").strip()
        max_bytes = _parse_max_bytes_from_env()

        warnings: list[str] = []

        # Priority 1: OAuth2 refresh token
        oauth_values = (refresh_token, client_id, client_secret)
        has_all_oauth = all(oauth_values)
        has_any_oauth = any(oauth_values)

        if has_all_oauth:
            reason = (
                "Configured with Google Drive OAuth2 refresh token."
                if root_folder_id
                else (
                    "Configured with Google Drive OAuth2 refresh token "
                    "(no global GOOGLE_DRIVE_ROOT_FOLDER_ID; per-guild folder or parent_folder_id required)."
                )
            )
            return cls(
                mode="oauth2",
                root_folder_id=root_folder_id,
                reason=reason,
                oauth_refresh_token=refresh_token,
                oauth_client_id=client_id,
                oauth_client_secret=client_secret,
                max_bytes=max_bytes,
            )

        if has_any_oauth and not has_all_oauth:
            warnings.append(
                "Partial OAuth2 configuration detected (need GOOGLE_DRIVE_OAUTH_REFRESH_TOKEN, "
                "GOOGLE_CLIENT_ID, and GOOGLE_CLIENT_SECRET)."
            )

        # Priority 2: Service Account JSON
        if creds_json or creds_file:
            sa_info, sa_err = _load_service_account_info(creds_json, creds_file)
            if sa_err:
                warnings.append(sa_err)
            elif sa_info is not None:
                reason = (
                    "Configured with Google Drive Service Account credentials."
                    if root_folder_id
                    else (
                        "Configured with Google Drive Service Account credentials "
                        "(no global GOOGLE_DRIVE_ROOT_FOLDER_ID; per-guild folder or parent_folder_id required)."
                    )
                )
                return cls(
                    mode="service_account",
                    root_folder_id=root_folder_id,
                    reason=reason,
                    service_account_info=sa_info,
                    max_bytes=max_bytes,
                )

        # Priority 3: Local fallback directory
        if local_dir:
            fallback_path = Path(local_dir).expanduser().resolve()
            detail = " ".join(warnings) if warnings else "No Google Drive credentials configured."
            reason = f"Using local fallback directory ({fallback_path}). {detail}".strip()
            logger.warning("Google Drive running in local fallback mode: %s", reason)
            return cls(
                mode="local",
                root_folder_id=str(fallback_path),
                reason=reason,
                local_fallback_dir=fallback_path,
                max_bytes=max_bytes,
            )

        # Priority 4: Disabled mode
        if warnings:
            reason = " ".join(warnings)
        elif not root_folder_id:
            reason = (
                "Google Drive is not configured (missing GOOGLE_DRIVE_ROOT_FOLDER_ID "
                "and credentials; set GOOGLE_DRIVE_LOCAL_FALLBACK_DIR for local mode)."
            )
        else:
            reason = (
                "Google Drive credentials are not configured (set OAuth2 vars, "
                "Service Account credentials, or GOOGLE_DRIVE_LOCAL_FALLBACK_DIR)."
            )
        logger.warning("Google Drive integration disabled: %s", reason)
        return cls(
            mode="disabled",
            root_folder_id=root_folder_id,
            reason=reason,
            max_bytes=max_bytes,
        )

    def status(self) -> DriveStatus:
        return DriveStatus(
            enabled=self._mode != "disabled",
            mode=self._mode,
            root_folder_id=self._root_folder_id,
            reason=self._reason,
        )

    @staticmethod
    def build_submission_folder_name(
        task_id: int | str,
        submission_id: int | str,
        slug: str,
        date_str: Optional[str] = None,
    ) -> str:
        return build_submission_folder_name(
            task_id, submission_id, slug, date_str=date_str
        )

    def validate_image(
        self,
        filename: str,
        data: bytes,
        content_type: Optional[str] = None,
        *,
        max_bytes: Optional[int] = None,
    ) -> tuple[str, str]:
        limit = max_bytes if max_bytes is not None else self.max_bytes
        return validate_image(
            filename, data, content_type=content_type, max_bytes=limit
        )

    async def close(self) -> None:
        if self._session is not None and self._owns_session:
            if not getattr(self._session, "closed", False):
                await self._session.close()
            self._session = None

    def _ensure_enabled(self) -> None:
        if self._mode == "disabled":
            raise DriveConfigError(
                f"Google Drive uploads are disabled: {self._reason}"
            )

    def _get_session(self) -> Any:
        if self._session is not None and not getattr(self._session, "closed", False):
            return self._session
        if aiohttp is None:
            raise DriveConfigError(
                "aiohttp is required for Google Drive API requests. Install aiohttp>=3.9.0."
            )
        timeout = aiohttp.ClientTimeout(total=self._timeout_seconds)
        self._session = aiohttp.ClientSession(timeout=timeout)
        self._owns_session = True
        return self._session

    def _clear_cached_token(self) -> None:
        self._access_token = None
        self._token_expiry_monotonic = 0.0

    async def _get_access_token(self, *, force_refresh: bool = False) -> str:
        now = time.monotonic()
        if (
            not force_refresh
            and self._access_token
            and now < self._token_expiry_monotonic
        ):
            return self._access_token

        async with self._token_lock:
            now = time.monotonic()
            if (
                not force_refresh
                and self._access_token
                and now < self._token_expiry_monotonic
            ):
                return self._access_token

            if self._mode == "oauth2":
                return await self._refresh_oauth2_token()
            if self._mode == "service_account":
                return await self._refresh_service_account_token()
            raise DriveConfigError(
                f"Cannot obtain Google Drive access token in mode {self._mode!r}."
            )

    async def _refresh_oauth2_token(self) -> str:
        if not (
            self._oauth_refresh_token
            and self._oauth_client_id
            and self._oauth_client_secret
        ):
            raise DriveConfigError("OAuth2 credentials are incomplete.")

        session = self._get_session()
        form_data = {
            "client_id": self._oauth_client_id,
            "client_secret": self._oauth_client_secret,
            "refresh_token": self._oauth_refresh_token,
            "grant_type": "refresh_token",
        }

        status, body = await self._request_with_retries(
            session,
            "POST",
            OAUTH2_TOKEN_URL,
            data=form_data,
        )

        if status >= 400:
            reason, message = _parse_google_error(body)
            if reason == "invalid_grant" or "invalid_grant" in body:
                self._clear_cached_token()
                raise DriveAPIError(
                    "Google OAuth2 token refresh failed (invalid_grant): the refresh token "
                    "is expired or revoked. Re-authorize your Google Drive OAuth2 credentials "
                    "and update GOOGLE_DRIVE_OAUTH_REFRESH_TOKEN.",
                    status_code=status,
                    reason="invalid_grant",
                    response_body=body[:500],
                )
            raise DriveAPIError(
                f"Google OAuth2 token refresh failed (HTTP {status}): {message}",
                status_code=status,
                reason=reason,
                response_body=body[:500],
            )

        try:
            payload = json.loads(body)
        except ValueError as exc:
            raise DriveAPIError(
                "Google OAuth2 token endpoint returned invalid JSON.",
                status_code=status,
                response_body=body[:500],
            ) from exc

        access_token = payload.get("access_token")
        if not access_token:
            raise DriveAPIError(
                "Google OAuth2 token response did not include an access_token.",
                status_code=status,
                response_body=body[:500],
            )

        expires_in = float(payload.get("expires_in", 3600))
        self._access_token = str(access_token)
        self._token_expiry_monotonic = time.monotonic() + max(
            0.0, expires_in - TOKEN_REFRESH_MARGIN_SECONDS
        )
        return self._access_token

    async def _refresh_service_account_token(self) -> str:
        if not self._service_account_info:
            raise DriveConfigError("Service Account credentials are missing.")

        try:
            from google.oauth2 import service_account
            from google.auth.transport.requests import Request as GoogleAuthRequest
        except ImportError as exc:
            raise DriveConfigError(
                "google-auth is required for Service Account mode. "
                "Install google-auth>=2.29.0."
            ) from exc

        if self._sa_credentials is None:
            self._sa_credentials = (
                service_account.Credentials.from_service_account_info(
                    self._service_account_info,
                    scopes=list(DRIVE_SCOPES),
                )
            )

        def _do_refresh() -> tuple[str, float]:
            self._sa_credentials.refresh(GoogleAuthRequest())
            token = self._sa_credentials.token
            if not token:
                raise DriveAPIError(
                    "Service Account token refresh succeeded without returning a token."
                )
            expiry = getattr(self._sa_credentials, "expiry", None)
            if expiry is not None:
                # google-auth expiry is typically naive UTC datetime
                now_utc = (
                    datetime.now(expiry.tzinfo)
                    if expiry.tzinfo is not None
                    else datetime.utcnow()
                )
                ttl = max(0.0, (expiry - now_utc).total_seconds())
            else:
                ttl = 3600.0
            return str(token), ttl

        last_exc: Optional[Exception] = None
        for attempt in range(self._max_retries):
            try:
                token, ttl = await asyncio.to_thread(_do_refresh)
                self._access_token = token
                self._token_expiry_monotonic = time.monotonic() + max(
                    0.0, ttl - TOKEN_REFRESH_MARGIN_SECONDS
                )
                return token
            except DriveAPIError:
                raise
            except Exception as exc:
                err_text = str(exc)
                if "invalid_grant" in err_text:
                    self._clear_cached_token()
                    raise DriveAPIError(
                        "Service Account token refresh failed (invalid_grant). "
                        "Verify the service account key is active and system clock is accurate.",
                        reason="invalid_grant",
                        response_body=err_text[:500],
                    ) from exc
                last_exc = exc
                if attempt + 1 < self._max_retries:
                    delay = self._retry_base_delay * (2**attempt)
                    if delay > 0:
                        await asyncio.sleep(delay)

        raise DriveAPIError(
            f"Service Account token refresh failed after {self._max_retries} attempts: {last_exc}"
        ) from last_exc

    async def _request_with_retries(
        self,
        session: Any,
        method: str,
        url: str,
        *,
        params: Optional[dict[str, str]] = None,
        headers: Optional[dict[str, str]] = None,
        json_body: Optional[dict[str, Any]] = None,
        data: Any = None,
    ) -> tuple[int, str]:
        client_error_cls = aiohttp.ClientError if aiohttp is not None else OSError
        retryable_exc_types: tuple[type[BaseException], ...] = (
            asyncio.TimeoutError,
            TimeoutError,
            client_error_cls,
        )

        last_exc: Optional[BaseException] = None
        for attempt in range(self._max_retries):
            try:
                req_kwargs: dict[str, Any] = {}
                if params is not None:
                    req_kwargs["params"] = params
                if headers is not None:
                    req_kwargs["headers"] = headers
                if json_body is not None:
                    req_kwargs["json"] = json_body
                if data is not None:
                    req_kwargs["data"] = data

                async with session.request(method, url, **req_kwargs) as resp:
                    status = int(resp.status)
                    body = await resp.text()
                    retry_after_header = resp.headers.get("Retry-After")

                if (status == 429 or 500 <= status < 600) and (
                    attempt + 1 < self._max_retries
                ):
                    delay = self._compute_retry_delay(attempt, retry_after_header)
                    logger.warning(
                        "Transient HTTP %d from %s %s (attempt %d/%d); retrying in %.2fs.",
                        status,
                        method,
                        url,
                        attempt + 1,
                        self._max_retries,
                        delay,
                    )
                    if delay > 0:
                        await asyncio.sleep(delay)
                    continue

                return status, body
            except retryable_exc_types as exc:
                last_exc = exc
                if attempt + 1 < self._max_retries:
                    delay = self._retry_base_delay * (2**attempt)
                    logger.warning(
                        "Transient network/timeout error on %s %s (attempt %d/%d): %s; "
                        "retrying in %.2fs.",
                        method,
                        url,
                        attempt + 1,
                        self._max_retries,
                        exc,
                        delay,
                    )
                    if delay > 0:
                        await asyncio.sleep(delay)
                    continue
                raise DriveAPIError(
                    f"Google Drive request failed after {self._max_retries} attempts: {exc}"
                ) from exc

        raise DriveAPIError(
            f"Google Drive request failed after {self._max_retries} attempts: {last_exc}"
        )

    def _compute_retry_delay(
        self, attempt: int, retry_after_header: Optional[str]
    ) -> float:
        default_delay = self._retry_base_delay * (2**attempt)
        if not retry_after_header:
            return default_delay
        try:
            parsed = float(retry_after_header.strip())
            if 0.0 <= parsed <= 30.0:
                return parsed
        except ValueError:
            pass
        return default_delay

    async def _drive_request(
        self,
        method: str,
        url: str,
        *,
        params: Optional[dict[str, str]] = None,
        headers: Optional[dict[str, str]] = None,
        json_body: Optional[dict[str, Any]] = None,
        data: Any = None,
    ) -> dict[str, Any]:
        req_params = dict(params or {})
        req_params.setdefault("supportsAllDrives", "true")

        session = self._get_session()
        force_refresh = False

        for auth_try in range(2):
            token = await self._get_access_token(force_refresh=force_refresh)
            req_headers = dict(headers or {})
            req_headers["Authorization"] = f"Bearer {token}"

            status, body = await self._request_with_retries(
                session,
                method,
                url,
                params=req_params,
                headers=req_headers,
                json_body=json_body,
                data=data,
            )

            if status == 401 and auth_try == 0:
                self._clear_cached_token()
                force_refresh = True
                continue

            if status >= 400:
                self._raise_drive_api_error(status, body)

            if not body.strip():
                return {}
            try:
                parsed = json.loads(body)
            except ValueError as exc:
                raise DriveAPIError(
                    f"Google Drive API returned invalid JSON (HTTP {status}).",
                    status_code=status,
                    response_body=body[:500],
                ) from exc
            if not isinstance(parsed, dict):
                raise DriveAPIError(
                    f"Google Drive API returned unexpected JSON payload (HTTP {status}).",
                    status_code=status,
                    response_body=body[:500],
                )
            return parsed

        raise DriveAPIError("Google Drive API authentication failed after token refresh.")

    def _raise_drive_api_error(self, status: int, body: str) -> None:
        reason, message = _parse_google_error(body)

        if reason == "storageQuotaExceeded" or "storageQuotaExceeded" in body:
            raise DriveAPIError(
                f"Google Drive API error (HTTP {status} storageQuotaExceeded): "
                "Service Accounts do not have personal Google Drive storage quota. "
                "Switch to OAuth2 credentials (GOOGLE_DRIVE_OAUTH_REFRESH_TOKEN, "
                "GOOGLE_CLIENT_ID, GOOGLE_CLIENT_SECRET) for personal Drive folders, "
                "or move the root folder into a Google Workspace Shared Drive.",
                status_code=status,
                reason="storageQuotaExceeded",
                response_body=body[:500],
            )

        if reason == "invalid_grant" or "invalid_grant" in body:
            self._clear_cached_token()
            raise DriveAPIError(
                f"Google Drive API error (HTTP {status} invalid_grant): "
                "OAuth2 token is expired or revoked. Re-authorize and update "
                "GOOGLE_DRIVE_OAUTH_REFRESH_TOKEN.",
                status_code=status,
                reason="invalid_grant",
                response_body=body[:500],
            )

        reason_suffix = f" {reason}" if reason else ""
        raise DriveAPIError(
            f"Google Drive API error (HTTP {status}{reason_suffix}): {message}",
            status_code=status,
            reason=reason,
            response_body=body[:500],
        )

    def _resolve_local_folder(self, folder_id: str) -> Path:
        if self._local_fallback_dir is None:
            raise DriveConfigError("Local fallback directory is not configured.")
        if not isinstance(folder_id, str) or not folder_id.strip():
            raise DriveValidationError("folder_id must be a non-empty string.")
        if "\x00" in folder_id:
            raise DriveValidationError("folder_id contains invalid null byte.")

        root = self._local_fallback_dir.resolve()
        candidate_raw = Path(folder_id)
        candidate = (
            candidate_raw.resolve()
            if candidate_raw.is_absolute()
            else (root / candidate_raw).resolve()
        )
        if not candidate.is_relative_to(root):
            raise DriveValidationError(
                f"Local folder_id escapes fallback directory: {folder_id!r}"
            )
        return candidate

    @staticmethod
    def _write_file_atomic(target_path: Path, data: bytes) -> None:
        target_path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(
            prefix=".tmp_", suffix=".part", dir=str(target_path.parent)
        )
        tmp_path = Path(tmp_name)
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(data)
            os.replace(tmp_path, target_path)
        except BaseException:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
            raise

    async def create_submission_folder(
        self,
        task_id: int | str,
        submission_id: int | str,
        slug: str,
        *,
        date_str: Optional[str] = None,
        public_read: bool = True,
        parent_folder_id: Optional[str] = None,
    ) -> FolderRef:
        """Create a per-submission subfolder under the root (or given parent) folder."""
        self._ensure_enabled()
        folder_name = build_submission_folder_name(
            task_id, submission_id, slug, date_str=date_str
        )

        if self._mode == "local":
            if self._local_fallback_dir is None:
                raise DriveConfigError("Local fallback directory is not configured.")
            base_dir = self._local_fallback_dir
            if parent_folder_id:
                try:
                    maybe_parent = self._resolve_local_folder(parent_folder_id)
                    if maybe_parent.is_dir():
                        base_dir = maybe_parent
                except DriveValidationError:
                    # Ignore remote Drive folder IDs when running in local fallback mode.
                    pass
            folder_path = (base_dir / folder_name).resolve()
            if not folder_path.is_relative_to(self._local_fallback_dir.resolve()):
                raise DriveValidationError("Computed submission folder escapes fallback root.")
            await asyncio.to_thread(folder_path.mkdir, parents=True, exist_ok=True)
            return FolderRef(
                folder_id=str(folder_path),
                name=folder_name,
                web_view_link=folder_path.as_uri(),
                is_local=True,
            )

        parent_clean = (
            parent_folder_id.strip()
            if isinstance(parent_folder_id, str)
            else parent_folder_id
        )
        root_clean = (
            self._root_folder_id.strip()
            if isinstance(self._root_folder_id, str)
            else self._root_folder_id
        )
        effective_parent = parent_clean or root_clean
        if not effective_parent:
            raise DriveConfigError(
                "No Google Drive root/parent folder ID configured "
                "(set GOOGLE_DRIVE_ROOT_FOLDER_ID or pass parent_folder_id)."
            )

        resp = await self._drive_request(
            "POST",
            DRIVE_FILES_URL,
            params={
                "supportsAllDrives": "true",
                "fields": "id,name,webViewLink",
            },
            json_body={
                "name": folder_name,
                "mimeType": "application/vnd.google-apps.folder",
                "parents": [effective_parent],
            },
        )
        folder_id = str(resp.get("id") or "")
        if not folder_id:
            raise DriveAPIError("Google Drive folder creation did not return an id.")

        if public_read:
            await self.set_public_reader(folder_id)

        web_view_link = str(
            resp.get("webViewLink")
            or f"https://drive.google.com/drive/folders/{folder_id}"
        )
        return FolderRef(
            folder_id=folder_id,
            name=str(resp.get("name") or folder_name),
            web_view_link=web_view_link,
            is_local=False,
        )

    async def set_public_reader(self, file_or_folder_id: str) -> None:
        """Grant public read-only permission (anyone with link -> reader)."""
        self._ensure_enabled()
        if not isinstance(file_or_folder_id, str) or not file_or_folder_id.strip():
            raise DriveValidationError("file_or_folder_id must be a non-empty string.")

        if self._mode == "local":
            return

        encoded_id = quote(file_or_folder_id.strip(), safe="")
        await self._drive_request(
            "POST",
            f"{DRIVE_FILES_URL}/{encoded_id}/permissions",
            params={"supportsAllDrives": "true"},
            json_body={"type": "anyone", "role": "reader"},
        )

    async def _upload_file(
        self,
        *,
        folder_id: str,
        target_name: str,
        data: bytes,
        mime_type: str,
    ) -> UploadRef:
        if not isinstance(folder_id, str) or not folder_id.strip():
            raise DriveValidationError("folder_id must be a non-empty string.")

        if self._mode == "local":
            folder_path = self._resolve_local_folder(folder_id)
            file_path = (folder_path / target_name).resolve()
            if not file_path.is_relative_to(folder_path):
                raise DriveValidationError("Target filename escapes submission folder.")
            await asyncio.to_thread(self._write_file_atomic, file_path, data)
            return UploadRef(
                file_id=str(file_path),
                folder_id=str(folder_path),
                name=target_name,
                mime_type=mime_type,
                size_bytes=len(data),
                web_view_link=file_path.as_uri(),
                is_local=True,
            )

        content_type_header, body_bytes = _build_multipart_related(
            metadata={
                "name": target_name,
                "parents": [folder_id.strip()],
                "mimeType": mime_type,
            },
            data=data,
            mime_type=mime_type,
        )
        resp = await self._drive_request(
            "POST",
            DRIVE_UPLOAD_URL,
            params={
                "uploadType": "multipart",
                "supportsAllDrives": "true",
                "fields": "id,name,mimeType,size,webViewLink,parents",
            },
            headers={"Content-Type": content_type_header},
            data=body_bytes,
        )
        file_id = str(resp.get("id") or "")
        if not file_id:
            raise DriveAPIError("Google Drive upload did not return a file id.")

        resp_size_raw = resp.get("size")
        try:
            size_bytes = int(resp_size_raw) if resp_size_raw is not None else len(data)
        except (TypeError, ValueError):
            size_bytes = len(data)

        web_view_link = str(
            resp.get("webViewLink")
            or f"https://drive.google.com/file/d/{file_id}/view"
        )
        return UploadRef(
            file_id=file_id,
            folder_id=folder_id.strip(),
            name=str(resp.get("name") or target_name),
            mime_type=str(resp.get("mimeType") or mime_type),
            size_bytes=size_bytes,
            web_view_link=web_view_link,
            is_local=False,
        )

    async def upload_submission_image(
        self,
        folder_id: str,
        filename: str,
        data: bytes,
        *,
        content_type: Optional[str] = None,
    ) -> UploadRef:
        """Validate and upload a submission image as ``submission_<name>.<ext>``."""
        self._ensure_enabled()
        safe_name, canonical_mime = self.validate_image(
            filename, data, content_type=content_type
        )
        target_name = (
            safe_name
            if safe_name.startswith("submission_")
            else f"submission_{safe_name}"
        )
        return await self._upload_file(
            folder_id=folder_id,
            target_name=target_name,
            data=bytes(data),
            mime_type=canonical_mime,
        )

    async def upload_proof_screenshot(
        self,
        folder_id: str,
        filename: str,
        data: bytes,
        *,
        content_type: Optional[str] = None,
    ) -> UploadRef:
        """Validate and upload a proof screenshot as ``proof_<name>.<ext>``."""
        self._ensure_enabled()
        safe_name, canonical_mime = self.validate_image(
            filename, data, content_type=content_type
        )
        target_name = (
            safe_name if safe_name.startswith("proof_") else f"proof_{safe_name}"
        )
        return await self._upload_file(
            folder_id=folder_id,
            target_name=target_name,
            data=bytes(data),
            mime_type=canonical_mime,
        )
