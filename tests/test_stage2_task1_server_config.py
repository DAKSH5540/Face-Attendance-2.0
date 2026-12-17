import json
import os
import stat
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

DESKTOP_APP_DIR = Path(__file__).resolve().parent.parent / "desktop-app"
if str(DESKTOP_APP_DIR) not in sys.path:
    sys.path.insert(0, str(DESKTOP_APP_DIR))

from PySide6.QtWidgets import QApplication

import config
from core.session import Session
from ui.settings_page import SettingsPage


class TestServerConfigPersistence(unittest.TestCase):
    def test_env_override_takes_priority_over_saved_and_default(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            cfg_path = Path(tmpdir) / "server_config.json"
            config.save_server_url("https://saved.example.com/api/v1", config_path=cfg_path)

            with patch.dict(os.environ, {"FACE_ATTENDANCE_API_URL": "https://env.example.com/api/v1/"}, clear=False):
                resolved = config.resolve_base_url(config_path=cfg_path)

            self.assertEqual(resolved, "https://env.example.com/api/v1")

    def test_saved_config_used_when_env_unset(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            cfg_path = Path(tmpdir) / "server_config.json"
            config.save_server_url("https://saved.example.com/api/v1/", config_path=cfg_path)

            env_copy = os.environ.copy()
            env_copy.pop("FACE_ATTENDANCE_API_URL", None)
            with patch.dict(os.environ, env_copy, clear=True):
                resolved = config.resolve_base_url(config_path=cfg_path)

            self.assertEqual(resolved, "https://saved.example.com/api/v1")

    def test_default_fallback_when_no_env_or_saved_config(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            cfg_path = Path(tmpdir) / "missing" / "server_config.json"
            env_copy = os.environ.copy()
            env_copy.pop("FACE_ATTENDANCE_API_URL", None)
            with patch.dict(os.environ, env_copy, clear=True):
                resolved = config.resolve_base_url(config_path=cfg_path)

            self.assertEqual(resolved, config.DEFAULT_BASE_URL)

    def test_invalid_urls_rejected(self):
        invalid_urls = [
            "",
            "   ",
            "ftp://example.com/api/v1",
            "http://example.com/api/v1",
            "http://192.168.1.50:8000/api/v1",
            "https://",
            "https://user:pass@example.com/api/v1",
            "https://example.com/api/v1?foo=bar",
            "https://example.com/api/v1#frag",
        ]
        for bad in invalid_urls:
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    config.validate_server_url(bad)

        with self.assertRaises(ValueError):
            config.validate_server_url("http://example.com/api/v1", require_https=True)
        with self.assertRaises(ValueError):
            config.validate_server_url("http://localhost:8000/api/v1", require_https=True)

    def test_https_policy_allows_localhost_http_and_production_https(self):
        self.assertEqual(
            config.validate_server_url("http://localhost:8000/api/v1/"),
            "http://localhost:8000/api/v1",
        )
        self.assertEqual(
            config.validate_server_url("http://127.0.0.1:8000/api/v1/"),
            "http://127.0.0.1:8000/api/v1",
        )
        self.assertEqual(
            config.validate_server_url("https://attendance.school.edu/api/v1/"),
            "https://attendance.school.edu/api/v1",
        )

    def test_save_and_reload_roundtrip_permissions_and_no_secrets(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            nested_dir = Path(tmpdir) / "appdata" / "nested"
            cfg_path = nested_dir / config.SERVER_CONFIG_FILENAME

            saved = config.save_server_url("https://kiosk.school.edu/api/v1///", config_path=cfg_path)
            self.assertEqual(saved, "https://kiosk.school.edu/api/v1")
            self.assertTrue(cfg_path.exists())

            reloaded = config.load_saved_server_url(config_path=cfg_path)
            self.assertEqual(reloaded, "https://kiosk.school.edu/api/v1")

            payload = json.loads(cfg_path.read_text(encoding="utf-8"))
            self.assertEqual(set(payload.keys()), {"api_base_url"})

            if os.name == "posix":
                dir_mode = stat.S_IMODE(nested_dir.stat().st_mode)
                file_mode = stat.S_IMODE(cfg_path.stat().st_mode)
                self.assertEqual(dir_mode, 0o700)
                self.assertEqual(file_mode, 0o600)


class TestSettingsPageServerConfig(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._app = QApplication.instance() or QApplication([])

    def setUp(self):
        Session.token = None

    def tearDown(self):
        Session.token = None

    def _make_page(self, cfg_path: Path) -> SettingsPage:
        coordinator = MagicMock()
        coordinator.get_sync_status.return_value = {}
        local_db = MagicMock()
        local_db.get_device_config.return_value = None
        return SettingsPage(
            coordinator=coordinator,
            local_db=local_db,
            api_base_url=config.DEFAULT_BASE_URL,
            server_config_path=cfg_path,
        )

    def test_requires_admin_session_to_save(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            cfg_path = Path(tmpdir) / "server_config.json"
            page = self._make_page(cfg_path)
            page.server_url_input.setText("https://api.example.com/api/v1")

            ok = page.save_server_url_setting()
            self.assertFalse(ok)
            self.assertFalse(cfg_path.exists())
            self.assertIn("Admin sign-in", page.feedback_label.text())

    def test_invalid_url_shows_error_and_does_not_save(self):
        Session.token = "admin-jwt-token"
        with tempfile.TemporaryDirectory() as tmpdir:
            cfg_path = Path(tmpdir) / "server_config.json"
            page = self._make_page(cfg_path)
            for bad_url in ("ftp://invalid.example.com", "http://prod.example.com/api/v1"):
                with self.subTest(bad_url=bad_url):
                    page.server_url_input.setText(bad_url)
                    ok = page.save_server_url_setting()
                    self.assertFalse(ok)
                    self.assertFalse(cfg_path.exists())
                    self.assertIn("Invalid server URL", page.feedback_label.text())

    def test_settings_page_accepts_localhost_http_and_production_https(self):
        Session.token = "admin-jwt-token"
        with tempfile.TemporaryDirectory() as tmpdir:
            cfg_path = Path(tmpdir) / "server_config.json"
            page = self._make_page(cfg_path)

            page.server_url_input.setText("http://localhost:8000/api/v1/")
            self.assertTrue(page.save_server_url_setting())
            self.assertEqual(config.load_saved_server_url(config_path=cfg_path), "http://localhost:8000/api/v1")

            page.server_url_input.setText("https://prod.example.com/api/v1/")
            self.assertTrue(page.save_server_url_setting())
            self.assertEqual(config.load_saved_server_url(config_path=cfg_path), "https://prod.example.com/api/v1")

    def test_authorized_save_persists_and_shows_restart_notice(self):
        Session.token = "admin-jwt-token"
        with tempfile.TemporaryDirectory() as tmpdir:
            cfg_path = Path(tmpdir) / "server_config.json"
            page = self._make_page(cfg_path)
            page.server_url_input.setText("https://prod.example.com/api/v1/")

            ok = page.save_server_url_setting()
            self.assertTrue(ok)
            self.assertEqual(config.load_saved_server_url(config_path=cfg_path), "https://prod.example.com/api/v1")
            self.assertEqual(page.api_server_value.text(), "https://prod.example.com/api/v1")
            self.assertIn("Restart", page.feedback_label.text())


if __name__ == "__main__":
    unittest.main()
