from __future__ import annotations

import argparse
from dataclasses import dataclass, field
from datetime import datetime, timezone
import json
import logging
import mimetypes
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from typing import Any, Optional
import urllib.error
import urllib.parse
import urllib.request
import uuid

from .infer import (
    InferResult,
    PathSafetyError,
    infer_target_path,
    validate_target_path,
)

logger = logging.getLogger("game_agent.worker")

_LOCALHOST_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_SAFE_TITLE_CHARS_RE = re.compile(r"[^A-Za-z0-9 _.-]+")


class APIRequestError(RuntimeError):
    """Raised when an HTTP call to the bot's AgentAPIServer fails."""

    def __init__(
        self,
        message: str,
        *,
        status_code: Optional[int] = None,
        retryable: bool = True,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.retryable = retryable


class PlacementError(RuntimeError):
    """Raised when placing an asset or capturing a proof screenshot fails."""

    def __init__(self, message: str, *, retryable: bool = False) -> None:
        super().__init__(message)
        self.retryable = retryable


def _normalize_image_extension(ext: str) -> str:
    """Normalize image file extensions for format compatibility checks."""
    normalized = ext.strip().lower()
    if normalized == ".jpeg":
        return ".jpg"
    return normalized


def _validate_extension_match(filename: str, target_path: Path) -> None:
    """Ensure submitted file extension matches target file extension (treating .jpg/.jpeg as equivalent)."""
    submitted_ext = Path(filename).suffix.lower()
    target_ext = target_path.suffix.lower()
    if _normalize_image_extension(submitted_ext) != _normalize_image_extension(target_ext):
        raise PlacementError(
            f"Extension mismatch: submitted file '{filename}' ({submitted_ext or 'none'}) "
            f"cannot overwrite target '{target_path.name}' ({target_ext or 'none'}).",
            retryable=False,
        )


@dataclass
class AgentConfig:
    bot_api_url: str
    api_token: str
    game_dir: Path
    poll_interval_sec: float = 10.0
    asset_dirs: list[str] = field(default_factory=lambda: ["assets"])
    backup_dir: Optional[Path] = None
    default_target_dir: Optional[str] = None
    min_confidence: float = 0.55
    rules: list[dict[str, Any]] = field(default_factory=list)
    screenshot_cmd: list[str] = field(default_factory=list)
    screenshot_timeout_sec: float = 60.0
    dry_run: bool = False
    request_timeout_sec: float = 30.0
    max_backoff_sec: float = 120.0
    pending_limit: int = 10


def load_config(config_path: str | Path, *, dry_run_override: Optional[bool] = None) -> AgentConfig:
    """Load and validate an AgentConfig JSON file."""
    path = Path(config_path)
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError("Config file must contain a JSON object.")

    bot_api_url = str(raw.get("bot_api_url") or "").strip().rstrip("/")
    if not bot_api_url:
        raise ValueError("Config requires 'bot_api_url'.")

    # Prefer config token if set; fall back to AGENT_API_TOKEN env var (or allow env override if config blank).
    api_token = str(raw.get("api_token") or os.environ.get("AGENT_API_TOKEN") or "").strip()
    if not api_token:
        raise ValueError(
            "API token missing: set 'api_token' in config or export AGENT_API_TOKEN."
        )

    game_dir_raw = str(raw.get("game_dir") or "").strip()
    if not game_dir_raw:
        raise ValueError("Config requires 'game_dir'.")
    game_dir = Path(game_dir_raw).expanduser()

    backup_dir_raw = raw.get("backup_dir")
    backup_dir = Path(str(backup_dir_raw)).expanduser() if backup_dir_raw else None

    asset_dirs_raw = raw.get("asset_dirs")
    if asset_dirs_raw is None:
        asset_dirs = ["assets"]
    else:
        asset_dirs = [str(d) for d in asset_dirs_raw]

    screenshot_cmd_raw = raw.get("screenshot_cmd") or []
    if not isinstance(screenshot_cmd_raw, list) or not all(
        isinstance(item, str) for item in screenshot_cmd_raw
    ):
        raise ValueError("'screenshot_cmd' must be a list of strings (argv template).")

    rules_raw = raw.get("rules") or []
    if not isinstance(rules_raw, list):
        raise ValueError("'rules' must be a list of rule objects.")

    dry_run = bool(raw.get("dry_run", False))
    if dry_run_override is not None:
        dry_run = dry_run_override

    cfg = AgentConfig(
        bot_api_url=bot_api_url,
        api_token=api_token,
        game_dir=game_dir,
        poll_interval_sec=max(1.0, float(raw.get("poll_interval_sec", 10.0))),
        asset_dirs=asset_dirs,
        backup_dir=backup_dir,
        default_target_dir=(
            str(raw["default_target_dir"]).strip()
            if raw.get("default_target_dir")
            else None
        ),
        min_confidence=float(raw.get("min_confidence", 0.55)),
        rules=rules_raw,
        screenshot_cmd=list(screenshot_cmd_raw),
        screenshot_timeout_sec=max(1.0, float(raw.get("screenshot_timeout_sec", 60.0))),
        dry_run=dry_run,
        request_timeout_sec=max(1.0, float(raw.get("request_timeout_sec", 30.0))),
        max_backoff_sec=max(5.0, float(raw.get("max_backoff_sec", 120.0))),
        pending_limit=max(1, min(100, int(raw.get("pending_limit", 10)))),
    )

    _warn_if_insecure_url(cfg.bot_api_url)
    return cfg


def _warn_if_insecure_url(bot_api_url: str) -> None:
    parsed = urllib.parse.urlparse(bot_api_url)
    host = (parsed.hostname or "").lower()
    if parsed.scheme == "http" and host not in _LOCALHOST_HOSTS:
        logger.warning(
            "bot_api_url (%s) uses plain HTTP on a non-localhost host (%s). "
            "Use HTTPS or route over a private Tailscale tailnet so AGENT_API_TOKEN "
            "is not sent in plaintext.",
            bot_api_url,
            host or "unknown",
        )


def sanitize_placeholder_text(value: str, *, max_len: int = 120) -> str:
    """Strip unsafe characters from untrusted text before inserting into argv templates."""
    cleaned = _SAFE_TITLE_CHARS_RE.sub(" ", value or "")
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned[:max_len]


def encode_multipart_form_data(
    fields: dict[str, str],
    *,
    file_field: str,
    filename: str,
    file_bytes: bytes,
    content_type: str,
) -> tuple[bytes, str]:
    """Build a standard RFC 7578 multipart/form-data payload using stdlib only."""
    boundary = f"----GameAgentBoundary{uuid.uuid4().hex}"
    body = bytearray()

    for key, value in fields.items():
        body.extend(f"--{boundary}\r\n".encode("utf-8"))
        body.extend(
            f'Content-Disposition: form-data; name="{key}"\r\n\r\n'.encode("utf-8")
        )
        body.extend(value.encode("utf-8"))
        body.extend(b"\r\n")

    safe_name = Path(filename).name.replace('"', "_").replace("\r", "").replace("\n", "")
    body.extend(f"--{boundary}\r\n".encode("utf-8"))
    body.extend(
        (
            f'Content-Disposition: form-data; name="{file_field}"; '
            f'filename="{safe_name}"\r\n'
        ).encode("utf-8")
    )
    body.extend(f"Content-Type: {content_type}\r\n\r\n".encode("utf-8"))
    body.extend(file_bytes)
    body.extend(b"\r\n")
    body.extend(f"--{boundary}--\r\n".encode("utf-8"))

    return bytes(body), f"multipart/form-data; boundary={boundary}"


class BotAPIClient:
    """Stdlib-only HTTP client for the bot's authenticated AgentAPIServer."""

    def __init__(self, base_url: str, token: str, *, timeout: float = 30.0) -> None:
        self.base_url = base_url.rstrip("/")
        self._token = token
        self.timeout = timeout

    def _headers(self, extra: Optional[dict[str, str]] = None) -> dict[str, str]:
        headers = {
            "Authorization": f"Bearer {self._token}",
            "User-Agent": "team-discord-bot-game-agent/1.0",
        }
        if extra:
            headers.update(extra)
        return headers

    def _request(
        self,
        method: str,
        path: str,
        *,
        data: Optional[bytes] = None,
        headers: Optional[dict[str, str]] = None,
    ) -> tuple[int, bytes]:
        url = f"{self.base_url}{path}"
        req = urllib.request.Request(
            url,
            data=data,
            headers=self._headers(headers),
            method=method,
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                return int(resp.status), resp.read()
        except urllib.error.HTTPError as exc:
            err_body = ""
            try:
                err_body = exc.read().decode("utf-8", errors="replace").strip()
            except Exception:
                pass
            retryable = exc.code in {408, 429} or exc.code >= 500
            raise APIRequestError(
                f"HTTP {exc.code} on {method} {path}: {err_body or exc.reason}",
                status_code=exc.code,
                retryable=retryable,
            ) from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise APIRequestError(
                f"Network error on {method} {path}: {exc}",
                status_code=None,
                retryable=True,
            ) from exc

    def health(self) -> dict[str, Any]:
        _, body = self._request("GET", "/api/health")
        return json.loads(body.decode("utf-8"))

    def list_pending(self, limit: int = 10) -> list[dict[str, Any]]:
        _, body = self._request("GET", f"/api/submissions/pending?limit={int(limit)}")
        payload = json.loads(body.decode("utf-8"))
        submissions = payload.get("submissions")
        return submissions if isinstance(submissions, list) else []

    def claim(self, submission_id: int) -> Optional[dict[str, Any]]:
        try:
            _, body = self._request(
                "POST",
                f"/api/submissions/{int(submission_id)}/claim",
                data=b"",
            )
        except APIRequestError as exc:
            if exc.status_code in {404, 409}:
                return None
            raise
        return json.loads(body.decode("utf-8"))

    def download_file(self, submission_id: int) -> bytes:
        _, body = self._request("GET", f"/api/submissions/{int(submission_id)}/file")
        return body

    def upload_proof(
        self,
        submission_id: int,
        proof_path: Optional[Path],
        *,
        inferred_target_path: str,
        confidence: float,
        notes: str = "",
    ) -> dict[str, Any]:
        if proof_path is None:
            body_obj: dict[str, Any] = {
                "inferred_target_path": inferred_target_path,
                "confidence": round(confidence, 4),
            }
            if notes:
                body_obj["notes"] = notes
            payload = json.dumps(body_obj).encode("utf-8")
            _, body = self._request(
                "POST",
                f"/api/submissions/{int(submission_id)}/proof",
                data=payload,
                headers={"Content-Type": "application/json"},
            )
            return json.loads(body.decode("utf-8"))

        proof_bytes = proof_path.read_bytes()
        mime_type = mimetypes.guess_type(proof_path.name)[0] or "image/png"
        fields = {
            "inferred_target_path": inferred_target_path,
            "confidence": f"{confidence:.4f}",
        }
        if notes:
            fields["notes"] = notes

        payload, content_type = encode_multipart_form_data(
            fields,
            file_field="file",
            filename=proof_path.name,
            file_bytes=proof_bytes,
            content_type=mime_type,
        )
        _, body = self._request(
            "POST",
            f"/api/submissions/{int(submission_id)}/proof",
            data=payload,
            headers={"Content-Type": content_type},
        )
        return json.loads(body.decode("utf-8"))

    def report_failure(
        self,
        submission_id: int,
        error: str,
        *,
        retryable: bool = False,
    ) -> dict[str, Any]:
        payload = json.dumps(
            {"error": error[:1000], "retryable": bool(retryable)}
        ).encode("utf-8")
        _, body = self._request(
            "POST",
            f"/api/submissions/{int(submission_id)}/fail",
            data=payload,
            headers={"Content-Type": "application/json"},
        )
        return json.loads(body.decode("utf-8"))


def backup_existing_file(
    target_path: Path,
    game_dir: Path,
    backup_dir: Optional[Path] = None,
) -> Optional[Path]:
    """Back up an existing asset before overwriting it."""
    if not target_path.exists():
        return None

    timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    if backup_dir is not None:
        game_root = game_dir.resolve(strict=False)
        resolved_target = target_path.resolve(strict=False)
        rel = (
            resolved_target.relative_to(game_root)
            if resolved_target.is_relative_to(game_root)
            else Path(target_path.name)
        )
        dest = backup_dir / rel.parent / f"{rel.name}.bak.{timestamp}"
        dest.parent.mkdir(parents=True, exist_ok=True)
    else:
        dest = target_path.with_name(f"{target_path.name}.bak.{timestamp}")

    shutil.copy2(target_path, dest)
    return dest


def atomic_write_bytes(target_path: Path, data: bytes) -> None:
    """Atomically write bytes to `target_path` via a temp file in the same directory."""
    target_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{target_path.name}.",
        suffix=".tmp",
        dir=str(target_path.parent),
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, target_path)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def build_screenshot_argv(
    template: list[str],
    *,
    target_path: Path,
    relative_target_path: str,
    output_path: Path,
    submission_id: int,
    game_dir: Path,
    task_title: str,
) -> list[str]:
    """Expand safe placeholders in an argv command list (never uses a shell)."""
    replacements = {
        "{target_path}": str(target_path),
        "{relative_target_path}": relative_target_path,
        "{output_path}": str(output_path),
        "{submission_id}": str(submission_id),
        "{game_dir}": str(game_dir.resolve(strict=False)),
        "{task_title}": sanitize_placeholder_text(task_title),
    }
    argv: list[str] = []
    for raw_arg in template:
        arg = str(raw_arg)
        for token, value in replacements.items():
            if token in arg:
                arg = arg.replace(token, value)
        argv.append(arg)
    return argv


class GameAgentWorker:
    """Polls the bot API, places submitted images into the local game repo, and uploads proof."""

    def __init__(
        self,
        config: AgentConfig,
        client: Optional[BotAPIClient] = None,
    ) -> None:
        self.config = config
        self.client = client or BotAPIClient(
            config.bot_api_url,
            config.api_token,
            timeout=config.request_timeout_sec,
        )
        self._stop_requested = False

    def request_stop(self) -> None:
        self._stop_requested = True

    def _run_screenshot_hook(
        self,
        *,
        submission_id: int,
        task_title: str,
        target_path: Path,
        relative_target_path: str,
        output_path: Path,
    ) -> Path:
        if not self.config.screenshot_cmd:
            raise PlacementError(
                "screenshot_cmd is not configured in agent config.",
                retryable=False,
            )

        argv = build_screenshot_argv(
            self.config.screenshot_cmd,
            target_path=target_path,
            relative_target_path=relative_target_path,
            output_path=output_path,
            submission_id=submission_id,
            game_dir=self.config.game_dir,
            task_title=task_title,
        )
        logger.info("Running screenshot command for submission %d: %s", submission_id, argv)

        try:
            proc = subprocess.run(
                argv,
                shell=False,
                cwd=str(self.config.game_dir.resolve(strict=False)),
                timeout=self.config.screenshot_timeout_sec,
                capture_output=True,
                text=True,
                check=False,
            )
        except FileNotFoundError as exc:
            raise PlacementError(
                f"Screenshot command executable not found: {argv[0]!r} ({exc})",
                retryable=False,
            ) from exc
        except subprocess.TimeoutExpired as exc:
            raise PlacementError(
                f"Screenshot command timed out after {self.config.screenshot_timeout_sec:.0f}s",
                retryable=True,
            ) from exc
        except OSError as exc:
            raise PlacementError(
                f"Failed to execute screenshot command: {exc}",
                retryable=True,
            ) from exc

        if proc.returncode != 0:
            stderr_snippet = (proc.stderr or proc.stdout or "").strip()[:400]
            raise PlacementError(
                f"Screenshot command exited with code {proc.returncode}: {stderr_snippet}",
                retryable=True,
            )

        if not output_path.is_file() or output_path.stat().st_size == 0:
            raise PlacementError(
                f"Screenshot command succeeded but did not create non-empty proof file at {output_path}",
                retryable=True,
            )

        return output_path

    def _safe_report_failure(
        self,
        submission_id: int,
        error: str,
        *,
        retryable: bool,
    ) -> None:
        logger.error(
            "Submission %d failed (retryable=%s): %s",
            submission_id,
            retryable,
            error,
        )
        try:
            self.client.report_failure(submission_id, error, retryable=retryable)
        except Exception as exc:
            logger.error(
                "Could not report failure for submission %d to bot API: %s",
                submission_id,
                exc,
            )

    def process_submission(self, submission: dict[str, Any]) -> bool:
        """Process a single pending submission. Returns True if handled/placed."""
        submission_id = int(submission["id"])
        task_title = str(submission.get("task_title") or "")
        filename = str(submission.get("filename") or "")

        if self.config.dry_run:
            try:
                result = infer_target_path(task_title, filename, self.config)
            except PathSafetyError as exc:
                logger.warning(
                    "[dry-run] Submission %d (%s) rejected by path safety: %s",
                    submission_id,
                    filename,
                    exc,
                )
                return False
            if result is None:
                logger.info(
                    "[dry-run] Submission %d (%s): no target path inferred.",
                    submission_id,
                    filename,
                )
            else:
                try:
                    _validate_extension_match(filename, result.target_path)
                except PlacementError as exc:
                    logger.warning(
                        "[dry-run] Submission %d (%s) rejected by extension guard: %s",
                        submission_id,
                        filename,
                        exc,
                    )
                    return False
                logger.info(
                    "[dry-run] Submission %d (%s) -> %s (method=%s, confidence=%.2f, rule=%s)",
                    submission_id,
                    filename,
                    result.target_path,
                    result.method,
                    result.confidence,
                    result.matched_rule,
                )
            return True

        claimed = self.client.claim(submission_id)
        if claimed is None:
            logger.info(
                "Submission %d already claimed or unavailable; skipping.",
                submission_id,
            )
            return False

        try:
            # 1. Download original submission bytes
            asset_bytes = self.client.download_file(submission_id)

            # 2. Infer & validate destination path inside game_dir
            infer_result: Optional[InferResult] = infer_target_path(
                task_title,
                filename,
                self.config,
            )
            if infer_result is None:
                raise PlacementError(
                    "Could not infer target path (no matching rule, fuzzy score below "
                    f"{self.config.min_confidence:.2f}, and no default_target_dir configured).",
                    retryable=False,
                )

            game_root = self.config.game_dir.resolve(strict=False)
            target_path = validate_target_path(game_root, infer_result.target_path)
            relative_target_path = target_path.relative_to(game_root).as_posix()

            # Ensure submitted extension matches destination extension before writing
            _validate_extension_match(filename, target_path)

            # 3. Backup any existing file and write atomically
            backup_path = backup_existing_file(
                target_path,
                game_root,
                self.config.backup_dir,
            )
            atomic_write_bytes(target_path, asset_bytes)
            logger.info(
                "Placed submission %d -> %s (method=%s, confidence=%.2f, backup=%s)",
                submission_id,
                relative_target_path,
                infer_result.method,
                infer_result.confidence,
                backup_path,
            )

            # 4. Optionally run screenshot hook and report placed (with or without proof)
            notes_parts = [f"method={infer_result.method}"]
            if infer_result.matched_rule:
                notes_parts.append(f"rule={infer_result.matched_rule}")
            if backup_path is not None:
                notes_parts.append(f"backup={backup_path.name}")

            if self.config.screenshot_cmd:
                with tempfile.TemporaryDirectory(prefix=f"game_agent_sub_{submission_id}_") as tmp_dir:
                    proof_output = Path(tmp_dir) / f"proof_sub_{submission_id}.png"
                    self._run_screenshot_hook(
                        submission_id=submission_id,
                        task_title=task_title,
                        target_path=target_path,
                        relative_target_path=relative_target_path,
                        output_path=proof_output,
                    )
                    self.client.upload_proof(
                        submission_id,
                        proof_output,
                        inferred_target_path=relative_target_path,
                        confidence=infer_result.confidence,
                        notes=", ".join(notes_parts),
                    )
                logger.info(
                    "Uploaded proof screenshot for submission %d (%s).",
                    submission_id,
                    relative_target_path,
                )
            else:
                notes_parts.append("proof=skipped")
                self.client.upload_proof(
                    submission_id,
                    None,
                    inferred_target_path=relative_target_path,
                    confidence=infer_result.confidence,
                    notes=", ".join(notes_parts),
                )
                logger.info(
                    "Reported placement for submission %d (%s) without proof screenshot.",
                    submission_id,
                    relative_target_path,
                )
            return True

        except PathSafetyError as exc:
            self._safe_report_failure(submission_id, f"Path safety error: {exc}", retryable=False)
            return False
        except PlacementError as exc:
            self._safe_report_failure(submission_id, str(exc), retryable=exc.retryable)
            return False
        except APIRequestError as exc:
            self._safe_report_failure(submission_id, str(exc), retryable=exc.retryable)
            return False
        except Exception as exc:
            self._safe_report_failure(
                submission_id,
                f"Unexpected worker error: {exc}",
                retryable=True,
            )
            return False

    def run_once(self) -> int:
        """Poll once and process all returned pending submissions."""
        pending = self.client.list_pending(limit=self.config.pending_limit)
        if not pending:
            logger.debug("No pending submissions.")
            return 0

        processed = 0
        for sub in pending:
            if self._stop_requested:
                break
            if self.process_submission(sub):
                processed += 1
        return processed

    def run_forever(self) -> None:
        """Continuously poll with exponential backoff on transient poll failures."""
        consecutive_failures = 0
        logger.info(
            "Starting GameAgentWorker (api=%s, game_dir=%s, poll=%.1fs, dry_run=%s)",
            self.config.bot_api_url,
            self.config.game_dir,
            self.config.poll_interval_sec,
            self.config.dry_run,
        )

        while not self._stop_requested:
            try:
                self.run_once()
                consecutive_failures = 0
                sleep_sec = self.config.poll_interval_sec
            except Exception as exc:
                consecutive_failures += 1
                sleep_sec = min(
                    self.config.poll_interval_sec * (2 ** min(consecutive_failures, 6)),
                    self.config.max_backoff_sec,
                )
                logger.warning(
                    "Poll cycle failed (attempt %d): %s. Retrying in %.1fs.",
                    consecutive_failures,
                    exc,
                    sleep_sec,
                )

            deadline = time.monotonic() + sleep_sec
            while not self._stop_requested and time.monotonic() < deadline:
                time.sleep(min(0.5, max(0.0, deadline - time.monotonic())))

        logger.info("GameAgentWorker stopped cleanly.")


def _parse_args(argv: Optional[list[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="python -m game_agent.worker",
        description="Local PC game asset placement worker for team-discord-bot.",
    )
    parser.add_argument(
        "--config",
        required=True,
        help="Path to the agent JSON config file (see game_agent/config.example.json).",
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="Run a single poll/process cycle and exit.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Log inferred target paths without claiming, writing files, or uploading proof.",
    )
    parser.add_argument(
        "--log-level",
        default="INFO",
        choices=["DEBUG", "INFO", "WARNING", "ERROR"],
        help="Logging verbosity (default: INFO).",
    )
    return parser.parse_args(argv)


def main(argv: Optional[list[str]] = None) -> int:
    args = _parse_args(argv)
    logging.basicConfig(
        level=getattr(logging, args.log_level),
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )

    try:
        config = load_config(
            args.config,
            dry_run_override=True if args.dry_run else None,
        )
    except Exception as exc:
        logger.error("Failed to load config %s: %s", args.config, exc)
        return 2

    worker = GameAgentWorker(config)

    def _handle_signal(signum: int, _frame: Any) -> None:
        logger.info("Received signal %d; stopping after current step...", signum)
        worker.request_stop()

    signal.signal(signal.SIGINT, _handle_signal)
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, _handle_signal)

    if args.once:
        try:
            worker.run_once()
        except Exception as exc:
            logger.error("Single poll cycle failed: %s", exc)
            return 1
        return 0

    worker.run_forever()
    return 0


if __name__ == "__main__":
    sys.exit(main())
