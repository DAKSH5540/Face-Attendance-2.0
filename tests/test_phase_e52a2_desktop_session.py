import sys
import unittest
from pathlib import Path

DESKTOP_DIR = Path(__file__).resolve().parents[1] / "desktop-app"
if str(DESKTOP_DIR) not in sys.path:
    sys.path.insert(0, str(DESKTOP_DIR))

from core.session import Session


class PhaseE52a2DesktopSessionTestCase(unittest.TestCase):
    def setUp(self):
        Session.clear()

    def tearDown(self):
        Session.clear()

    def test_01_empty_initial_session(self):
        self.assertIsNone(Session.token)
        self.assertIsNone(Session.user)
        self.assertFalse(Session.is_authenticated())

    def test_02_set_read_and_clear_session_in_memory_only(self):
        Session.set("human-jwt-token-123", user={"email": "admin@example.invalid"})
        self.assertEqual(Session.token, "human-jwt-token-123")
        self.assertEqual(Session.user, {"email": "admin@example.invalid"})
        self.assertTrue(Session.is_authenticated())

        Session.clear()
        self.assertIsNone(Session.token)
        self.assertIsNone(Session.user)
        self.assertFalse(Session.is_authenticated())

    def test_03_empty_token_rejected(self):
        with self.assertRaises(ValueError):
            Session.set("   ")


if __name__ == "__main__":
    unittest.main()
