"""Inline mode: prepare a video, keep it in a private channel, share it by file_id."""

import asyncio
import hashlib
import logging
import os
import tempfile
import time
from collections.abc import Callable
from urllib.parse import parse_qsl, urlencode, urlsplit

from aiogram import Bot, Dispatcher
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest
from aiogram.types import (
    FSInputFile,
    InlineQuery,
    InlineQueryResultArticle,
    InlineQueryResultCachedMpeg4Gif,
    InlineQueryResultCachedVideo,
    InlineQueryResultsButton,
    InputTextMessageContent,
    Message,
    User,
)

import media
import safety
import storage
from download_queue import DownloadQueue
from texts import TEXTS

WAIT_SECONDS = 8.0  # Telegram drops an inline query that is answered late
DEBOUNCE_SECONDS = 0.8  # a query arrives for almost every keystroke
FAILURE_MEMORY_SECONDS = 120
TRACKING_PARAMS = {"fbclid", "gclid", "igsh", "igshid", "si", "feature"}


class Unavailable(Exception):
    """Carries the text key that explains why there is no video."""

    def __init__(self, key: str) -> None:
        super().__init__(key)
        self.key = key


def media_key(url: str) -> str:
    """The same video should give the same key however it was shared."""
    parts = urlsplit(url)
    host = (parts.hostname or "").lower().removeprefix("www.").removeprefix("m.")
    path = parts.path.rstrip("/")
    query = [
        (k, v)
        for k, v in parse_qsl(parts.query, keep_blank_values=True)
        if k not in TRACKING_PARAMS and not k.startswith("utm_")
    ]
    video_id = None
    if host == "youtu.be":
        video_id = path.lstrip("/")
    elif host in ("youtube.com", "music.youtube.com"):
        if path == "/watch":
            video_id = dict(query).get("v")
        elif path.startswith(("/shorts/", "/live/", "/embed/")):
            video_id = path.split("/")[2]
    if video_id:
        return f"youtube:{video_id}"
    port = f":{parts.port}" if parts.port else ""
    return f"{host}{port}{path}?{urlencode(sorted(query))}"


def storage_channel_id() -> int | None:
    value = os.getenv("INLINE_STORAGE_CHANNEL_ID", "").strip()
    try:
        return int(value) if value else None
    except ValueError:
        logging.error("INLINE_STORAGE_CHANNEL_ID must be a number such as -1001234567890")
        return None


class InlineMode:
    def __init__(
        self,
        queue: DownloadQueue,
        limiter: safety.RateLimiter,
        max_pending: int,
        get_lang: Callable[[User], str],
    ) -> None:
        self.queue = queue
        self.limiter = limiter
        self.max_pending = max_pending
        self.get_lang = get_lang
        self.channel_id = storage_channel_id()
        self.jobs: dict[str, asyncio.Task] = {}
        self.failures: dict[str, tuple[float, str]] = {}
        self.latest_query: dict[int, str] = {}

    def register(self, dp: Dispatcher) -> None:
        dp.inline_query.register(self.handle)

    async def check_channel(self, bot: Bot) -> None:
        """Turn inline downloads off, with a clear log line, if the channel is unusable."""
        if self.channel_id is None:
            logging.warning("INLINE_STORAGE_CHANNEL_ID is not set: inline downloads are off")
            return
        try:
            chat = await bot.get_chat(self.channel_id)
            member = await bot.get_chat_member(self.channel_id, bot.id)
        except TelegramAPIError as error:
            logging.error("Cannot open the storage channel: %s", error)
            self.channel_id = None
            return
        if chat.type != "channel" or chat.username:
            logging.error("The storage chat must be a PRIVATE channel: inline downloads are off")
            self.channel_id = None
        elif member.status != "creator" and not getattr(member, "can_post_messages", False):
            logging.error("The bot needs the 'Post messages' admin right in the storage channel")
            self.channel_id = None
        else:
            logging.info("Inline mode storage channel is ready")

    async def handle(self, query: InlineQuery, bot: Bot) -> None:
        try:
            await self._answer(query, bot)
        except TelegramBadRequest as error:
            # Usually the query expired while the video was being prepared.
            logging.info("Inline answer rejected: %s", error)

    async def _answer(self, query: InlineQuery, bot: Bot) -> None:
        user_id = query.from_user.id
        lang = self.get_lang(query.from_user)
        texts = TEXTS[lang]
        self.latest_query[user_id] = query.id
        text = query.query.strip()

        if not text:
            help_result = InlineQueryResultArticle(
                id="help",
                title=texts["inline_help_title"],
                description=texts["inline_help"],
                input_message_content=InputTextMessageContent(message_text=texts["inline_help"]),
            )
            await self._reply(query, [help_result], texts["inline_open_bot"], "inline")
            return

        url = next((w for w in text.split() if w.lower().startswith(("http://", "https://"))), None)
        if not url:
            await self._reply(query, [], texts["inline_send_link"], "inline")
            return
        url = media.clean_url(url)
        try:
            await asyncio.wait_for(asyncio.to_thread(safety.validate_url, url), 5)
        except (safety.UnsafeURL, TimeoutError):
            await self._reply(query, [], texts["inline_bad_link"], "inline")
            return

        key = media_key(url)
        if (cached := storage.get_media(key)) and await self._send_cached(query, key, cached):
            return

        # Wait for the user to stop typing before starting a download.
        await asyncio.sleep(DEBOUNCE_SECONDS)
        if self.latest_query.get(user_id) != query.id:
            return

        token = hashlib.sha256(key.encode()).hexdigest()[:24]
        storage.save_link(token, url)
        start = f"dl_{token}"
        try:
            job = self._job(bot, key, url, user_id)
            # shield: the download carries on after this query stops waiting.
            item = await asyncio.wait_for(asyncio.shield(job), WAIT_SECONDS)
        except TimeoutError:
            await self._reply(query, [], texts["inline_preparing"], start)
        except Unavailable as error:
            await self._reply(query, [], texts[error.key], start)
        else:
            if not await self._send_cached(query, key, item):
                await self._reply(query, [], texts["inline_unavailable"], start)

    def _job(self, bot: Bot, key: str, url: str, user_id: int) -> asyncio.Task:
        """One download per video, shared by everyone who asks for it meanwhile."""
        if job := self.jobs.get(key):
            return job
        now = time.monotonic()
        if len(self.failures) > 200:
            expired = [k for k, (t, _) in self.failures.items() if now - t >= FAILURE_MEMORY_SECONDS]
            for k in expired:
                del self.failures[k]
        failed_at, reason = self.failures.get(key, (0.0, ""))
        if now - failed_at < FAILURE_MEMORY_SECONDS:
            raise Unavailable(reason)
        if self.channel_id is None:
            raise Unavailable("inline_unavailable")
        if self.queue.count(user_id) >= self.max_pending or not self.limiter.allow(user_id):
            raise Unavailable("inline_rate_limited")

        job = asyncio.create_task(self._prepare(bot, key, url, user_id))
        self.jobs[key] = job

        def finished(task: asyncio.Task) -> None:
            self.jobs.pop(key, None)
            if not task.cancelled():
                task.exception()  # already logged; nobody may be waiting any more

        job.add_done_callback(finished)
        return job

    async def _prepare(self, bot: Bot, key: str, url: str, user_id: int) -> dict:
        ticket = self.queue.join(user_id)
        try:
            await ticket.turn
            with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as temp_dir:
                option = media.Option("vauto", "video", "auto", media.AUTO_FORMAT)
                result = await asyncio.to_thread(media.fetch_sync, url, option, temp_dir)
                size = os.path.getsize(result.path)
                if size > media.MAX_TELEGRAM_SIZE:
                    raise Unavailable("inline_too_large")
                try:
                    sent = await bot.send_video(
                        self.channel_id,
                        FSInputFile(result.path),
                        duration=result.duration,
                        supports_streaming=True,
                        disable_notification=True,
                        request_timeout=300,
                    )
                except TelegramAPIError as error:
                    logging.error("Upload to the storage channel failed: %s", error)
                    raise Unavailable("inline_unavailable") from error

            item = _describe(sent)
            if not item:
                raise Unavailable("inline_unsupported")
            item |= {
                "url": url,
                "platform": result.platform,
                "title": result.title[:200],
                "duration": result.duration,
                "size": size,
            }
            storage.save_media(key, item)
            return item
        except Unavailable as error:
            self.failures[key] = (time.monotonic(), error.key)
            raise
        except Exception as error:
            logging.warning("Inline download failed for %s: %s", url, error)
            reason = {
                "fail_too_long": "inline_too_long",
                "fail_too_large": "inline_too_large",
            }.get(media.failure_reason(error), "inline_failed")
            self.failures[key] = (time.monotonic(), reason)
            raise Unavailable(reason) from error
        finally:
            self.queue.leave(ticket)

    async def _send_cached(self, query: InlineQuery, key: str, item: dict) -> bool:
        """Return False, and forget the entry, if Telegram rejects its file_id."""
        result_id = hashlib.sha256(key.encode()).hexdigest()[:32]
        caption = f"🎬 {item['title'][:950]}\n\n@Lyuboy_yuklabot"
        if item["kind"] == "animation":
            result = InlineQueryResultCachedMpeg4Gif(
                id=result_id, mpeg4_file_id=item["file_id"], title=item["title"], caption=caption
            )
        else:
            result = InlineQueryResultCachedVideo(
                id=result_id,
                video_file_id=item["file_id"],
                title=item["title"],
                description=item["platform"],
                caption=caption,
            )
        try:
            await query.answer([result], cache_time=0, is_personal=True)
        except TelegramBadRequest as error:
            message = str(error).lower()
            if "query is too old" in message or "query id is invalid" in message:
                return True  # the file is fine, the answer was just late
            logging.warning("Dropping a cached file Telegram rejected: %s", error)
            storage.delete_media(key)
            return False
        return True

    async def _reply(self, query: InlineQuery, results: list, button: str, start: str) -> None:
        await query.answer(
            results,
            cache_time=0,
            is_personal=True,
            button=InlineQueryResultsButton(text=button, start_parameter=start),
        )


def _describe(sent: Message) -> dict | None:
    # A video without sound comes back as an animation.
    for kind in ("video", "animation"):
        if file := getattr(sent, kind):
            return {"kind": kind, "file_id": file.file_id}
    return None
