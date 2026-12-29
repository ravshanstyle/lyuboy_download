"""YouTube login, retry and block rules. No network: yt-dlp calls are stand-ins.

Run: python -m unittest discover -s tests
"""

import base64
import io
import logging
import os
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import yt_dlp

import media
import safety
import youtube

URL = "https://youtu.be/abc"
BOT_CHECK = "ERROR: [youtube] abc: Sign in to confirm you\u2019re not a bot."
LATER = int(time.time()) + 86400


def cookies(expiry: int = LATER, secret: str = "s3cretvalue123") -> str:
    def line(domain, name):
        return f"{domain}\tTRUE\t/\tTRUE\t{expiry}\t{name}\t{secret}"

    return "\n".join(
        [
            "# Netscape HTTP Cookie File",
            line("#HttpOnly_.youtube.com", "LOGIN_INFO"),
            line(".youtube.com", "SAPISID"),
            line(".bank.example", "SESSION"),
        ]
    )


def encoded(text: str) -> str:
    return base64.b64encode(text.encode()).decode()


class YouTubeTest(unittest.TestCase):
    def setUp(self):
        clean = {k: v for k, v in os.environ.items() if not k.startswith("YOUTUBE_")}
        patches = [
            mock.patch.dict(os.environ, clean, clear=True),
            mock.patch.object(youtube, "_sleep"),
        ]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)
        youtube.reset()
        self.addCleanup(youtube.reset)

    def login(self, text: str | None = None):
        os.environ["YOUTUBE_COOKIES_B64"] = encoded(text or cookies())
        youtube.reset()

    def calls(self, *outcomes, url=URL, warning=None):
        """Run with an attempt that raises or returns each outcome in turn."""
        seen, queue = [], list(outcomes)

        def attempt(extra):
            seen.append(extra)
            if warning:
                extra["logger"].warning(warning)
            outcome = queue.pop(0)
            if outcome != "ok":
                raise yt_dlp.utils.DownloadError(outcome)
            return outcome

        try:
            return youtube.run(url, attempt), seen
        except yt_dlp.utils.DownloadError as error:
            return error, seen

    def test_only_youtube_links(self):
        for url in ("https://www.youtube.com/watch?v=a", "https://m.youtube.com/shorts/a", URL):
            self.assertTrue(youtube.is_youtube(url), url)
        for url in ("https://youtube.com.evil.example/a", "https://instagram.com/p/a"):
            self.assertFalse(youtube.is_youtube(url), url)
        self.login()
        self.assertEqual(self.calls("ok", url="https://tiktok.com/a")[1], [{}])

    def test_cookies_are_checked_and_filtered(self):
        kept = youtube.parse_cookies(cookies())
        self.assertIn("LOGIN_INFO", kept)
        self.assertNotIn("bank.example", kept)
        for text, reason in (
            ("sessionid=abc", "header"),
            ("# Netscape HTTP Cookie File\nbroken line", "damaged"),
            ("# Netscape HTTP Cookie File\n", "signed in"),
            (cookies(expiry=1000), "expired"),
        ):
            with self.assertRaisesRegex(youtube.BadCookies, reason):
                youtube.parse_cookies(text)

    def test_cookies_from_variable_or_file(self):
        self.login()
        self.assertEqual(youtube.state().auth, "on")
        _, seen = self.calls("ok")
        self.assertIsInstance(seen[0]["cookiefile"], io.StringIO)

        del os.environ["YOUTUBE_COOKIES_B64"]
        with tempfile.NamedTemporaryFile("w", suffix=".txt") as file:
            file.write(cookies())
            file.flush()
            os.environ["YOUTUBE_COOKIES_FILE"] = file.name
            youtube.reset()
            self.assertEqual(youtube.state().auth, "on")

    def test_without_usable_cookies_requests_go_out_without_login(self):
        for name, value in (
            ("YOUTUBE_COOKIES_B64", "%%%"),
            ("YOUTUBE_COOKIES_B64", encoded(cookies(expiry=1000))),
            ("YOUTUBE_COOKIES_FILE", "/nonexistent"),
            ("YOUTUBE_AUTH_ENABLED", "false"),
        ):
            with mock.patch.dict(os.environ, {name: value}):
                youtube.reset()
                result, seen = self.calls("ok")
                self.assertTrue(youtube.state().auth.startswith("off"), name)
                self.assertEqual(result, "ok")
                self.assertNotIn("cookiefile", seen[0])

    def test_403_is_retried_with_backoff_and_then_given_up(self):
        result, seen = self.calls("HTTP Error 403: Forbidden", "ok")
        self.assertEqual((result, len(seen)), ("ok", 2))
        _, seen = self.calls(*["HTTP Error 403: Forbidden"] * 3)
        self.assertEqual(len(seen), 3)
        self.assertEqual([c.args[0] for c in youtube._sleep.call_args_list], [2, 2, 4])

    def test_login_required_is_not_retried(self):
        error, seen = self.calls("Sign in to confirm your age")
        self.assertEqual(len(seen), 1)
        self.assertEqual(media.failure_reason(error), "fail_login")

    def test_block_with_cookies_pauses_at_once(self):
        self.login()
        error, seen = self.calls(BOT_CHECK)
        self.assertEqual(len(seen), 1)
        self.assertEqual(media.failure_reason(error), "fail_blocked")
        error, seen = self.calls("ok")
        self.assertEqual(seen, [], "no request during the pause")
        self.assertIsInstance(error, youtube.Blocked)
        youtube.state().blocked_until = 0
        self.assertEqual(self.calls("ok")[0], "ok")

    def test_block_without_cookies_pauses_after_two(self):
        self.calls(BOT_CHECK)
        self.assertEqual(len(self.calls(BOT_CHECK)[1]), 1)
        self.assertEqual(self.calls("ok")[1], [])

    def test_rejected_cookies_are_dropped(self):
        self.login()
        self.calls("ok", warning="The provided YouTube account cookies are no longer valid.")
        self.assertIn("rejected", youtube.state().auth)
        self.assertNotIn("cookiefile", self.calls("ok")[1][0])

    def test_refreshed_cookies_are_reused(self):
        self.login()

        def attempt(extra):
            extra["cookiefile"].seek(0)
            extra["cookiefile"].truncate()
            extra["cookiefile"].write(cookies(secret="refreshed-value"))

        youtube.run(URL, attempt)
        self.assertIn("refreshed-value", youtube.state().cookies)

    def test_provider_is_optional(self):
        os.environ["YOUTUBE_POT_SERVER_HOME"] = "/nonexistent"
        youtube.reset()
        result, seen = self.calls("ok")
        self.assertEqual((youtube.state().provider, result), ("unavailable", "ok"))
        self.assertNotIn("extractor_args", seen[0])

    def test_downloads_are_limited(self):
        running, peak = 0, 0
        lock = threading.Lock()

        def attempt(extra):
            nonlocal running, peak
            with lock:
                running += 1
                peak = max(peak, running)
            time.sleep(0.05)
            with lock:
                running -= 1

        threads = [threading.Thread(target=youtube.run, args=(URL, attempt)) for _ in range(6)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(peak, 2)

    def test_logs_hide_secrets(self):
        self.login()
        out = io.StringIO()
        formatter = safety.RedactingFormatter(logging.Formatter(), youtube.secrets)
        handler = logging.StreamHandler(out)
        handler.setFormatter(formatter)
        logger = logging.getLogger("redaction-test")
        logger.addHandler(handler)
        logger.propagate = False
        try:
            raise ValueError("s3cretvalue123")
        except ValueError:
            logger.exception(
                "cookie s3cretvalue123 https://x/videoplayback?pot=TOKENVALUE&a=1 "
                "https://api.telegram.org/bot123:AAbbCC/getMe"
            )
        for secret in ("s3cretvalue123", "TOKENVALUE", "123:AAbbCC"):
            self.assertNotIn(secret, out.getvalue())


if __name__ == "__main__":
    unittest.main()
