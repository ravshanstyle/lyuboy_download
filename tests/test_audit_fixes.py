"""Unit tests for audit fixes (no aiogram dependency)."""

import os
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import media
import safety
import storage
import youtube


class AuditFixesTest(unittest.TestCase):
    def test_sqlite_wal_and_busy_timeout(self):
        mode = storage.db.execute("PRAGMA journal_mode;").fetchone()[0]
        timeout = storage.db.execute("PRAGMA busy_timeout;").fetchone()[0]
        self.assertEqual(mode.lower(), "wal")
        self.assertGreaterEqual(timeout, 5000)

    def test_live_status_rejected(self):
        for status in ("is_live", "is_upcoming"):
            with self.assertRaises(media.Rejected):
                media._check_duration({"live_status": status})

    def test_rate_limiter_prunes_inactive_users(self):
        limiter = safety.RateLimiter(limit=2, window=0.01)
        for uid in range(1005):
            limiter.allow(uid)
        self.assertEqual(len(limiter.hits), 1005)
        import time
        time.sleep(0.02)
        limiter.allow(9999)
        self.assertEqual(len(limiter.hits), 1)
        self.assertIn(9999, limiter.hits)

    def test_youtube_reset_uses_lock(self):
        youtube.reset()
        self.assertIsNone(youtube._state)


if __name__ == "__main__":
    unittest.main()
