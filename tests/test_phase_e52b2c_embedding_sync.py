import json
import os
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from typing import Any, Callable, Optional

import requests

PROJECT_ROOT = Path(__file__).resolve().parents[1]
DESKTOP_ROOT = PROJECT_ROOT / "desktop-app"
if str(DESKTOP_ROOT) not in sys.path:
    sys.path.insert(0, str(DESKTOP_ROOT))

from services.credential_store import CredentialStore, _account_key  # noqa: E402
from services.device_auth_service import DeviceAuthService  # noqa: E402
from services.embedding_sync_service import (  # noqa: E402
    EmbeddingSyncService,
    SnapshotPaginationError,
    SyncAuthenticationError,
    SyncInProgressError,
    SyncInstituteMismatchError,
    SyncInvalidResponseError,
    SyncModelVersionMismatchError,
    SyncNetworkError,
)
from services.local_db import LocalDatabase  # noqa: E402


class MockCredentialStore(CredentialStore):
    def __init__(self) -> None:
        self._store: dict[str, str] = {}

    def set_device_secret(self, institute_slug: str, device_identifier: str, secret: str) -> None:
        self._store[_account_key(institute_slug, device_identifier, "device_secret")] = secret

    def get_device_secret(self, institute_slug: str, device_identifier: str) -> Optional[str]:
        return self._store.get(_account_key(institute_slug, device_identifier, "device_secret"))

    def delete_device_secret(self, institute_slug: str, device_identifier: str) -> None:
        self._store.pop(_account_key(institute_slug, device_identifier, "device_secret"), None)

    def get_or_create_db_key(self, institute_slug: str, device_identifier: str) -> bytes:
        key = self.get_db_key(institute_slug, device_identifier)
        if key is None:
            raw = os.urandom(32)
            self._store[_account_key(institute_slug, device_identifier, "db_key")] = raw.hex()
            return raw
        return key

    def get_db_key(self, institute_slug: str, device_identifier: str) -> Optional[bytes]:
        val = self._store.get(_account_key(institute_slug, device_identifier, "db_key"))
        return bytes.fromhex(val) if val is not None else None

    def delete_db_key(self, institute_slug: str, device_identifier: str) -> None:
        self._store.pop(_account_key(institute_slug, device_identifier, "db_key"), None)


class MockResponse:
    def __init__(self, status_code: int, json_data: Any = None) -> None:
        self.status_code = status_code
        self._json_data = json_data

    def json(self) -> Any:
        return self._json_data


class ScriptedTransport:
    def __init__(self, handler: Callable[[dict[str, Any]], Any]) -> None:
        self._handler = handler
        self.calls: list[dict[str, Any]] = []

    def request(
        self,
        method: str,
        url: str,
        *,
        params: Optional[dict[str, Any]] = None,
        json: Optional[dict[str, Any]] = None,
        headers: Optional[dict[str, str]] = None,
        timeout: float = 15.0,
    ) -> Any:
        call = {
            "method": method,
            "url": url,
            "params": params,
            "json": json,
            "headers": headers,
            "timeout": timeout,
        }
        self.calls.append(call)
        result = self._handler(call)
        if isinstance(result, Exception):
            raise result
        return result


class TestPhaseE52b2cEmbeddingSync(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmpdir.name) / "sync_test.db"
        self.cred_store = MockCredentialStore()
        db_key = self.cred_store.get_or_create_db_key("lpu", "gate-cam-01")
        self.local_db = LocalDatabase(db_path=self.db_path, encryption_key=db_key)
        self.local_db.initialize()
        self.local_db.save_device_config(
            institute_slug="lpu",
            institute_id=1,
            device_id=15,
            device_identifier="gate-cam-01",
            device_name="Main Gate",
            timezone_name="Asia/Kolkata",
            model_version="dlib-128d",
            device_status="ACTIVE",
        )
        self.cred_store.set_device_secret("lpu", "gate-cam-01", "device-secret-xyz")

    def tearDown(self):
        self.tmpdir.cleanup()

    def _emb(self, base: float) -> str:
        return json.dumps([round(base + i * 0.001, 4) for i in range(128)])

    def _token_response(self, token: str = "jwt-1") -> MockResponse:
        return MockResponse(
            200,
            {
                "access_token": token,
                "token_type": "bearer",
                "expires_in": 900,
                "device_id": 15,
                "institute_id": 1,
            },
        )

    def _make_services(self, handler: Callable[[dict[str, Any]], Any], *, page_limit: int = 2):
        transport = ScriptedTransport(handler)
        auth_service = DeviceAuthService(
            local_db=self.local_db,
            credential_store=self.cred_store,
            base_url="https://api.example.com/api/v1",
            transport=transport,
        )
        sync_service = EmbeddingSyncService(
            local_db=self.local_db,
            auth_service=auth_service,
            base_url="https://api.example.com/api/v1",
            transport=transport,
            page_limit=page_limit,
        )
        return transport, auth_service, sync_service

    def test_01_03_04_multi_page_snapshot_preserves_active_during_download_and_commits_atomically(self):
        # Seed pre-existing active embedding for student 999
        self.local_db.apply_embedding_changes_atomically(
            "dlib-128d",
            [
                {
                    "change_id": 1,
                    "change_type": "UPSERT",
                    "student_id": 999,
                    "model_version": "dlib-128d",
                    "embedding_id": 9990,
                    "embedding": self._emb(0.9),
                }
            ],
            next_cursor=1,
        )

        observed_active_mid_download: list[list[int]] = []

        def handler(call: dict[str, Any]):
            url = call["url"]
            if url.endswith("/device/auth/token"):
                return self._token_response("jwt-snap")
            if url.endswith("/device/embeddings/snapshot"):
                after_id = call["params"]["after_student_id"]
                if after_id == 0:
                    return MockResponse(
                        200,
                        {
                            "institute_id": 1,
                            "model_version": "dlib-128d",
                            "snapshot_cursor": 50,
                            "items": [
                                {
                                    "student_id": 10,
                                    "embedding_id": 101,
                                    "model_version": "dlib-128d",
                                    "embedding": self._emb(0.1),
                                },
                                {
                                    "student_id": 20,
                                    "embedding_id": 102,
                                    "model_version": "dlib-128d",
                                    "embedding": self._emb(0.2),
                                },
                            ],
                            "next_after_student_id": 20,
                            "has_more": True,
                        },
                    )
                # Before returning page 2, verify active_embeddings still has only student 999!
                observed_active_mid_download.append(
                    [r["student_id"] for r in self.local_db.read_active_embeddings("dlib-128d")]
                )
                self.assertEqual(call["params"]["snapshot_cursor"], 50)
                return MockResponse(
                    200,
                    {
                        "institute_id": 1,
                        "model_version": "dlib-128d",
                        "snapshot_cursor": 50,
                        "items": [
                            {
                                "student_id": 30,
                                "embedding_id": 103,
                                "model_version": "dlib-128d",
                                "embedding": self._emb(0.3),
                            }
                        ],
                        "next_after_student_id": None,
                        "has_more": False,
                    },
                )
            if url.endswith("/device/embeddings/changes"):
                self.assertEqual(call["params"]["cursor"], 50)
                return MockResponse(
                    200,
                    {
                        "institute_id": 1,
                        "model_version": "dlib-128d",
                        "next_cursor": 50,
                        "has_more": False,
                        "resync_required": False,
                        "watermark": 0,
                        "changes": [],
                    },
                )
            raise AssertionError(f"Unexpected URL: {url}")

        _, _, sync_svc = self._make_services(handler, page_limit=2)
        result = sync_svc.sync_full_snapshot()

        self.assertEqual(observed_active_mid_download, [[999]])
        self.assertEqual(result["staged_count"], 3)
        self.assertEqual(result["pages_fetched"], 2)
        self.assertEqual(result["last_cursor"], 50)

        active = [r["student_id"] for r in self.local_db.read_active_embeddings("dlib-128d")]
        self.assertEqual(active, [10, 20, 30])
        status = sync_svc.get_sync_status()
        self.assertEqual(status["last_cursor"], 50)
        self.assertFalse(status["snapshot_in_progress"])
        self.assertIsNotNone(status["last_sync_at"])

    def test_02_empty_snapshot(self):
        self.local_db.apply_embedding_changes_atomically(
            "dlib-128d",
            [
                {
                    "change_id": 1,
                    "change_type": "UPSERT",
                    "student_id": 5,
                    "model_version": "dlib-128d",
                    "embedding_id": 50,
                    "embedding": self._emb(0.5),
                }
            ],
            next_cursor=1,
        )

        def handler(call: dict[str, Any]):
            if call["url"].endswith("/device/auth/token"):
                return self._token_response()
            if call["url"].endswith("/device/embeddings/snapshot"):
                return MockResponse(
                    200,
                    {
                        "institute_id": 1,
                        "model_version": "dlib-128d",
                        "snapshot_cursor": 12,
                        "items": [],
                        "next_after_student_id": None,
                        "has_more": False,
                    },
                )
            if call["url"].endswith("/device/embeddings/changes"):
                return MockResponse(
                    200,
                    {
                        "institute_id": 1,
                        "model_version": "dlib-128d",
                        "next_cursor": 12,
                        "has_more": False,
                        "resync_required": False,
                        "watermark": 0,
                        "changes": [],
                    },
                )
            raise AssertionError(f"Unexpected URL: {call['url']}")

        _, _, sync_svc = self._make_services(handler)
        result = sync_svc.sync_full_snapshot()
        self.assertEqual(result["staged_count"], 0)
        self.assertEqual(self.local_db.read_active_embeddings("dlib-128d"), [])
        self.assertEqual(self.local_db.get_sync_state("dlib-128d")["last_cursor"], 12)

    def test_05_failed_snapshot_page_leaves_active_embeddings_unchanged(self):
        self.local_db.apply_embedding_changes_atomically(
            "dlib-128d",
            [
                {
                    "change_id": 2,
                    "change_type": "UPSERT",
                    "student_id": 77,
                    "model_version": "dlib-128d",
                    "embedding_id": 770,
                    "embedding": self._emb(0.7),
                }
            ],
            next_cursor=2,
        )

        def handler(call: dict[str, Any]):
            if call["url"].endswith("/device/auth/token"):
                return self._token_response()
            if call["url"].endswith("/device/embeddings/snapshot"):
                if call["params"]["after_student_id"] == 0:
                    return MockResponse(
                        200,
                        {
                            "institute_id": 1,
                            "model_version": "dlib-128d",
                            "snapshot_cursor": 20,
                            "items": [
                                {
                                    "student_id": 1,
                                    "embedding_id": 10,
                                    "model_version": "dlib-128d",
                                    "embedding": self._emb(0.1),
                                }
                            ],
                            "next_after_student_id": 1,
                            "has_more": True,
                        },
                    )
                return requests.ConnectionError("Network drop on page 2")
            raise AssertionError(f"Unexpected URL: {call['url']}")

        _, _, sync_svc = self._make_services(handler)
        with self.assertRaises(SyncNetworkError):
            sync_svc.sync_full_snapshot()

        active = [r["student_id"] for r in self.local_db.read_active_embeddings("dlib-128d")]
        self.assertEqual(active, [77])
        self.assertEqual(self.local_db.get_sync_state("dlib-128d")["last_cursor"], 2)

    def test_06_different_snapshot_cursor_across_pages_rejected(self):
        def handler(call: dict[str, Any]):
            if call["url"].endswith("/device/auth/token"):
                return self._token_response()
            if call["url"].endswith("/device/embeddings/snapshot"):
                if call["params"]["after_student_id"] == 0:
                    return MockResponse(
                        200,
                        {
                            "institute_id": 1,
                            "model_version": "dlib-128d",
                            "snapshot_cursor": 10,
                            "items": [
                                {
                                    "student_id": 1,
                                    "embedding_id": 10,
                                    "model_version": "dlib-128d",
                                    "embedding": self._emb(0.1),
                                }
                            ],
                            "next_after_student_id": 1,
                            "has_more": True,
                        },
                    )
                return MockResponse(
                    200,
                    {
                        "institute_id": 1,
                        "model_version": "dlib-128d",
                        "snapshot_cursor": 11,  # changed cursor!
                        "items": [],
                        "next_after_student_id": None,
                        "has_more": False,
                    },
                )
            raise AssertionError(f"Unexpected URL: {call['url']}")

        _, _, sync_svc = self._make_services(handler)
        with self.assertRaises(SnapshotPaginationError):
            sync_svc.sync_full_snapshot()

    def test_07_invalid_institute_id_rejected(self):
        def handler(call: dict[str, Any]):
            if call["url"].endswith("/device/auth/token"):
                return self._token_response()
            return MockResponse(
                200,
                {
                    "institute_id": 999,  # mismatch!
                    "model_version": "dlib-128d",
                    "snapshot_cursor": 10,
                    "items": [],
                    "next_after_student_id": None,
                    "has_more": False,
                },
            )

        _, _, sync_svc = self._make_services(handler)
        with self.assertRaises(SyncInstituteMismatchError):
            sync_svc.sync_full_snapshot()

    def test_08_unsupported_model_version_rejected(self):
        def handler(call: dict[str, Any]):
            if call["url"].endswith("/device/auth/token"):
                return self._token_response()
            return MockResponse(
                200,
                {
                    "institute_id": 1,
                    "model_version": "arcface-512d",  # mismatch!
                    "snapshot_cursor": 10,
                    "items": [],
                    "next_after_student_id": None,
                    "has_more": False,
                },
            )

        _, _, sync_svc = self._make_services(handler)
        with self.assertRaises(SyncModelVersionMismatchError):
            sync_svc.sync_full_snapshot()

    def test_09_pagination_without_forward_progress_rejected(self):
        def handler(call: dict[str, Any]):
            if call["url"].endswith("/device/auth/token"):
                return self._token_response()
            return MockResponse(
                200,
                {
                    "institute_id": 1,
                    "model_version": "dlib-128d",
                    "snapshot_cursor": 10,
                    "items": [
                        {
                            "student_id": 5,
                            "embedding_id": 50,
                            "model_version": "dlib-128d",
                            "embedding": self._emb(0.1),
                        }
                    ],
                    "next_after_student_id": 0,  # did not advance > 0!
                    "has_more": True,
                },
            )

        _, _, sync_svc = self._make_services(handler)
        with self.assertRaises(SnapshotPaginationError):
            sync_svc.sync_full_snapshot()

    def test_10_11_12_15_incremental_upsert_delete_multipage_and_change_id_cursor(self):
        self.local_db.save_sync_cursor("dlib-128d", 10)
        emb_1 = self._emb(0.1)
        emb_2 = self._emb(0.2)

        def handler(call: dict[str, Any]):
            if call["url"].endswith("/device/auth/token"):
                return self._token_response()
            cursor = call["params"]["cursor"]
            if cursor == 10:
                return MockResponse(
                    200,
                    {
                        "institute_id": 1,
                        "model_version": "dlib-128d",
                        "next_cursor": 12,
                        "has_more": True,
                        "resync_required": False,
                        "watermark": 0,
                        "changes": [
                            {
                                "change_id": 11,
                                "change_type": "UPSERT",
                                "student_id": 101,
                                "model_version": "dlib-128d",
                                "embedding_id": 90001,  # larger than change_id; must never be used as cursor
                                "embedding": emb_1,
                            },
                            {
                                "change_id": 12,
                                "change_type": "UPSERT",
                                "student_id": 102,
                                "model_version": "dlib-128d",
                                "embedding_id": 90002,
                                "embedding": emb_2,
                            },
                        ],
                    },
                )
            if cursor == 12:
                return MockResponse(
                    200,
                    {
                        "institute_id": 1,
                        "model_version": "dlib-128d",
                        "next_cursor": 15,
                        "has_more": False,
                        "resync_required": False,
                        "watermark": 0,
                        "changes": [
                            {
                                "change_id": 15,
                                "change_type": "DELETE",
                                "student_id": 101,
                                "model_version": "dlib-128d",
                                "embedding_id": None,
                                "embedding": None,
                            }
                        ],
                    },
                )
            raise AssertionError(f"Unexpected cursor: {cursor}")

        _, _, sync_svc = self._make_services(handler, page_limit=2)
        result = sync_svc.sync_incremental()

        self.assertEqual(result["changes_applied"], 3)
        self.assertEqual(result["pages_fetched"], 2)
        self.assertEqual(result["last_cursor"], 15)  # change_id 15, not embedding_id 90002

        active = self.local_db.read_active_embeddings("dlib-128d")
        self.assertEqual([r["student_id"] for r in active], [102])
        self.assertEqual(active[0]["embedding"], emb_2)

    def test_13_resync_required_triggers_full_snapshot(self):
        self.local_db.save_sync_cursor("dlib-128d", 3)

        def handler(call: dict[str, Any]):
            if call["url"].endswith("/device/auth/token"):
                return self._token_response()
            if call["url"].endswith("/device/embeddings/changes"):
                cursor = call["params"]["cursor"]
                if cursor == 3:
                    return MockResponse(
                        200,
                        {
                            "institute_id": 1,
                            "model_version": "dlib-128d",
                            "next_cursor": 3,
                            "has_more": False,
                            "resync_required": True,
                            "watermark": 50,
                            "changes": [],
                        },
                    )
                self.assertEqual(cursor, 60)
                return MockResponse(
                    200,
                    {
                        "institute_id": 1,
                        "model_version": "dlib-128d",
                        "next_cursor": 60,
                        "has_more": False,
                        "resync_required": False,
                        "watermark": 50,
                        "changes": [],
                    },
                )
            if call["url"].endswith("/device/embeddings/snapshot"):
                return MockResponse(
                    200,
                    {
                        "institute_id": 1,
                        "model_version": "dlib-128d",
                        "snapshot_cursor": 60,
                        "items": [
                            {
                                "student_id": 55,
                                "embedding_id": 550,
                                "model_version": "dlib-128d",
                                "embedding": self._emb(0.55),
                            }
                        ],
                        "next_after_student_id": None,
                        "has_more": False,
                    },
                )
            raise AssertionError(f"Unexpected URL: {call['url']}")

        _, _, sync_svc = self._make_services(handler)
        result = sync_svc.sync()
        self.assertEqual(result["mode"], "full_snapshot")
        self.assertEqual(result["last_cursor"], 60)
        self.assertEqual([r["student_id"] for r in self.local_db.read_active_embeddings("dlib-128d")], [55])

    def test_14_failed_incremental_page_does_not_advance_cursor(self):
        self.local_db.save_sync_cursor("dlib-128d", 10)

        def handler(call: dict[str, Any]):
            if call["url"].endswith("/device/auth/token"):
                return self._token_response()
            return MockResponse(
                200,
                {
                    "institute_id": 1,
                    "model_version": "dlib-128d",
                    "next_cursor": 11,
                    "has_more": False,
                    "resync_required": False,
                    "watermark": 0,
                    "changes": [
                        {
                            "change_id": 11,
                            "change_type": "UPSERT",
                            "student_id": 101,
                            "model_version": "dlib-128d",
                            "embedding_id": 1,
                            "embedding": "not-json-embedding",
                        }
                    ],
                },
            )

        _, _, sync_svc = self._make_services(handler)
        with self.assertRaises(SyncInvalidResponseError):
            sync_svc.sync_incremental()
        self.assertEqual(self.local_db.get_sync_state("dlib-128d")["last_cursor"], 10)
        self.assertEqual(self.local_db.read_active_embeddings("dlib-128d"), [])

    def test_16_http_401_refreshes_token_once(self):
        self.local_db.save_sync_cursor("dlib-128d", 5)
        token_counter = {"n": 0}

        def handler(call: dict[str, Any]):
            if call["url"].endswith("/device/auth/token"):
                token_counter["n"] += 1
                return self._token_response(f"jwt-{token_counter['n']}")
            if call["headers"]["Authorization"] == "Bearer jwt-1":
                return MockResponse(401, {"detail": "Token expired"})
            self.assertEqual(call["headers"]["Authorization"], "Bearer jwt-2")
            return MockResponse(
                200,
                {
                    "institute_id": 1,
                    "model_version": "dlib-128d",
                    "next_cursor": 5,
                    "has_more": False,
                    "resync_required": False,
                    "watermark": 0,
                    "changes": [],
                },
            )

        _, _, sync_svc = self._make_services(handler)
        result = sync_svc.sync_incremental()
        self.assertEqual(token_counter["n"], 2)
        self.assertEqual(result["last_cursor"], 5)

    def test_17_http_403_halts_sync_and_preserves_local_data(self):
        self.local_db.apply_embedding_changes_atomically(
            "dlib-128d",
            [
                {
                    "change_id": 5,
                    "change_type": "UPSERT",
                    "student_id": 88,
                    "model_version": "dlib-128d",
                    "embedding_id": 880,
                    "embedding": self._emb(0.88),
                }
            ],
            next_cursor=5,
        )
        event_id = self.local_db.enqueue_attendance(
            student_id=88,
            device_event_time_utc="2026-12-11T06:00:00+00:00",
        )

        def handler(call: dict[str, Any]):
            if call["url"].endswith("/device/auth/token"):
                return self._token_response("jwt-1")
            return MockResponse(403, {"detail": "Device has been suspended"})

        _, _, sync_svc = self._make_services(handler)
        with self.assertRaises(SyncAuthenticationError):
            sync_svc.sync_incremental()

        self.assertEqual(self.local_db.load_device_config()["device_status"], "SUSPENDED")
        self.assertEqual([r["student_id"] for r in self.local_db.read_active_embeddings("dlib-128d")], [88])
        self.assertEqual([r["client_event_id"] for r in self.local_db.get_pending_attendance()], [event_id])

    def test_18_concurrent_sync_attempts_prevented(self):
        self.local_db.save_sync_cursor("dlib-128d", 1)
        entered = threading.Event()
        release = threading.Event()

        def handler(call: dict[str, Any]):
            if call["url"].endswith("/device/auth/token"):
                return self._token_response("jwt-1")
            entered.set()
            release.wait(timeout=5.0)
            return MockResponse(
                200,
                {
                    "institute_id": 1,
                    "model_version": "dlib-128d",
                    "next_cursor": 1,
                    "has_more": False,
                    "resync_required": False,
                    "watermark": 0,
                    "changes": [],
                },
            )

        _, _, sync_svc = self._make_services(handler)
        errors: list[Exception] = []

        def worker():
            try:
                sync_svc.sync_incremental()
            except Exception as exc:
                errors.append(exc)

        t = threading.Thread(target=worker)
        t.start()
        self.assertTrue(entered.wait(timeout=2.0))

        with self.assertRaises(SyncInProgressError):
            sync_svc.sync_incremental()

        release.set()
        t.join(timeout=2.0)
        self.assertEqual(errors, [])

    def test_19_restart_after_interrupted_snapshot_is_safe(self):
        # Active cache from previous sync
        self.local_db.apply_embedding_changes_atomically(
            "dlib-128d",
            [
                {
                    "change_id": 42,
                    "change_type": "UPSERT",
                    "student_id": 200,
                    "model_version": "dlib-128d",
                    "embedding_id": 2000,
                    "embedding": self._emb(0.2),
                }
            ],
            next_cursor=42,
        )
        # Simulate an interrupted snapshot with stale staging and snapshot_in_progress=1
        self.local_db.upsert_staging_embedding(
            student_id=9999,
            embedding_id=9999,
            model_version="dlib-128d",
            embedding_str=self._emb(0.9),
        )
        self.local_db.save_sync_cursor(
            "dlib-128d",
            42,
            snapshot_in_progress=True,
            snapshot_cursor=48,
            after_student_id=100,
        )

        def handler(call: dict[str, Any]):
            if call["url"].endswith("/device/auth/token"):
                return self._token_response("jwt-1")
            if call["url"].endswith("/device/embeddings/snapshot"):
                # Must restart cleanly from after_student_id=0 without old snapshot_cursor=48
                self.assertEqual(call["params"]["after_student_id"], 0)
                self.assertNotIn("snapshot_cursor", call["params"])
                return MockResponse(
                    200,
                    {
                        "institute_id": 1,
                        "model_version": "dlib-128d",
                        "snapshot_cursor": 70,
                        "items": [
                            {
                                "student_id": 300,
                                "embedding_id": 3000,
                                "model_version": "dlib-128d",
                                "embedding": self._emb(0.3),
                            }
                        ],
                        "next_after_student_id": None,
                        "has_more": False,
                    },
                )
            if call["url"].endswith("/device/embeddings/changes"):
                return MockResponse(
                    200,
                    {
                        "institute_id": 1,
                        "model_version": "dlib-128d",
                        "next_cursor": 70,
                        "has_more": False,
                        "resync_required": False,
                        "watermark": 0,
                        "changes": [],
                    },
                )
            raise AssertionError(f"Unexpected URL: {call['url']}")

        _, _, sync_svc = self._make_services(handler)
        result = sync_svc.sync()

        self.assertEqual(result["mode"], "full_snapshot")
        self.assertEqual(result["last_cursor"], 70)
        # Stale student 9999 from interrupted staging must NOT be present!
        active = [r["student_id"] for r in self.local_db.read_active_embeddings("dlib-128d")]
        self.assertEqual(active, [300])


if __name__ == "__main__":
    unittest.main()
