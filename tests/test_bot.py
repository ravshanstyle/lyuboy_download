"""Handler tests against a fake Telegram. Needs ffmpeg, no token or network.

Run: python -m unittest discover -s tests
"""

import asyncio
import datetime
import functools
import http.server
import importlib
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
TMP = tempfile.mkdtemp()
CHANNEL = -1001234567890
os.environ["RAILWAY_VOLUME_MOUNT_PATH"] = TMP
os.environ["INLINE_STORAGE_CHANNEL_ID"] = str(CHANNEL)

from aiogram import Bot
from aiogram.client.session.base import BaseSession
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError
from aiogram.types import Chat, Message, Update, User, Video

import bot as app
import inline
import media
import safety
import storage

# The test media server is on localhost, which the bot normally refuses.
REAL_IS_PUBLIC = safety.is_public_address
USER = User(id=1, is_bot=False, first_name="T", language_code="en")


class FakeTelegram(BaseSession):
    def __init__(self):
        super().__init__()
        self.calls, self.errors, self.counter = [], {}, 100

    async def close(self):
        pass

    async def stream_content(self, *args, **kwargs):
        yield b""

    async def make_request(self, bot, method, timeout=None):
        name = type(method).__name__
        self.calls.append(method)
        if name in self.errors:
            error, message = self.errors[name].pop(0)
            if not self.errors[name]:
                del self.errors[name]
            raise error(method=method, message=message)
        if name.startswith(("Send", "Edit")) and name != "SendChatAction":
            self.counter += 1
            extra = {}
            if name == "SendVideo":
                extra["video"] = Video(
                    file_id=f"file-{self.counter}", file_unique_id=f"u{self.counter}",
                    width=1, height=1, duration=1,
                )
            return Message(
                message_id=self.counter, date=datetime.datetime.now(),
                chat=Chat(id=1, type="private"), text="x", **extra,
            ).as_(bot)
        return True

    def of(self, name):
        return [c for c in self.calls if type(c).__name__ == name]


class Quiet(http.server.SimpleHTTPRequestHandler):
    def log_message(self, *args):
        pass


def setUpModule():
    global SERVER, BASE
    site = os.path.join(TMP, "site")
    os.makedirs(site)
    subprocess.run(
        "ffmpeg -loglevel error -y -f lavfi -i testsrc=s=320x240:d=2 -f lavfi -i sine=d=2 "
        f"-shortest -pix_fmt yuv420p {site}/clip.mp4",
        shell=True, check=True,
    )
    SERVER = http.server.ThreadingHTTPServer(
        ("127.0.0.1", 0), functools.partial(Quiet, directory=site)
    )
    threading.Thread(target=SERVER.serve_forever, daemon=True).start()
    BASE = f"http://127.0.0.1:{SERVER.server_port}"


def tearDownModule():
    SERVER.shutdown()
    shutil.rmtree(TMP, ignore_errors=True)


class BotTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        with storage.db:
            for table in ("media_cache", "links", "history", "playlist"):
                storage.db.execute(f"DELETE FROM {table}")
        self.telegram = FakeTelegram()
        self.bot = Bot("1:a", session=self.telegram)
        mode = app.inline_mode
        mode.channel_id = CHANNEL
        mode.jobs.clear()
        mode.failures.clear()
        app.download_limiter.hits.clear()
        app.link_limiter.hits.clear()
        self.patch(safety, "is_public_address", lambda a: a == "127.0.0.1" or REAL_IS_PUBLIC(a))
        self.patch(inline, "DEBOUNCE_SECONDS", 0.01)
        self.updates = 0

    def patch(self, target, name, value):
        patcher = mock.patch.object(target, name, value)
        patcher.start()
        self.addCleanup(patcher.stop)

    async def feed(self, **update):
        self.updates += 1
        await app.dp.feed_update(
            self.bot,
            Update.model_validate({"update_id": self.updates} | update, context={"bot": self.bot}),
        )

    def message(self, text):
        return {"message_id": 1, "date": 1, "chat": {"id": 1, "type": "private"},
                "from": USER, "text": text}

    async def inline(self, text):
        await self.feed(inline_query={"id": f"q{self.updates}", "from": USER,
                                      "query": text, "offset": ""})
        return self.telegram.of("AnswerInlineQuery")[-1]

    def fake_download(self, size=1000, delay=0.0, error=None):
        calls = []

        def fetch(url, option, temp_dir):
            calls.append(url)
            time.sleep(delay)
            if error:
                raise error
            path = os.path.join(temp_dir, "v.mp4")
            with open(path, "wb") as file:
                file.truncate(size)
            return media.Download(path, "Title", "Site", 2)

        self.patch(media, "fetch_sync", fetch)
        self.patch(safety, "validate_url", lambda url: None)
        return calls

    def assert_no_video(self, answer, text):
        self.assertEqual(answer.results, [])
        self.assertIn(text, answer.button.text)

    async def test_platform_links_reach_the_downloader(self):
        calls = self.fake_download()
        urls = [
            "https://www.youtube.com/watch?v=abc&t=4",
            "https://www.instagram.com/reel/abc/?igsh=1",
            "https://www.tiktok.com/@a/video/1?lang=en",
            "https://www.facebook.com/watch/?v=1",
        ]
        for url in urls:
            answer = await self.inline(url)
            self.assertEqual(answer.results[0].video_file_id[:5], "file-", url)
        self.assertEqual(calls, urls)
        self.assertEqual({c.chat_id for c in self.telegram.of("SendVideo")}, {CHANNEL})

    async def test_real_download_end_to_end_and_cache_hit(self):
        first = await self.inline(f"{BASE}/clip.mp4")
        second = await self.inline(f"{BASE}/clip.mp4")
        self.assertEqual(first.results[0].video_file_id, second.results[0].video_file_id)
        self.assertEqual(len(self.telegram.of("SendVideo")), 1)

    def test_same_video_has_one_key(self):
        keys = {inline.media_key(u) for u in (
            "https://youtu.be/abc?si=x", "https://www.youtube.com/watch?v=abc&t=9",
            "https://m.youtube.com/shorts/abc")}
        self.assertEqual(keys, {"youtube:abc"})

    async def test_unsupported_url(self):
        answer = await self.inline(f"{BASE}/missing-page")
        self.assert_no_video(answer, "failed")

    async def test_empty_query(self):
        answer = await self.inline("")
        self.assertEqual(answer.results[0].id, "help")

    async def test_simultaneous_requests_download_once(self):
        calls = self.fake_download(delay=0.2)
        url = "https://example.com/v"
        mode = app.inline_mode
        first = mode._job(self.bot, inline.media_key(url), url, 1)
        second = mode._job(self.bot, inline.media_key(url), url, 2)
        self.assertIs(first, second)
        await first
        self.assertEqual(len(calls), 1)

    async def test_slow_download_answers_honestly_and_finishes(self):
        self.fake_download(delay=0.3)
        self.patch(inline, "WAIT_SECONDS", 0.05)
        answer = await self.inline("https://example.com/slow")
        self.assert_no_video(answer, "Preparing")
        await asyncio.gather(*app.inline_mode.jobs.values())
        answer = await self.inline("https://example.com/slow")
        self.assertEqual(len(answer.results), 1)

    async def test_invalid_file_id_is_downloaded_again(self):
        calls = self.fake_download()
        await self.inline("https://example.com/v")
        self.telegram.errors["AnswerInlineQuery"] = [
            (TelegramBadRequest, "wrong file identifier")]
        answer = await self.inline("https://example.com/v")
        self.assertEqual(len(calls), 2)
        self.assertEqual(len(answer.results), 1)

    async def test_too_large(self):
        self.fake_download(size=media.MAX_TELEGRAM_SIZE + 1)
        answer = await self.inline("https://example.com/big")
        self.assert_no_video(answer, "50 MB")
        self.assertEqual(self.telegram.of("SendVideo"), [])

    async def test_download_failure_hides_details(self):
        self.fake_download(error=RuntimeError("secret /app/cookies.txt"))
        answer = await self.inline("https://example.com/v")
        self.assert_no_video(answer, "Download failed")
        self.assertNotIn("secret", answer.model_dump_json())
        self.assertIsNone(storage.get_media("example.com/v?"))

    async def test_channel_permission_failure(self):
        self.fake_download()
        self.telegram.errors["SendVideo"] = [(TelegramForbiddenError, "not enough rights")]
        answer = await self.inline("https://example.com/v")
        self.assert_no_video(answer, "Unavailable")
        self.assertNotIn(str(CHANNEL), answer.model_dump_json())

    async def test_channel_not_configured(self):
        calls = self.fake_download()
        app.inline_mode.channel_id = None
        answer = await self.inline("https://example.com/v")
        self.assert_no_video(answer, "Unavailable")
        self.assertEqual(calls, [])

    async def test_cache_survives_restart(self):
        self.fake_download()
        await self.inline("https://example.com/v")
        storage.db.close()
        importlib.reload(storage)
        self.assertTrue(storage.get_media("example.com/v?")["file_id"])

    async def test_cleanup_drops_old_entries(self):
        self.fake_download()
        await self.inline("https://example.com/v")
        with storage.db:
            storage.db.execute("UPDATE media_cache SET used = 0")
        storage.clean_cache()
        self.assertIsNone(storage.get_media("example.com/v?"))

    async def test_rate_limit(self):
        calls = self.fake_download()
        self.patch(app.download_limiter, "limit", 1)
        await self.inline("https://example.com/1")
        answer = await self.inline("https://example.com/2")
        self.assert_no_video(answer, "Limit")
        self.assertEqual(len(calls), 1)
        answer = await self.inline("https://example.com/1")  # cached results stay free
        self.assertEqual(len(answer.results), 1)

    async def test_private_addresses_are_refused(self):
        self.patch(safety, "is_public_address", REAL_IS_PUBLIC)
        for url in ("http://localhost/a", "http://127.0.0.1/a", "http://[::1]/a",
                    "http://10.0.0.1/a", "http://169.254.169.254/a", "http://[fd12::1]/a",
                    "http://[::ffff:127.0.0.1]/a", "http://db.railway.internal/a",
                    "file:///etc/passwd", "http://user:pw@example.com/"):
            with self.assertRaises(safety.UnsafeURL, msg=url):
                safety.validate_url(url)
        self.assert_no_video(await self.inline(f"{BASE}/clip.mp4"), "Invalid link")
        # The downloader itself refuses too, which is what covers redirects.
        with self.assertRaises(Exception):
            media.probe_sync(f"{BASE}/clip.mp4")

    async def test_instagram_cookies_come_from_the_variable(self):
        line = ".instagram.com\tTRUE\t/\tTRUE\t2147483647\tsessionid\tabc"
        url = "https://www.instagram.com/reel/a/"
        with mock.patch.dict(os.environ, {"INSTAGRAM_COOKIES": line}):
            with media.yt_dlp.YoutubeDL(media._base_options(url)) as ydl:
                self.assertEqual([c.name for c in ydl.cookiejar], ["sessionid"])
            self.assertNotIn("cookiefile", media._base_options("https://youtu.be/a"))

    def test_long_dash_is_restored(self):
        self.assertEqual(media.clean_url("https://x.test/a\u2014b"), "https://x.test/a--b")

    async def test_duration_limit(self):
        self.patch(media, "MAX_DURATION", 1)
        with self.assertRaises(media.Rejected):
            media._check_duration({"duration": 2})

    async def test_private_chat_still_downloads(self):
        await self.feed(message=self.message(f"{BASE}/clip.mp4"))
        keyboard = self.telegram.of("EditMessageText")[-1].reply_markup.inline_keyboard
        for data in (keyboard[0][0].callback_data, keyboard[1][0].callback_data):
            await self.feed(callback_query={"id": "c", "from": USER, "chat_instance": "i",
                                            "data": data, "message": self.message("p")})
        self.assertEqual(len(self.telegram.of("SendVideo")), 1)
        self.assertEqual(len(self.telegram.of("SendAudio")), 1)

    async def test_menu_buttons_still_answer(self):
        for text in ("/start", "🎧 My playlist", "📥 My downloads", "🌐 Change language",
                     "👤 Contact admin"):
            before = len(self.telegram.of("SendMessage"))
            await self.feed(message=self.message(text))
            self.assertGreater(len(self.telegram.of("SendMessage")), before, text)
        app.waiting_for_admin.clear()

    async def test_button_above_results_opens_the_video(self):
        self.fake_download()
        await self.inline("https://example.com/v")
        token = "abc"
        storage.save_link(token, "https://example.com/v")
        await self.feed(message=self.message(f"/start dl_{token}")
                        | {"entities": [{"type": "bot_command", "offset": 0, "length": 6}]})
        self.assertEqual(self.telegram.of("SendVideo")[-1].chat_id, 1)


if __name__ == "__main__":
    unittest.main()
