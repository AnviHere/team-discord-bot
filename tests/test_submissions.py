from __future__ import annotations

import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import aiohttp
from aiohttp.test_utils import TestClient, TestServer

from agent_api import AgentAPIServer
from db import Database
from drive_service import (
    DRIVE_FILES_URL,
    DRIVE_UPLOAD_URL,
    MAX_SLUG_LENGTH,
    OAUTH2_TOKEN_URL,
    DriveAPIError,
    DriveConfigError,
    DriveService,
    DriveValidationError,
    build_submission_folder_name,
    validate_image,
)
from game_agent.infer import (
    PathSafetyError,
    infer_target_path,
    sanitize_filename,
    validate_target_path,
)

VALID_PNG = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
VALID_JPEG = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00"
VALID_WEBP = b"RIFF\x18\x00\x00\x00WEBPVP8 \x0c\x00\x00\x00"
VALID_GIF = b"GIF89a\x01\x00\x01\x00\x80\x00\x00\x00\x00\x00\xff\xff\xff"
VALID_SVG = b'<svg xmlns="http://www.w3.org/2000/svg" width="16" height="16"></svg>'

_DRIVE_ENV_KEYS = (
    "GOOGLE_DRIVE_ROOT_FOLDER_ID",
    "GOOGLE_DRIVE_OAUTH_REFRESH_TOKEN",
    "GOOGLE_CLIENT_ID",
    "GOOGLE_CLIENT_SECRET",
    "GOOGLE_DRIVE_CREDENTIALS_JSON",
    "GOOGLE_DRIVE_CREDENTIALS_FILE",
    "GOOGLE_DRIVE_LOCAL_FALLBACK_DIR",
    "GOOGLE_DRIVE_MAX_BYTES",
)


class _FakeHTTPResponse:
    def __init__(
        self,
        status: int,
        body: str | dict,
        headers: dict[str, str] | None = None,
    ) -> None:
        self.status = status
        self._body = json.dumps(body) if isinstance(body, dict) else body
        self.headers = headers or {}

    async def text(self) -> str:
        return self._body

    async def __aenter__(self) -> _FakeHTTPResponse:
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        return None


class _FakeHTTPSession:
    def __init__(self, responses: list[_FakeHTTPResponse]) -> None:
        self._responses = list(responses)
        self.calls: list[dict] = []
        self.closed = False

    def request(self, method: str, url: str, **kwargs) -> _FakeHTTPResponse:
        self.calls.append({"method": method, "url": url, "kwargs": kwargs})
        if not self._responses:
            raise AssertionError(f"Unexpected HTTP request: {method} {url}")
        return self._responses.pop(0)

    async def close(self) -> None:
        self.closed = True


class SubmissionDatabaseTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Database(Path(self.tmp.name) / "test.db")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _create_sample_submission(self, **overrides) -> int:
        kwargs = {
            "guild_id": 100,
            "channel_id": 200,
            "task_title": "Hero Idle Sprite",
            "submitter_id": 300,
            "filename": "hero_idle.png",
            "content_type": "image/png",
            "file_size": len(VALID_PNG),
            "notes": "First draft",
        }
        kwargs.update(overrides)
        return self.db.create_submission(**kwargs)

    def test_guild_admins_crud(self) -> None:
        self.assertFalse(self.db.is_guild_admin(1, 42))
        self.assertEqual(self.db.list_guild_admins(1), [])

        self.assertTrue(self.db.add_guild_admin(1, 42, added_by=99))
        self.assertFalse(self.db.add_guild_admin(1, 42, added_by=100))
        self.assertTrue(self.db.add_guild_admin(1, 10, added_by=99))
        self.assertTrue(self.db.add_guild_admin(2, 42, added_by=88))

        self.assertTrue(self.db.is_guild_admin(1, 42))
        self.assertTrue(self.db.is_guild_admin(1, 10))
        self.assertFalse(self.db.is_guild_admin(2, 10))

        admins_g1 = self.db.list_guild_admins(1)
        self.assertEqual([a["user_id"] for a in admins_g1], [10, 42])
        self.assertEqual({a["added_by"] for a in admins_g1}, {99})

        self.assertTrue(self.db.remove_guild_admin(1, 42))
        self.assertFalse(self.db.remove_guild_admin(1, 42))
        self.assertFalse(self.db.is_guild_admin(1, 42))
        self.assertTrue(self.db.is_guild_admin(2, 42))
        self.assertEqual([a["user_id"] for a in self.db.list_guild_admins(1)], [10])

    def test_guild_configs_upserts_preserve_other_fields(self) -> None:
        self.assertIsNone(self.db.get_guild_config(10))

        self.db.set_guild_notification_channel(10, 555)
        cfg = self.db.get_guild_config(10)
        self.assertIsNotNone(cfg)
        self.assertEqual(cfg["notification_channel_id"], 555)
        self.assertIsNone(cfg["drive_root_folder_id"])

        self.db.set_guild_drive_root_folder(10, "  root_folder_abc  ")
        cfg = self.db.get_guild_config(10)
        self.assertEqual(cfg["notification_channel_id"], 555)
        self.assertEqual(cfg["drive_root_folder_id"], "root_folder_abc")

        self.db.set_guild_notification_channel(10, 777)
        cfg = self.db.get_guild_config(10)
        self.assertEqual(cfg["notification_channel_id"], 777)
        self.assertEqual(cfg["drive_root_folder_id"], "root_folder_abc")

        self.db.set_guild_drive_root_folder(10, "   ")
        cfg = self.db.get_guild_config(10)
        self.assertEqual(cfg["notification_channel_id"], 777)
        self.assertIsNone(cfg["drive_root_folder_id"])

        self.db.set_guild_notification_channel(10, None)
        cfg = self.db.get_guild_config(10)
        self.assertIsNone(cfg["notification_channel_id"])
        self.assertIsNone(cfg["drive_root_folder_id"])

    def test_submissions_create_get_list_and_ref_updates(self) -> None:
        self.assertIsNone(self.db.get_submission(9999))

        s1 = self._create_sample_submission(filename="a.png")
        s2 = self._create_sample_submission(filename="b.png")
        s3 = self._create_sample_submission(guild_id=999, filename="other_guild.png")

        row = self.db.get_submission(s1)
        self.assertIsNotNone(row)
        self.assertEqual(row["guild_id"], 100)
        self.assertEqual(row["filename"], "a.png")
        self.assertEqual(row["game_placement_status"], "queued")
        self.assertEqual(row["review_status"], "pending_review")
        self.assertEqual(row["placement_attempts"], 0)

        # Update drive refs in two partial calls to ensure COALESCE preserves fields.
        self.assertTrue(
            self.db.update_submission_drive(
                s1,
                drive_folder_id="fld_1",
                drive_folder_url="https://drive.google.com/drive/folders/fld_1",
                local_path="/tmp/a.png",
            )
        )
        self.assertTrue(
            self.db.update_submission_drive(
                s1,
                drive_file_id="file_1",
                drive_file_url="https://drive.google.com/file/d/file_1/view",
            )
        )
        self.assertFalse(self.db.update_submission_drive(9999, drive_file_id="x"))

        row = self.db.get_submission(s1)
        self.assertEqual(row["drive_folder_id"], "fld_1")
        self.assertEqual(row["drive_folder_url"], "https://drive.google.com/drive/folders/fld_1")
        self.assertEqual(row["drive_file_id"], "file_1")
        self.assertEqual(row["drive_file_url"], "https://drive.google.com/file/d/file_1/view")
        self.assertEqual(row["local_path"], "/tmp/a.png")

        # Update notification refs.
        self.assertTrue(self.db.update_submission_notification(s1, channel_id=888, message_id=999))
        self.assertFalse(self.db.update_submission_notification(9999, channel_id=1, message_id=2))
        row = self.db.get_submission(s1)
        self.assertEqual(row["discord_notification_channel_id"], 888)
        self.assertEqual(row["discord_notification_msg_id"], 999)

        # Filter by guild and review_status.
        self.db.review_submission(s1, status="approved", admin_id=50, review_note="LGTM")
        all_g100 = self.db.list_submissions_for_guild(100)
        self.assertEqual([r["id"] for r in all_g100], [s2, s1])
        self.assertNotIn(s3, [r["id"] for r in all_g100])

        pending_g100 = self.db.list_submissions_for_guild(100, review_status="pending_review")
        self.assertEqual([r["id"] for r in pending_g100], [s2])

        approved_g100 = self.db.list_submissions_for_guild(100, review_status="approved")
        self.assertEqual([r["id"] for r in approved_g100], [s1])

        limited = self.db.list_submissions_for_guild(100, limit=1)
        self.assertEqual(len(limited), 1)

    def test_atomic_claim_submission_for_placement(self) -> None:
        sub_id = self._create_sample_submission()

        # Unapproved (pending_review) submissions are excluded from dev placement queue
        self.assertEqual(self.db.list_pending_placement_submissions(), [])
        self.assertFalse(self.db.claim_submission_for_placement(sub_id))

        # After Art Admin approves (pending_dev), it becomes claimable
        self.db.review_submission(sub_id, status="pending_dev", admin_id=999)
        self.assertEqual([r["id"] for r in self.db.list_pending_placement_submissions()], [sub_id])
        self.assertTrue(self.db.claim_submission_for_placement(sub_id))
        self.assertFalse(self.db.claim_submission_for_placement(sub_id))

        sub = self.db.get_submission(sub_id)
        self.assertEqual(sub["game_placement_status"], "processing")
        self.assertEqual(sub["placement_attempts"], 1)
        self.assertEqual(self.db.list_pending_placement_submissions(), [])

    def test_requeue_stale_processing_submissions(self) -> None:
        stale_id = self._create_sample_submission(filename="stale.png")
        fresh_id = self._create_sample_submission(filename="fresh.png")
        self.db.review_submission(stale_id, status="pending_dev", admin_id=999)
        self.db.review_submission(fresh_id, status="pending_dev", admin_id=999)

        self.assertTrue(self.db.claim_submission_for_placement(stale_id))
        self.assertTrue(self.db.claim_submission_for_placement(fresh_id))

        with self.db.connect() as conn:
            conn.execute(
                "UPDATE submissions SET updated_at = datetime('now', '-30 minutes') WHERE id = ?",
                (stale_id,),
            )

        requeued = self.db.requeue_stale_processing_submissions(max_age_minutes=15)
        self.assertEqual(requeued, 1)
        self.assertEqual(self.db.get_submission(stale_id)["game_placement_status"], "queued")
        self.assertEqual(self.db.get_submission(fresh_id)["game_placement_status"], "processing")

    def test_mark_submission_placed(self) -> None:
        sub_id = self._create_sample_submission()
        self.db.review_submission(sub_id, status="pending_dev", admin_id=999)
        self.assertTrue(self.db.claim_submission_for_placement(sub_id))
        self.db.mark_submission_placement_failed(sub_id, "temporary glitch", retryable=True)
        self.assertTrue(self.db.claim_submission_for_placement(sub_id))

        self.assertTrue(
            self.db.mark_submission_placed(
                sub_id,
                proof_drive_file_id="proof_123",
                proof_drive_url="https://drive.google.com/file/d/proof_123/view",
                inferred_target_path="assets/characters/hero_idle.png",
            )
        )
        self.assertFalse(self.db.mark_submission_placed(99999, proof_drive_file_id="x"))

        sub = self.db.get_submission(sub_id)
        self.assertEqual(sub["game_placement_status"], "placed")
        self.assertEqual(sub["proof_drive_file_id"], "proof_123")
        self.assertEqual(sub["proof_drive_url"], "https://drive.google.com/file/d/proof_123/view")
        self.assertEqual(sub["inferred_target_path"], "assets/characters/hero_idle.png")
        self.assertIsNone(sub["placement_error"])
        self.assertIsNotNone(sub["placed_at"])

    def test_mark_submission_placement_failed_retries_then_fails(self) -> None:
        sub_id = self._create_sample_submission()
        self.db.review_submission(sub_id, status="pending_dev", admin_id=999)

        # Attempt 1 -> retryable -> queued
        self.assertTrue(self.db.claim_submission_for_placement(sub_id))
        status1 = self.db.mark_submission_placement_failed(
            sub_id, "timeout 1", retryable=True, max_attempts=3
        )
        self.assertEqual(status1, "queued")
        self.assertEqual(self.db.get_submission(sub_id)["placement_error"], "timeout 1")

        # Attempt 2 -> retryable -> queued
        self.assertTrue(self.db.claim_submission_for_placement(sub_id))
        status2 = self.db.mark_submission_placement_failed(
            sub_id, "timeout 2", retryable=True, max_attempts=3
        )
        self.assertEqual(status2, "queued")

        # Attempt 3 -> reaches max_attempts -> failed
        self.assertTrue(self.db.claim_submission_for_placement(sub_id))
        status3 = self.db.mark_submission_placement_failed(
            sub_id, "timeout 3", retryable=True, max_attempts=3
        )
        self.assertEqual(status3, "failed")
        row = self.db.get_submission(sub_id)
        self.assertEqual(row["game_placement_status"], "failed")
        self.assertEqual(row["placement_attempts"], 3)
        self.assertEqual(row["placement_error"], "timeout 3")

        # Non-retryable fails immediately on attempt 1.
        perm_id = self._create_sample_submission(filename="perm.png")
        self.db.review_submission(perm_id, status="pending_dev", admin_id=999)
        self.assertTrue(self.db.claim_submission_for_placement(perm_id))
        perm_status = self.db.mark_submission_placement_failed(
            perm_id, "unsupported asset", retryable=False, max_attempts=3
        )
        self.assertEqual(perm_status, "failed")
        self.assertEqual(self.db.get_submission(perm_id)["game_placement_status"], "failed")

    def test_review_submission_validation_and_persistence(self) -> None:
        sub_id = self._create_sample_submission()

        with self.assertRaises(ValueError):
            self.db.review_submission(sub_id, status="pending_review", admin_id=1)

        self.assertIsNone(
            self.db.review_submission(99999, status="approved", admin_id=1)
        )

        rev = self.db.review_submission(
            sub_id,
            status="revision_requested",
            admin_id=501,
            review_note="  Adjust outline contrast  ",
        )
        self.assertIsNotNone(rev)
        self.assertEqual(rev["review_status"], "revision_requested")
        self.assertEqual(rev["admin_id"], 501)
        self.assertEqual(rev["review_note"], "Adjust outline contrast")
        self.assertIsNotNone(rev["reviewed_at"])

        approved = self.db.review_submission(
            sub_id,
            status="approved",
            admin_id=502,
            review_note="   ",
        )
        self.assertEqual(approved["review_status"], "approved")
        self.assertEqual(approved["admin_id"], 502)
        self.assertIsNone(approved["review_note"])
        self.assertIsNotNone(approved["reviewed_at"])

    def test_deleting_task_sets_submission_task_id_null(self) -> None:
        tl = self.db.get_or_create_task_list(guild_id=100, channel_id=200, owner_user_id=300)
        task_id = self.db.add_task(task_list_id=tl["id"], title="Draw Boss Icon")
        sub_id = self._create_sample_submission(task_id=task_id, task_title="Draw Boss Icon")

        self.assertEqual(self.db.get_submission(sub_id)["task_id"], task_id)
        self.assertTrue(self.db.delete_task(task_id, tl["id"]))

        sub_after = self.db.get_submission(sub_id)
        self.assertIsNotNone(sub_after)
        self.assertIsNone(sub_after["task_id"])
        self.assertEqual(sub_after["task_title"], "Draw Boss Icon")


class DriveServiceTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_validate_image_accepts_supported_formats(self) -> None:
        cases = [
            ("hero.png", VALID_PNG, "image/png", "hero.png", "image/png"),
            ("photo.JPG", VALID_JPEG, "image/jpg", "photo.jpg", "image/jpeg"),
            ("photo.jpeg", VALID_JPEG, "image/jpeg", "photo.jpeg", "image/jpeg"),
            ("banner.webp", VALID_WEBP, "image/webp", "banner.webp", "image/webp"),
            ("anim.gif", VALID_GIF, "image/gif", "anim.gif", "image/gif"),
            ("icon.svg", VALID_SVG, "image/svg+xml; charset=utf-8", "icon.svg", "image/svg+xml"),
            ("clean name (1).png", VALID_PNG, None, "clean_name_1.png", "image/png"),
        ]
        for filename, data, ct, expected_name, expected_mime in cases:
            with self.subTest(filename=filename):
                safe_name, mime = validate_image(filename, data, content_type=ct)
                self.assertEqual(safe_name, expected_name)
                self.assertEqual(mime, expected_mime)

    def test_validate_image_rejects_invalid_inputs(self) -> None:
        # Bad extensions
        for bad_name in ("script.exe", "notes.txt", "noext", "archive.tar.gz"):
            with self.assertRaises(DriveValidationError):
                validate_image(bad_name, VALID_PNG)

        # Mismatched magic bytes
        with self.assertRaises(DriveValidationError):
            validate_image("fake.png", VALID_JPEG)
        with self.assertRaises(DriveValidationError):
            validate_image("fake.jpg", VALID_PNG)
        with self.assertRaises(DriveValidationError):
            validate_image("fake.webp", b"RIFF\x10\x00\x00\x00AVI ")
        with self.assertRaises(DriveValidationError):
            validate_image("fake.gif", b"NOTAGIF")

        # Mismatched Content-Type
        with self.assertRaises(DriveValidationError):
            validate_image("hero.png", VALID_PNG, content_type="image/jpeg")

        # Invalid SVG payloads
        with self.assertRaises(DriveValidationError):
            validate_image("bad.svg", b"<!DOCTYPE html><html><svg></svg></html>")
        with self.assertRaises(DriveValidationError):
            validate_image("bad.svg", b"<html><body><svg/></body></html>")
        with self.assertRaises(DriveValidationError):
            validate_image("bad.svg", b"<svg>\x00</svg>")
        with self.assertRaises(DriveValidationError):
            validate_image("bad.svg", b"\xff\xfe<svg></svg>")
        with self.assertRaises(DriveValidationError):
            validate_image("bad.svg", b"<div>not an svg</div>")

        # Oversized / empty / null-byte filename
        with self.assertRaises(DriveValidationError):
            validate_image("big.png", VALID_PNG, max_bytes=len(VALID_PNG) - 1)
        with self.assertRaises(DriveValidationError):
            validate_image("empty.png", b"")
        with self.assertRaises(DriveValidationError):
            validate_image("bad\x00.png", VALID_PNG)

    def test_build_submission_folder_name(self) -> None:
        name = build_submission_folder_name(
            12,
            34,
            "Hero Idle!! Sprite (v2)",
            date_str="2026-12-27",
        )
        self.assertEqual(name, "2026-12-27_task-12_sub-34_hero-idle-sprite-v2")

        long_slug = "very long task title " * 10
        truncated = build_submission_folder_name(5, 9, long_slug, date_str="2026-12-27")
        prefix = "2026-12-27_task-5_sub-9_"
        self.assertTrue(truncated.startswith(prefix))
        slug_part = truncated[len(prefix) :]
        self.assertLessEqual(len(slug_part), MAX_SLUG_LENGTH)
        self.assertFalse(slug_part.endswith("-"))

        fallback_slug = build_submission_folder_name(None, 7, "!!!", date_str="2026-12-27")
        self.assertEqual(fallback_slug, "2026-12-27_task-none_sub-7_submission")

        with self.assertRaises(DriveValidationError):
            build_submission_folder_name(1, 2, "hero", date_str="2026/12/27")
        with self.assertRaises(DriveValidationError):
            build_submission_folder_name(1, 2, "hero", date_str="2026-02-30")

    async def test_local_fallback_mode_creates_folder_and_uploads(self) -> None:
        fallback_dir = Path(self.tmp.name) / "drive_local"
        clean_env = {k: "" for k in _DRIVE_ENV_KEYS}
        clean_env["GOOGLE_DRIVE_LOCAL_FALLBACK_DIR"] = str(fallback_dir)

        with patch.dict(os.environ, clean_env, clear=False):
            svc = DriveService.from_env()

        status = svc.status()
        self.assertTrue(status.enabled)
        self.assertEqual(status.mode, "local")

        folder = await svc.create_submission_folder(
            42, 7, "Boss Portrait", date_str="2026-12-27"
        )
        self.assertTrue(folder.is_local)
        self.assertEqual(folder.name, "2026-12-27_task-42_sub-7_boss-portrait")
        self.assertTrue(folder.local_path.is_dir())

        await svc.set_public_reader(folder.folder_id)

        sub_ref = await svc.upload_submission_image(
            folder.folder_id, "boss.png", VALID_PNG, content_type="image/png"
        )
        proof_ref = await svc.upload_proof_screenshot(
            folder.folder_id, "ingame.png", VALID_PNG, content_type="image/png"
        )

        self.assertTrue(sub_ref.is_local)
        self.assertEqual(sub_ref.name, "submission_boss.png")
        self.assertEqual(sub_ref.local_path.read_bytes(), VALID_PNG)
        self.assertEqual(sub_ref.local_path.parent, folder.local_path)

        self.assertTrue(proof_ref.is_local)
        self.assertEqual(proof_ref.name, "proof_ingame.png")
        self.assertEqual(proof_ref.local_path.read_bytes(), VALID_PNG)
        self.assertEqual(proof_ref.local_path.parent, folder.local_path)

    async def test_disabled_mode_does_not_crash_and_raises_config_error(self) -> None:
        clean_env = {k: "" for k in _DRIVE_ENV_KEYS}
        with patch.dict(os.environ, clean_env, clear=False):
            svc = DriveService.from_env()

        status = svc.status()
        self.assertFalse(status.enabled)
        self.assertEqual(status.mode, "disabled")

        with self.assertRaises(DriveConfigError):
            await svc.create_submission_folder(1, 2, "hero")
        with self.assertRaises(DriveConfigError):
            await svc.upload_submission_image("fld_1", "hero.png", VALID_PNG)
        with self.assertRaises(DriveConfigError):
            await svc.upload_proof_screenshot("fld_1", "proof.png", VALID_PNG)
        with self.assertRaises(DriveConfigError):
            await svc.set_public_reader("fld_1")

    async def test_oauth2_mocked_folder_permission_and_upload_flow(self) -> None:
        session = _FakeHTTPSession(
            [
                _FakeHTTPResponse(
                    200,
                    {"access_token": "ya29.mock-token", "expires_in": 3600},
                ),
                _FakeHTTPResponse(
                    200,
                    {
                        "id": "folder_123",
                        "name": "2026-12-27_task-5_sub-9_hero-idle",
                        "webViewLink": "https://drive.google.com/drive/folders/folder_123",
                    },
                ),
                _FakeHTTPResponse(200, {"id": "perm_1"}),
                _FakeHTTPResponse(
                    200,
                    {
                        "id": "file_456",
                        "name": "submission_hero.png",
                        "mimeType": "image/png",
                        "size": str(len(VALID_PNG)),
                        "webViewLink": "https://drive.google.com/file/d/file_456/view",
                    },
                ),
            ]
        )

        svc = DriveService(
            mode="oauth2",
            root_folder_id="root_999",
            oauth_refresh_token="refresh_tok",
            oauth_client_id="client_id",
            oauth_client_secret="client_secret",
            retry_base_delay=0.0,
            session=session,
        )

        folder = await svc.create_submission_folder(
            5, 9, "Hero Idle", date_str="2026-12-27", public_read=True
        )
        self.assertFalse(folder.is_local)
        self.assertEqual(folder.folder_id, "folder_123")
        self.assertEqual(
            folder.web_view_link, "https://drive.google.com/drive/folders/folder_123"
        )

        upload = await svc.upload_submission_image(
            folder.folder_id, "hero.png", VALID_PNG, content_type="image/png"
        )
        self.assertFalse(upload.is_local)
        self.assertEqual(upload.file_id, "file_456")
        self.assertEqual(upload.name, "submission_hero.png")
        self.assertEqual(upload.size_bytes, len(VALID_PNG))

        # Verify exact sequence of 4 calls (token cached for permission + upload).
        self.assertEqual(len(session.calls), 4)
        self.assertEqual(session.calls[0]["url"], OAUTH2_TOKEN_URL)
        self.assertEqual(session.calls[0]["kwargs"]["data"]["grant_type"], "refresh_token")

        self.assertEqual(session.calls[1]["url"], DRIVE_FILES_URL)
        self.assertEqual(
            session.calls[1]["kwargs"]["json"]["mimeType"],
            "application/vnd.google-apps.folder",
        )
        self.assertEqual(session.calls[1]["kwargs"]["json"]["parents"], ["root_999"])
        self.assertEqual(
            session.calls[1]["kwargs"]["headers"]["Authorization"],
            "Bearer ya29.mock-token",
        )

        self.assertEqual(
            session.calls[2]["url"], f"{DRIVE_FILES_URL}/folder_123/permissions"
        )
        self.assertEqual(
            session.calls[2]["kwargs"]["json"], {"type": "anyone", "role": "reader"}
        )

        self.assertEqual(session.calls[3]["url"], DRIVE_UPLOAD_URL)
        self.assertEqual(session.calls[3]["kwargs"]["params"]["uploadType"], "multipart")
        self.assertIn(
            "multipart/related; boundary=",
            session.calls[3]["kwargs"]["headers"]["Content-Type"],
        )

    async def test_oauth2_storage_quota_exceeded_error_hint(self) -> None:
        session = _FakeHTTPSession(
            [
                _FakeHTTPResponse(200, {"access_token": "tok", "expires_in": 3600}),
                _FakeHTTPResponse(
                    403,
                    {
                        "error": {
                            "message": "The user's Drive storage quota has been exceeded.",
                            "errors": [{"reason": "storageQuotaExceeded"}],
                        }
                    },
                ),
            ]
        )
        svc = DriveService(
            mode="oauth2",
            root_folder_id="root_1",
            oauth_refresh_token="rt",
            oauth_client_id="cid",
            oauth_client_secret="csec",
            retry_base_delay=0.0,
            session=session,
        )

        with self.assertRaises(DriveAPIError) as ctx:
            await svc.upload_submission_image("fld_1", "hero.png", VALID_PNG)

        self.assertEqual(ctx.exception.status_code, 403)
        self.assertEqual(ctx.exception.reason, "storageQuotaExceeded")
        msg = str(ctx.exception)
        self.assertIn("OAuth2", msg)
        self.assertIn("Shared Drive", msg)

    async def test_oauth2_invalid_grant_error_hint(self) -> None:
        session = _FakeHTTPSession(
            [
                _FakeHTTPResponse(
                    400,
                    {
                        "error": "invalid_grant",
                        "error_description": "Token has been expired or revoked.",
                    },
                ),
            ]
        )
        svc = DriveService(
            mode="oauth2",
            root_folder_id="root_1",
            oauth_refresh_token="rt_expired",
            oauth_client_id="cid",
            oauth_client_secret="csec",
            retry_base_delay=0.0,
            session=session,
        )

        with self.assertRaises(DriveAPIError) as ctx:
            await svc.create_submission_folder(1, 2, "hero")

        self.assertEqual(ctx.exception.status_code, 400)
        self.assertEqual(ctx.exception.reason, "invalid_grant")
        msg = str(ctx.exception)
        self.assertIn("invalid_grant", msg)
        self.assertIn("GOOGLE_DRIVE_OAUTH_REFRESH_TOKEN", msg)


class InferTargetPathTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.game_dir = Path(self.tmp.name) / "game"
        self.game_dir.mkdir()
        self.outside_dir = Path(self.tmp.name) / "outside"
        self.outside_dir.mkdir()

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_ordered_regex_and_keyword_rules(self) -> None:
        config = {
            "game_dir": str(self.game_dir),
            "rules": [
                {
                    "name": "hero_idle_exact",
                    "pattern": r"hero\s+idle",
                    "target_file": "assets/characters/hero_idle.png",
                },
                {
                    "name": "hero_fallback_dir",
                    "keywords": ["hero"],
                    "target_dir": "assets/characters",
                },
                {
                    "name": "ui_buttons",
                    "keywords": ["button", "hud"],
                    "target_dir": "assets/ui",
                },
            ],
            "default_target_dir": "assets/inbox",
        }

        # Earlier regex rule wins over later keyword rule.
        res1 = infer_target_path("Update Hero Idle sprite", "draft.png", config)
        self.assertIsNotNone(res1)
        self.assertEqual(res1.method, "rule")
        self.assertEqual(res1.confidence, 1.0)
        self.assertEqual(res1.matched_rule, "hero_idle_exact")
        self.assertEqual(
            res1.target_path, (self.game_dir / "assets/characters/hero_idle.png").resolve()
        )

        # Keyword rule with target_dir appends sanitized filename.
        res2 = infer_target_path("New pause button icon", "Pause Icon!.png", config)
        self.assertIsNotNone(res2)
        self.assertEqual(res2.method, "rule")
        self.assertEqual(res2.matched_rule, "ui_buttons")
        self.assertEqual(
            res2.target_path, (self.game_dir / "assets/ui/Pause_Icon.png").resolve()
        )

    def test_fuzzy_matching_against_game_assets(self) -> None:
        hero_file = self.game_dir / "assets/characters/hero_idle.png"
        slime_file = self.game_dir / "assets/enemies/slime_walk.png"
        backup_file = self.game_dir / "assets/characters/hero_idle.png.bak"
        git_file = self.game_dir / ".git/hero_idle.png"
        for p in (hero_file, slime_file, backup_file, git_file):
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(VALID_PNG)

        config = {
            "game_dir": str(self.game_dir),
            "asset_dirs": ["assets"],
            "min_confidence": 0.55,
        }

        # Exact/near filename stem match
        res = infer_target_path("Polish character art", "hero_idle.png", config)
        self.assertIsNotNone(res)
        self.assertEqual(res.method, "fuzzy")
        self.assertGreaterEqual(res.confidence, 0.55)
        self.assertEqual(res.target_path, hero_file.resolve())

        # Generic filename matched via task title + parent directory tokens
        res_title = infer_target_path("Enemies slime walk animation", "image.png", config)
        self.assertIsNotNone(res_title)
        self.assertEqual(res_title.method, "fuzzy")
        self.assertEqual(res_title.target_path, slime_file.resolve())

    def test_default_target_dir_fallback_and_none(self) -> None:
        config_with_default = {
            "game_dir": str(self.game_dir),
            "asset_dirs": ["assets"],
            "default_target_dir": "assets/unsorted",
        }
        res = infer_target_path("Brand new concept", "mystery_prop.webp", config_with_default)
        self.assertIsNotNone(res)
        self.assertEqual(res.method, "default")
        self.assertEqual(res.confidence, 0.1)
        self.assertEqual(
            res.target_path, (self.game_dir / "assets/unsorted/mystery_prop.webp").resolve()
        )

        config_no_default = {
            "game_dir": str(self.game_dir),
            "asset_dirs": ["assets"],
        }
        self.assertIsNone(
            infer_target_path("Brand new concept", "mystery_prop.webp", config_no_default)
        )

    def test_path_safety_rejects_traversal_null_non_image_and_escaping_symlinks(self) -> None:
        # Traversal and separators in filename
        for bad_filename in ("../evil.png", "sub/evil.png", "sub\\evil.png", "evil\x00.png"):
            with self.assertRaises(PathSafetyError):
                sanitize_filename(bad_filename)

        # Non-image extensions
        for non_img in ("exploit.py", "shell.sh", "readme.txt", "data.json"):
            with self.assertRaises(PathSafetyError):
                sanitize_filename(non_img)
            with self.assertRaises(PathSafetyError):
                validate_target_path(self.game_dir, f"assets/{non_img}")

        # Traversal and null bytes in validate_target_path and rule/default config
        with self.assertRaises(PathSafetyError):
            validate_target_path(self.game_dir, "../outside.png")
        with self.assertRaises(PathSafetyError):
            validate_target_path(self.game_dir, "assets/\x00bad.png")
        with self.assertRaises(PathSafetyError):
            infer_target_path(
                "Hero",
                "hero.png",
                {
                    "game_dir": str(self.game_dir),
                    "rules": [{"keywords": ["hero"], "target_file": "../escape.png"}],
                },
            )
        with self.assertRaises(PathSafetyError):
            infer_target_path(
                "Hero",
                "hero.png",
                {
                    "game_dir": str(self.game_dir),
                    "default_target_dir": "../escape_dir",
                },
            )

        # Escaping file symlink
        outside_img = self.outside_dir / "secret.png"
        outside_img.write_bytes(VALID_PNG)
        assets_dir = self.game_dir / "assets"
        assets_dir.mkdir(parents=True, exist_ok=True)
        escaping_file_link = assets_dir / "link_secret.png"
        escaping_file_link.symlink_to(outside_img)

        with self.assertRaises(PathSafetyError):
            validate_target_path(self.game_dir, "assets/link_secret.png")

        # Escaping directory symlink
        escaping_dir_link = assets_dir / "ext_dir"
        escaping_dir_link.symlink_to(self.outside_dir, target_is_directory=True)
        with self.assertRaises(PathSafetyError):
            validate_target_path(self.game_dir, "assets/ext_dir/new_asset.png")
        with self.assertRaises(PathSafetyError):
            infer_target_path(
                "Hero",
                "hero.png",
                {
                    "game_dir": str(self.game_dir),
                    "rules": [{"keywords": ["hero"], "target_dir": "assets/ext_dir"}],
                },
            )


class AgentAPIServerTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Database(Path(self.tmp.name) / "api.db")
        self.drive_dir = Path(self.tmp.name) / "drive_local"
        self.drive = DriveService(
            mode="local",
            root_folder_id=str(self.drive_dir),
            local_fallback_dir=self.drive_dir,
            reason="local test fallback",
        )
        self.token = "super-secret-agent-token"
        self.auth_headers = {"Authorization": f"Bearer {self.token}"}
        self.updated_ids: list[int] = []

        async def _on_updated(submission_id: int) -> None:
            self.updated_ids.append(submission_id)

        self.api_server = AgentAPIServer(
            self.db,
            self.drive,
            token=self.token,
            on_submission_updated=_on_updated,
        )
        self.test_server = TestServer(self.api_server.create_app())
        self.client = TestClient(self.test_server)
        await self.client.start_server()

    async def asyncTearDown(self) -> None:
        await self.client.close()
        self.tmp.cleanup()

    async def _seed_submission(
        self,
        *,
        filename: str = "hero_idle.png",
        data: bytes = VALID_PNG,
        with_drive_folder: bool = True,
        art_approved: bool = True,
    ) -> tuple[int, Path]:
        staged_path = Path(self.tmp.name) / f"staged_{filename}"
        staged_path.write_bytes(data)

        folder_id = None
        folder_url = None
        if with_drive_folder:
            folder_ref = await self.drive.create_submission_folder(
                1, 1, "hero-idle", date_str="2026-12-27"
            )
            folder_id = folder_ref.folder_id
            folder_url = folder_ref.web_view_link

        sub_id = self.db.create_submission(
            guild_id=10,
            channel_id=20,
            task_title="Hero Idle",
            submitter_id=30,
            filename=filename,
            content_type="image/png",
            file_size=len(data),
            local_path=str(staged_path),
            drive_folder_id=folder_id,
            drive_folder_url=folder_url,
        )
        if art_approved:
            self.db.review_submission(sub_id, status="pending_dev", admin_id=999)
        return sub_id, staged_path

    async def test_auth_rejects_missing_and_invalid_bearer_tokens(self) -> None:
        bad_header_sets = [
            {},
            {"Authorization": "Basic dXNlcjpwYXNz"},
            {"Authorization": "Bearer "},
            {"Authorization": "Bearer wrong-token"},
        ]
        for headers in bad_header_sets:
            resp = await self.client.get("/api/health", headers=headers)
            self.assertEqual(resp.status, 401)
            self.assertEqual(resp.headers.get("WWW-Authenticate"), "Bearer")

    async def test_health_returns_ok_and_drive_mode(self) -> None:
        resp = await self.client.get("/api/health", headers=self.auth_headers)
        self.assertEqual(resp.status, 200)
        body = await resp.json()
        self.assertEqual(body, {"ok": True, "drive_mode": "local"})

    async def test_pending_claim_and_file_endpoints(self) -> None:
        sub_id, _ = await self._seed_submission(filename="hero_idle.png", data=VALID_PNG)

        # Pending lists the queued submission
        pending_resp = await self.client.get(
            "/api/submissions/pending?limit=5", headers=self.auth_headers
        )
        self.assertEqual(pending_resp.status, 200)
        pending_data = await pending_resp.json()
        self.assertEqual([s["id"] for s in pending_data["submissions"]], [sub_id])

        # Claim succeeds first time (200), fails second time (409), unknown returns 404
        claim1 = await self.client.post(
            f"/api/submissions/{sub_id}/claim", headers=self.auth_headers
        )
        self.assertEqual(claim1.status, 200)
        c1_body = await claim1.json()
        self.assertTrue(c1_body["ok"])
        self.assertEqual(c1_body["submission"]["game_placement_status"], "processing")
        self.assertEqual(c1_body["submission"]["placement_attempts"], 1)

        claim2 = await self.client.post(
            f"/api/submissions/{sub_id}/claim", headers=self.auth_headers
        )
        self.assertEqual(claim2.status, 409)
        c2_body = await claim2.json()
        self.assertEqual(c2_body["game_placement_status"], "processing")

        claim_missing = await self.client.post(
            "/api/submissions/99999/claim", headers=self.auth_headers
        )
        self.assertEqual(claim_missing.status, 404)

        # File endpoint streams exact staged bytes
        file_resp = await self.client.get(
            f"/api/submissions/{sub_id}/file", headers=self.auth_headers
        )
        self.assertEqual(file_resp.status, 200)
        self.assertEqual(await file_resp.read(), VALID_PNG)
        self.assertEqual(file_resp.headers.get("Content-Type"), "image/png")
        self.assertIn("hero_idle.png", file_resp.headers.get("Content-Disposition", ""))

    async def test_proof_uploads_to_local_drive_updates_db_and_notifies(self) -> None:
        sub_id, _ = await self._seed_submission(filename="hero_idle.png", data=VALID_PNG)
        claim_resp = await self.client.post(
            f"/api/submissions/{sub_id}/claim", headers=self.auth_headers
        )
        self.assertEqual(claim_resp.status, 200)

        proof_bytes = VALID_PNG + b"\x00PROOF"
        form = aiohttp.FormData()
        form.add_field(
            "file",
            proof_bytes,
            filename="screenshot.png",
            content_type="image/png",
        )
        form.add_field("inferred_target_path", "assets/characters/hero_idle.png")
        form.add_field("confidence", "0.95")
        form.add_field("notes", "Verified in level 1")

        proof_resp = await self.client.post(
            f"/api/submissions/{sub_id}/proof",
            headers=self.auth_headers,
            data=form,
        )
        self.assertEqual(proof_resp.status, 200)
        body = await proof_resp.json()
        self.assertTrue(body["ok"])
        self.assertEqual(body["game_placement_status"], "placed")
        self.assertEqual(body["inferred_target_path"], "assets/characters/hero_idle.png")
        self.assertEqual(body["confidence"], 0.95)
        self.assertEqual(body["notes"], "Verified in level 1")
        self.assertTrue(body["proof_drive_file_id"])
        self.assertTrue(body["proof_drive_url"])

        # Proof file exists in local-fallback Drive folder with exact bytes
        proof_path = Path(body["proof_drive_file_id"])
        self.assertTrue(proof_path.is_file())
        self.assertTrue(proof_path.name.startswith("proof_"))
        self.assertEqual(proof_path.read_bytes(), proof_bytes)

        # DB updated to placed with proof fields & placed_at
        row = self.db.get_submission(sub_id)
        self.assertEqual(row["game_placement_status"], "placed")
        self.assertEqual(row["proof_drive_file_id"], str(proof_path))
        self.assertEqual(row["proof_drive_url"], body["proof_drive_url"])
        self.assertEqual(row["inferred_target_path"], "assets/characters/hero_idle.png")
        self.assertIsNotNone(row["placed_at"])

        # Callback fired
        self.assertEqual(self.updated_ids, [sub_id])

    async def test_fail_handles_retryable_vs_permanent_failures(self) -> None:
        # Retryable failure re-queues while attempts < 3
        retry_id, _ = await self._seed_submission(filename="retry.png")
        self.assertEqual(
            (await self.client.post(f"/api/submissions/{retry_id}/claim", headers=self.auth_headers)).status,
            200,
        )
        resp_retry = await self.client.post(
            f"/api/submissions/{retry_id}/fail",
            headers=self.auth_headers,
            json={"error": "Game window busy", "retryable": True},
        )
        self.assertEqual(resp_retry.status, 200)
        retry_body = await resp_retry.json()
        self.assertTrue(retry_body["ok"])
        self.assertEqual(retry_body["game_placement_status"], "queued")
        self.assertTrue(retry_body["retryable"])
        self.assertEqual(self.db.get_submission(retry_id)["game_placement_status"], "queued")
        self.assertEqual(self.db.get_submission(retry_id)["placement_error"], "Game window busy")

        # Permanent failure marks failed immediately
        perm_id, _ = await self._seed_submission(filename="perm.png")
        self.assertEqual(
            (await self.client.post(f"/api/submissions/{perm_id}/claim", headers=self.auth_headers)).status,
            200,
        )
        resp_perm = await self.client.post(
            f"/api/submissions/{perm_id}/fail",
            headers=self.auth_headers,
            json={"error": "No matching asset slot", "retryable": False},
        )
        self.assertEqual(resp_perm.status, 200)
        perm_body = await resp_perm.json()
        self.assertTrue(perm_body["ok"])
        self.assertEqual(perm_body["game_placement_status"], "failed")
        self.assertFalse(perm_body["retryable"])
        self.assertEqual(self.db.get_submission(perm_id)["game_placement_status"], "failed")
        self.assertEqual(
            self.db.get_submission(perm_id)["placement_error"], "No matching asset slot"
        )

        self.assertEqual(self.updated_ids, [retry_id, perm_id])

    async def test_unapproved_submission_excluded_from_pending_and_claim(self) -> None:
        sub_id, _ = await self._seed_submission(
            filename="unapproved.png", art_approved=False
        )
        pending_resp = await self.client.get(
            "/api/submissions/pending", headers=self.auth_headers
        )
        self.assertEqual(pending_resp.status, 200)
        self.assertEqual((await pending_resp.json())["submissions"], [])

        claim_resp = await self.client.post(
            f"/api/submissions/{sub_id}/claim", headers=self.auth_headers
        )
        self.assertEqual(claim_resp.status, 409)

    async def test_proof_accepts_json_without_screenshot(self) -> None:
        sub_id, _ = await self._seed_submission(filename="no_proof.png")
        self.assertEqual(
            (await self.client.post(f"/api/submissions/{sub_id}/claim", headers=self.auth_headers)).status,
            200,
        )
        resp = await self.client.post(
            f"/api/submissions/{sub_id}/proof",
            headers=self.auth_headers,
            json={
                "inferred_target_path": "assets/ui/button.png",
                "confidence": 0.88,
                "notes": "method=fuzzy, proof=skipped",
            },
        )
        self.assertEqual(resp.status, 200)
        body = await resp.json()
        self.assertTrue(body["ok"])
        self.assertEqual(body["game_placement_status"], "placed")
        self.assertIsNone(body["proof_drive_file_id"])
        self.assertIsNone(body["proof_drive_url"])
        row = self.db.get_submission(sub_id)
        self.assertEqual(row["game_placement_status"], "placed")
        self.assertEqual(row["inferred_target_path"], "assets/ui/button.png")
        self.assertEqual(self.updated_ids, [sub_id])


if __name__ == "__main__":
    unittest.main()
