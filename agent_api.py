from __future__ import annotations

import hmac
import inspect
import logging
import mimetypes
from pathlib import Path
import re
from typing import Any, Awaitable, Callable, Mapping, Optional
import xml.etree.ElementTree as ET

from aiohttp import web

logger = logging.getLogger(__name__)

ALLOWED_IMAGE_EXTENSIONS: dict[str, str] = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
    ".svg": "image/svg+xml",
}

_SAFE_FILENAME_RE = re.compile(r"[^A-Za-z0-9._-]+")
_FILE_STREAM_CHUNK_BYTES = 64 * 1024
_SVG_FORBIDDEN_DECL_RE = re.compile(r"<!\s*(?:doctype|entity)\b", re.IGNORECASE)
_SVG_FORBIDDEN_TAGS = frozenset(
    {"script", "foreignobject", "iframe", "object", "embed", "link"}
)
_SVG_URI_ATTRS = frozenset({"href", "src"})
_SVG_FORBIDDEN_URI_SCHEMES = ("javascript:", "vbscript:", "data:text/html")
_ASCII_CTRL_WS_RE = re.compile(r"[\x00-\x20]+")


def _xml_local_name(name: str) -> str:
    if "}" in name:
        name = name.rsplit("}", 1)[1]
    if ":" in name:
        name = name.rsplit(":", 1)[1]
    return name.lower()


def _row_to_dict(row: Any) -> dict[str, Any]:
    if isinstance(row, dict):
        return dict(row)
    return dict(row)


def _sanitize_header_filename(filename: str) -> str:
    base = Path(filename or "submission").name
    cleaned = _SAFE_FILENAME_RE.sub("_", base).strip("._")
    return cleaned or "submission"


def _fallback_validate_image(
    filename: str,
    data: bytes,
    content_type: Optional[str] = None,
    max_bytes: int = 10 * 1024 * 1024,
) -> tuple[str, str]:
    """Fallback image validator used only if `drive` does not expose `validate_image`."""
    if not data:
        raise ValueError("Image file is empty.")
    if len(data) > max_bytes:
        raise ValueError(f"Image exceeds max size of {max_bytes} bytes.")

    base = Path(filename or "").name
    ext = Path(base).suffix.lower()
    if ext not in ALLOWED_IMAGE_EXTENSIONS:
        raise ValueError(
            f"Unsupported image extension '{ext}'. Allowed: PNG, JPEG, WebP, GIF, SVG."
        )

    canonical_mime = ALLOWED_IMAGE_EXTENSIONS[ext]
    if ext == ".png":
        if not data.startswith(b"\x89PNG\r\n\x1a\n"):
            raise ValueError("File content does not match PNG signature.")
    elif ext in {".jpg", ".jpeg"}:
        if not data.startswith(b"\xff\xd8\xff"):
            raise ValueError("File content does not match JPEG signature.")
    elif ext == ".gif":
        if not (data.startswith(b"GIF87a") or data.startswith(b"GIF89a")):
            raise ValueError("File content does not match GIF signature.")
    elif ext == ".webp":
        if not (len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP"):
            raise ValueError("File content does not match WebP signature.")
    elif ext == ".svg":
        if b"\x00" in data:
            raise ValueError("SVG file contains invalid null byte.")
        try:
            text = data.decode("utf-8-sig")
        except UnicodeDecodeError as exc:
            raise ValueError("SVG file must be valid UTF-8.") from exc
        if _SVG_FORBIDDEN_DECL_RE.search(text):
            raise ValueError("SVG file must not contain DOCTYPE or ENTITY declarations.")
        try:
            root = ET.fromstring(text)
        except ET.ParseError as exc:
            raise ValueError(f"SVG file is not valid XML: {exc}") from exc
        if _xml_local_name(root.tag) != "svg":
            raise ValueError("SVG file root element must be <svg>.")
        for elem in root.iter():
            tag_local = _xml_local_name(elem.tag)
            if tag_local in _SVG_FORBIDDEN_TAGS:
                raise ValueError(f"SVG file contains disallowed element <{tag_local}>.")
            for attr_name, attr_val in elem.attrib.items():
                attr_local = _xml_local_name(attr_name)
                if attr_local.startswith("on"):
                    raise ValueError(
                        f"SVG file contains disallowed event handler attribute {attr_name!r}."
                    )
                if attr_local in _SVG_URI_ATTRS:
                    normalized_uri = _ASCII_CTRL_WS_RE.sub("", attr_val).lower()
                    if normalized_uri.startswith(_SVG_FORBIDDEN_URI_SCHEMES):
                        raise ValueError(
                            f"SVG file contains disallowed URI scheme in {attr_name!r}."
                        )

    safe_stem = _SAFE_FILENAME_RE.sub("_", Path(base).stem).strip("._") or "proof"
    return f"{safe_stem}{ext}", canonical_mime


def _is_validation_error(exc: Exception) -> bool:
    if isinstance(exc, ValueError):
        return True
    cls_names = {cls.__name__ for cls in type(exc).__mro__}
    return "DriveValidationError" in cls_names


def _serialize_submission(row: Any) -> dict[str, Any]:
    data = _row_to_dict(row)
    return {
        "id": data.get("id"),
        "guild_id": data.get("guild_id"),
        "channel_id": data.get("channel_id"),
        "task_id": data.get("task_id"),
        "task_title": data.get("task_title"),
        "submitter_id": data.get("submitter_id"),
        "filename": data.get("filename"),
        "content_type": data.get("content_type"),
        "file_size": data.get("file_size"),
        "notes": data.get("notes"),
        "original_url": data.get("original_url"),
        "drive_folder_id": data.get("drive_folder_id"),
        "drive_folder_url": data.get("drive_folder_url"),
        "drive_file_id": data.get("drive_file_id"),
        "drive_file_url": data.get("drive_file_url"),
        "proof_drive_file_id": data.get("proof_drive_file_id"),
        "proof_drive_url": data.get("proof_drive_url"),
        "inferred_target_path": data.get("inferred_target_path"),
        "placement_attempts": data.get("placement_attempts", 0),
        "placement_error": data.get("placement_error"),
        "game_placement_status": data.get("game_placement_status"),
        "review_status": data.get("review_status"),
        "created_at": data.get("created_at"),
        "updated_at": data.get("updated_at"),
        "placed_at": data.get("placed_at"),
    }


class AgentAPIServer:
    """Lightweight authenticated HTTP API for the local PC game placement agent."""

    def __init__(
        self,
        db: Any,
        drive: Any,
        *,
        host: str = "127.0.0.1",
        port: int = 8787,
        token: str,
        on_submission_updated: Optional[Callable[[int], Awaitable[Any] | Any]] = None,
        max_proof_bytes: int = 10 * 1024 * 1024,
    ) -> None:
        if not token or not isinstance(token, str) or not token.strip():
            raise ValueError("AgentAPIServer requires a non-empty bearer token.")
        if max_proof_bytes <= 0:
            raise ValueError("max_proof_bytes must be positive.")

        self.db = db
        self.drive = drive
        self.host = host
        self.port = int(port)
        self._token = token
        self.on_submission_updated = on_submission_updated
        self.max_proof_bytes = int(max_proof_bytes)

        self._app: Optional[web.Application] = None
        self._runner: Optional[web.AppRunner] = None
        self._site: Optional[web.TCPSite] = None

    @property
    def is_running(self) -> bool:
        return self._runner is not None

    def create_app(self) -> web.Application:
        """Build and return the aiohttp Application (also usable directly in tests)."""
        # Allow modest multipart metadata headroom above max_proof_bytes;
        # the proof file field itself is strictly enforced against max_proof_bytes.
        client_max_size = self.max_proof_bytes + (1024 * 1024)
        app = web.Application(
            middlewares=[self._auth_middleware],
            client_max_size=client_max_size,
        )
        app.router.add_get("/api/health", self._handle_health)
        app.router.add_get("/api/submissions/pending", self._handle_pending)
        app.router.add_post("/api/submissions/{id}/claim", self._handle_claim)
        app.router.add_get("/api/submissions/{id}/file", self._handle_file)
        app.router.add_post("/api/submissions/{id}/proof", self._handle_proof)
        app.router.add_post("/api/submissions/{id}/fail", self._handle_fail)
        return app

    async def start(self) -> None:
        """Start listening on host:port."""
        if self._runner is not None:
            return
        if self.host == "0.0.0.0":
            logger.warning(
                "AgentAPIServer binding to 0.0.0.0:%d; ensure traffic is protected "
                "behind Tailscale or an HTTPS reverse proxy.",
                self.port,
            )
        self._app = self.create_app()
        self._runner = web.AppRunner(self._app, access_log=None)
        try:
            await self._runner.setup()
            self._site = web.TCPSite(self._runner, host=self.host, port=self.port)
            await self._site.start()
        except Exception:
            await self.stop()
            raise
        logger.info("AgentAPIServer listening on http://%s:%d", self.host, self.port)

    async def stop(self) -> None:
        """Stop the HTTP server cleanly."""
        if self._runner is None:
            return
        try:
            await self._runner.cleanup()
        finally:
            self._site = None
            self._runner = None
            self._app = None
            logger.info("AgentAPIServer stopped.")

    # ------------------------------------------------------------------
    # Middleware & Helpers
    # ------------------------------------------------------------------

    @web.middleware
    async def _auth_middleware(
        self,
        request: web.Request,
        handler: Callable[[web.Request], Awaitable[web.StreamResponse]],
    ) -> web.StreamResponse:
        auth_header = request.headers.get("Authorization", "")
        scheme, sep, provided = auth_header.partition(" ")
        if (
            not sep
            or scheme.lower() != "bearer"
            or not provided
            or not hmac.compare_digest(
                provided.encode("utf-8"),
                self._token.encode("utf-8"),
            )
        ):
            return web.json_response(
                {"error": "Unauthorized"},
                status=401,
                headers={"WWW-Authenticate": "Bearer"},
            )
        return await handler(request)

    def _parse_submission_id(self, request: web.Request) -> Optional[int]:
        raw = request.match_info.get("id", "")
        try:
            sub_id = int(raw)
        except (TypeError, ValueError):
            return None
        return sub_id if sub_id > 0 else None

    async def _notify_updated(self, submission_id: int) -> None:
        if self.on_submission_updated is None:
            return
        try:
            result = self.on_submission_updated(submission_id)
            if inspect.isawaitable(result):
                await result
        except Exception:
            logger.exception(
                "on_submission_updated callback failed for submission %d",
                submission_id,
            )

    def _drive_status(self) -> tuple[bool, str]:
        if self.drive is None:
            return False, "disabled"
        status_fn = getattr(self.drive, "status", None)
        if not callable(status_fn):
            return False, "disabled"
        status = status_fn()
        enabled = bool(getattr(status, "enabled", False))
        mode = str(getattr(status, "mode", "disabled"))
        return enabled, mode

    def _validate_proof_image(
        self,
        filename: str,
        data: bytes,
        content_type: Optional[str],
    ) -> tuple[str, str]:
        validator = getattr(self.drive, "validate_image", None) if self.drive else None
        if callable(validator):
            return validator(filename, data, content_type=content_type)
        return _fallback_validate_image(
            filename,
            data,
            content_type=content_type,
            max_bytes=self.max_proof_bytes,
        )

    # ------------------------------------------------------------------
    # Route Handlers
    # ------------------------------------------------------------------

    async def _handle_health(self, request: web.Request) -> web.Response:
        _, drive_mode = self._drive_status()
        return web.json_response({"ok": True, "drive_mode": drive_mode})

    async def _handle_pending(self, request: web.Request) -> web.Response:
        raw_limit = request.query.get("limit", "10")
        try:
            limit = int(raw_limit)
        except ValueError:
            return web.json_response({"error": "Invalid limit parameter"}, status=400)
        if limit <= 0:
            return web.json_response({"error": "limit must be positive"}, status=400)
        limit = min(limit, 100)

        requeue_fn = getattr(self.db, "requeue_stale_processing_submissions", None)
        if callable(requeue_fn):
            requeue_fn()

        rows = self.db.list_pending_placement_submissions(limit)
        submissions = [_serialize_submission(r) for r in rows]
        return web.json_response({"submissions": submissions})

    async def _handle_claim(self, request: web.Request) -> web.Response:
        submission_id = self._parse_submission_id(request)
        if submission_id is None:
            return web.json_response({"error": "Invalid submission id"}, status=400)

        existing = self.db.get_submission(submission_id)
        if existing is None:
            return web.json_response({"error": "Submission not found"}, status=404)

        claimed = self.db.claim_submission_for_placement(submission_id)
        if not claimed:
            current = self.db.get_submission(submission_id)
            if current is None:
                return web.json_response({"error": "Submission not found"}, status=404)
            current_dict = _row_to_dict(current)
            return web.json_response(
                {
                    "error": "Submission already claimed or not queued",
                    "game_placement_status": current_dict.get("game_placement_status"),
                },
                status=409,
            )

        updated = self.db.get_submission(submission_id)
        return web.json_response(
            {
                "ok": True,
                "submission": _serialize_submission(updated) if updated else {"id": submission_id},
            }
        )

    async def _handle_file(self, request: web.Request) -> web.StreamResponse:
        submission_id = self._parse_submission_id(request)
        if submission_id is None:
            return web.json_response({"error": "Invalid submission id"}, status=400)

        sub = self.db.get_submission(submission_id)
        if sub is None:
            return web.json_response({"error": "Submission not found"}, status=404)

        sub_dict = _row_to_dict(sub)
        local_path_raw = sub_dict.get("local_path")
        if not local_path_raw:
            return web.json_response(
                {
                    "error": "Submission file is not available locally",
                    "drive_file_url": sub_dict.get("drive_file_url"),
                    "original_url": sub_dict.get("original_url"),
                },
                status=404,
            )

        local_path = Path(str(local_path_raw))
        if not local_path.is_file():
            return web.json_response(
                {
                    "error": "Submission local file is missing on disk",
                    "drive_file_url": sub_dict.get("drive_file_url"),
                    "original_url": sub_dict.get("original_url"),
                },
                status=404,
            )

        filename = _sanitize_header_filename(
            str(sub_dict.get("filename") or local_path.name)
        )
        content_type = (
            sub_dict.get("content_type")
            or mimetypes.guess_type(filename)[0]
            or "application/octet-stream"
        )
        file_size = local_path.stat().st_size

        response = web.StreamResponse(
            status=200,
            headers={
                "Content-Type": str(content_type),
                "Content-Disposition": f'attachment; filename="{filename}"',
                "Content-Length": str(file_size),
                "X-Content-Type-Options": "nosniff",
            },
        )
        await response.prepare(request)
        with local_path.open("rb") as fh:
            while True:
                chunk = fh.read(_FILE_STREAM_CHUNK_BYTES)
                if not chunk:
                    break
                await response.write(chunk)
        await response.write_eof()
        return response

    async def _handle_proof(self, request: web.Request) -> web.Response:
        submission_id = self._parse_submission_id(request)
        if submission_id is None:
            return web.json_response({"error": "Invalid submission id"}, status=400)

        sub = self.db.get_submission(submission_id)
        if sub is None:
            return web.json_response({"error": "Submission not found"}, status=404)
        sub_dict = _row_to_dict(sub)
        if sub_dict.get("game_placement_status") != "processing":
            return web.json_response(
                {
                    "error": "Submission is not in processing state",
                    "game_placement_status": sub_dict.get("game_placement_status"),
                },
                status=409,
            )

        file_bytes: Optional[bytes] = None
        file_filename = "proof.png"
        file_content_type: Optional[str] = None
        inferred_target_path: Optional[str] = None
        confidence: Optional[float] = None
        notes: Optional[str] = None

        if request.content_type.startswith("application/json"):
            try:
                body = await request.json()
            except Exception as exc:
                return web.json_response(
                    {"error": f"Invalid JSON payload: {exc}"},
                    status=400,
                )
            if not isinstance(body, dict):
                return web.json_response(
                    {"error": "JSON body must be an object"},
                    status=400,
                )
            raw_path = body.get("inferred_target_path")
            if raw_path is not None:
                text = str(raw_path).strip()
                inferred_target_path = text[:1024] if text else None
            raw_conf = body.get("confidence")
            if raw_conf is not None and raw_conf != "":
                try:
                    confidence = float(raw_conf)
                except (TypeError, ValueError):
                    return web.json_response(
                        {"error": "confidence must be a numeric value"},
                        status=400,
                    )
            raw_notes = body.get("notes")
            if raw_notes is not None:
                text = str(raw_notes).strip()
                notes = text[:2000] if text else None
        elif request.content_type.startswith("multipart/"):
            try:
                reader = await request.multipart()
            except Exception as exc:
                return web.json_response(
                    {"error": f"Invalid multipart payload: {exc}"},
                    status=400,
                )

            while True:
                part = await reader.next()
                if part is None:
                    break
                name = part.name
                if name == "file":
                    file_filename = part.filename or "proof.png"
                    file_content_type = part.headers.get("Content-Type")
                    buf = bytearray()
                    while True:
                        chunk = await part.read_chunk(size=_FILE_STREAM_CHUNK_BYTES)
                        if not chunk:
                            break
                        buf.extend(chunk)
                        if len(buf) > self.max_proof_bytes:
                            return web.json_response(
                                {
                                    "error": (
                                        f"Proof file exceeds max size of "
                                        f"{self.max_proof_bytes} bytes"
                                    )
                                },
                                status=413,
                            )
                    file_bytes = bytes(buf)
                elif name == "inferred_target_path":
                    text = (await part.text()).strip()
                    inferred_target_path = text[:1024] if text else None
                elif name == "confidence":
                    raw_conf = (await part.text()).strip()
                    if raw_conf:
                        try:
                            confidence = float(raw_conf)
                        except ValueError:
                            return web.json_response(
                                {"error": "confidence must be a numeric value"},
                                status=400,
                            )
                elif name == "notes":
                    text = (await part.text()).strip()
                    notes = text[:2000] if text else None
                else:
                    # Drain any unknown multipart fields cleanly.
                    await part.read()
        else:
            return web.json_response(
                {"error": "Expected multipart/form-data or application/json request"},
                status=400,
            )

        proof_drive_file_id: Optional[str] = None
        proof_drive_url: Optional[str] = None
        drive_folder_id = sub_dict.get("drive_folder_id")
        drive_enabled, _ = self._drive_status()

        if file_bytes:
            try:
                safe_filename, canonical_mime = self._validate_proof_image(
                    file_filename,
                    file_bytes,
                    file_content_type,
                )
            except Exception as exc:
                if _is_validation_error(exc):
                    return web.json_response({"error": str(exc)}, status=400)
                raise

            if drive_folder_id and drive_enabled:
                try:
                    upload_ref = await self.drive.upload_proof_screenshot(
                        str(drive_folder_id),
                        safe_filename,
                        file_bytes,
                        content_type=canonical_mime,
                    )
                    proof_drive_file_id = getattr(upload_ref, "file_id", None)
                    proof_drive_url = getattr(upload_ref, "web_view_link", None)
                except Exception as exc:
                    logger.exception(
                        "Drive proof upload failed for submission %d",
                        submission_id,
                    )
                    return web.json_response(
                        {"error": f"Failed to upload proof screenshot to Drive: {exc}"},
                        status=502,
                    )

        self.db.mark_submission_placed(
            submission_id,
            proof_drive_file_id=proof_drive_file_id,
            proof_drive_url=proof_drive_url,
            inferred_target_path=inferred_target_path,
        )
        await self._notify_updated(submission_id)

        return web.json_response(
            {
                "ok": True,
                "submission_id": submission_id,
                "game_placement_status": "placed",
                "inferred_target_path": inferred_target_path,
                "confidence": confidence,
                "notes": notes,
                "proof_drive_file_id": proof_drive_file_id,
                "proof_drive_url": proof_drive_url,
            }
        )

    async def _handle_fail(self, request: web.Request) -> web.Response:
        submission_id = self._parse_submission_id(request)
        if submission_id is None:
            return web.json_response({"error": "Invalid submission id"}, status=400)

        sub = self.db.get_submission(submission_id)
        if sub is None:
            return web.json_response({"error": "Submission not found"}, status=404)
        sub_dict = _row_to_dict(sub)
        if sub_dict.get("game_placement_status") != "processing":
            return web.json_response(
                {
                    "error": "Submission is not in processing state",
                    "game_placement_status": sub_dict.get("game_placement_status"),
                },
                status=409,
            )

        try:
            payload = await request.json()
        except Exception:
            return web.json_response({"error": "Invalid JSON body"}, status=400)

        if not isinstance(payload, Mapping):
            return web.json_response({"error": "JSON body must be an object"}, status=400)

        error_msg = str(payload.get("error") or "Placement failed").strip()[:1000]
        if not error_msg:
            error_msg = "Placement failed"
        retryable = bool(payload.get("retryable", False))

        new_status = self.db.mark_submission_placement_failed(
            submission_id,
            error_msg,
            retryable=retryable,
        )
        await self._notify_updated(submission_id)

        return web.json_response(
            {
                "ok": True,
                "submission_id": submission_id,
                "game_placement_status": new_status,
                "error": error_msg,
                "retryable": retryable,
            }
        )
