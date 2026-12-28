import asyncio
from collections import OrderedDict
import logging
import os
import re
import tempfile
import uuid

from aiogram import Bot, Dispatcher, F
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.enums import ChatAction
from aiogram.exceptions import TelegramNetworkError
from aiogram.filters import CommandStart
from aiogram.types import (
    CallbackQuery,
    FSInputFile,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)
from dotenv import load_dotenv
import yt_dlp

load_dotenv()

TOKEN = os.getenv("BOT_TOKEN")
MAX_TELEGRAM_SIZE = 50 * 1024 * 1024
MAX_CONCURRENT_DOWNLOADS = 3
MAX_CACHED_URLS = 2000
UPLOAD_TIMEOUT = 300  # 5 minutes for slower connections

URL_PATTERN = re.compile(r"https?://[^\s<>\"']+")

dp = Dispatcher()
download_semaphore = asyncio.Semaphore(MAX_CONCURRENT_DOWNLOADS)
url_cache: OrderedDict[str, str] = OrderedDict()


def save_url(url: str) -> str:
    req_id = uuid.uuid4().hex[:12]
    url_cache[req_id] = url
    if len(url_cache) > MAX_CACHED_URLS:
        url_cache.popitem(last=False)
    return req_id


def build_format_keyboard(req_id: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="🎬 Video (MP4)", callback_data=f"dl:video:{req_id}"),
                InlineKeyboardButton(text="🎵 Audio (MP3)", callback_data=f"dl:audio:{req_id}"),
            ]
        ]
    )


async def safe_edit(msg: Message, text: str) -> None:
    try:
        await msg.edit_text(text)
    except Exception:
        pass


def download_media_sync(url: str, mode: str, temp_dir: str) -> tuple[str, str]:
    outtmpl = os.path.join(temp_dir, "%(id)s.%(ext)s")

    if mode == "audio":
        ydl_opts = {
            "outtmpl": outtmpl,
            "format": "bestaudio/best",
            "noplaylist": True,
            "quiet": True,
            "no_warnings": True,
            "postprocessors": [
                {
                    "key": "FFmpegExtractAudio",
                    "preferredcodec": "mp3",
                    "preferredquality": "192",
                }
            ],
        }
    else:
        ydl_opts = {
            "outtmpl": outtmpl,
            "format": (
                "bestvideo[ext=mp4][filesize<45M]+bestaudio[ext=m4a]/"
                "best[ext=mp4][filesize<48M]/"
                "best[filesize<48M]/"
                "bestvideo[ext=mp4]+bestaudio[ext=m4a]/best"
            ),
            "merge_output_format": "mp4",
            "noplaylist": True,
            "quiet": True,
            "no_warnings": True,
        }

    if "instagram.com" in url.lower() and os.path.exists("cookies.txt"):
        ydl_opts["cookiefile"] = "cookies.txt"

    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        info = ydl.extract_info(url, download=True)
        title = info.get("title") or "Media"

        files = [
            os.path.join(temp_dir, f)
            for f in os.listdir(temp_dir)
            if os.path.isfile(os.path.join(temp_dir, f))
        ]
        if not files:
            raise FileNotFoundError("Download completed, but no output file was found.")

        expected_ext = ".mp3" if mode == "audio" else ".mp4"
        preferred = [f for f in files if f.lower().endswith(expected_ext)]
        filepath = max(preferred or files, key=os.path.getsize)

        return filepath, title


@dp.message(CommandStart())
async def cmd_start(message: Message) -> None:
    await message.answer(
        "Salom! 👋 Send me a link from **YouTube, Likee, X (Twitter), Facebook, "
        "Instagram, or TikTok**, and choose Video or Audio.",
        parse_mode="Markdown",
    )


@dp.message(F.text)
async def handle_link(message: Message) -> None:
    match = URL_PATTERN.search(message.text)
    if not match:
        await message.answer("Please send a valid link starting with http:// or https://")
        return

    url = match.group(0)
    req_id = save_url(url)
    await message.reply(
        "Choose download format:",
        reply_markup=build_format_keyboard(req_id),
    )


@dp.callback_query(F.data.startswith("dl:"))
async def handle_download_callback(callback: CallbackQuery) -> None:
    try:
        await callback.answer()
    except Exception:
        pass

    parts = callback.data.split(":", maxsplit=2)
    if len(parts) != 3:
        return

    _, mode, req_id = parts
    url = url_cache.get(req_id)

    if not url:
        await safe_edit(callback.message, "⏳ Link expired. Please send the link again.")
        return

    status_msg = await callback.message.edit_text(
        f"⏳ Downloading {'audio' if mode == 'audio' else 'video'}... please wait."
    )

    try:
        async with download_semaphore:
            with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as temp_dir:
                file_path, title = await asyncio.to_thread(
                    download_media_sync, url, mode, temp_dir
                )
                file_size = os.path.getsize(file_path)

                if file_size > MAX_TELEGRAM_SIZE:
                    size_mb = file_size / (1024 * 1024)
                    await safe_edit(
                        status_msg,
                        f"❌ File is {size_mb:.1f} MB, which exceeds Telegram's 50 MB bot limit.",
                    )
                    return

                await safe_edit(status_msg, "📤 Uploading to Telegram...")

                if mode == "audio":
                    await callback.bot.send_chat_action(
                        callback.message.chat.id, ChatAction.UPLOAD_VOICE
                    )
                    await callback.message.answer_audio(
                        audio=FSInputFile(file_path),
                        title=title[:64],
                        caption=f"🎵 {title[:950]}\n\n@Lyuboy_yuklabot",
                        request_timeout=UPLOAD_TIMEOUT,
                    )
                else:
                    await callback.bot.send_chat_action(
                        callback.message.chat.id, ChatAction.UPLOAD_VIDEO
                    )
                    await callback.message.answer_video(
                        video=FSInputFile(file_path),
                        caption=f"🎬 {title[:950]}\n\n@Lyuboy_yuklabot",
                        supports_streaming=True,
                        request_timeout=UPLOAD_TIMEOUT,
                    )

        try:
            await status_msg.delete()
        except Exception:
            pass

    except yt_dlp.utils.DownloadError as e:
        logging.warning("yt-dlp failed for %s: %s", url, e)
        await safe_edit(
            status_msg,
            "❌ Could not download this media. The post may be private, deleted, or blocked.",
        )
    except TelegramNetworkError as e:
        logging.warning("Telegram network error for %s: %s", url, e)
        await safe_edit(
            status_msg,
            "❌ Network error while uploading to Telegram. Please try again in a moment.",
        )
    except Exception as e:
        logging.exception("Unexpected error processing %s", url)
        await safe_edit(status_msg, f"❌ Error: {type(e).__name__}")


async def main() -> None:
    if not TOKEN or TOKEN == "YOUR_NEW_TELEGRAM_BOT_TOKEN_HERE":
        raise RuntimeError("Please set a valid BOT_TOKEN in your .env file.")

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
    )
    session = AiohttpSession(timeout=UPLOAD_TIMEOUT)
    bot = Bot(token=TOKEN, session=session)
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
