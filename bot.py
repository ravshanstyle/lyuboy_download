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
    KeyboardButton,
    Message,
    ReplyKeyboardMarkup,
)
from dotenv import load_dotenv
import yt_dlp

import storage
from texts import LANGUAGES, TEXTS

load_dotenv()

TOKEN = os.getenv("BOT_TOKEN")
# The admin's username is never shown to users; messages are relayed by the bot.
ADMIN_USERNAME = "ravshanstyle"
# Optional. Otherwise the chat is remembered when the admin sends /start.
ADMIN_ID = os.getenv("ADMIN_ID", "").strip()
# First line of every relayed message, so a reply still finds the user after a restart.
RELAY_HEADER = re.compile(r"^📩 ID: (\d+)\n")
MAX_TELEGRAM_SIZE = 50 * 1024 * 1024
MAX_CONCURRENT_DOWNLOADS = 3
MAX_CACHED_URLS = 2000
UPLOAD_TIMEOUT = 300  # 5 minutes for slower connections

URL_PATTERN = re.compile(r"https?://[^\s<>\"']+")

dp = Dispatcher()
download_semaphore = asyncio.Semaphore(MAX_CONCURRENT_DOWNLOADS)
url_cache: OrderedDict[str, str] = OrderedDict()
PLAYLIST_PAGE_SIZE = 8
_saved_admin = ADMIN_ID or storage.get_setting("admin_chat_id") or ""
admin_chat_id: int | None = int(_saved_admin) if _saved_admin.isdigit() else None
waiting_for_admin: set[int] = set()


def get_lang(user) -> str:
    if saved := storage.get_language(user.id):
        return saved
    code = (user.language_code or "").split("-")[0]
    return code if code in LANGUAGES else "uz"


def build_menu_keyboard(lang: str) -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text=TEXTS[lang]["btn_playlist"])],
            [
                KeyboardButton(text=TEXTS[lang]["btn_admin"]),
                KeyboardButton(text=TEXTS[lang]["btn_language"]),
            ]
        ],
        resize_keyboard=True,
        is_persistent=True,
    )


def build_favorite_keyboard(lang: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=TEXTS[lang]["btn_favorite"], callback_data="fav")]
        ]
    )


def build_playlist_keyboard(items: list[tuple[int, str]], page: int) -> InlineKeyboardMarkup:
    pages = (len(items) - 1) // PLAYLIST_PAGE_SIZE + 1
    page = max(0, min(page, pages - 1))
    first = page * PLAYLIST_PAGE_SIZE
    rows = [
        [
            InlineKeyboardButton(text=f"▶️ {title[:40]}", callback_data=f"pl:play:{item_id}:{page}"),
            InlineKeyboardButton(text="❌", callback_data=f"pl:del:{item_id}:{page}"),
        ]
        for item_id, title in items[first : first + PLAYLIST_PAGE_SIZE]
    ]
    if pages > 1:
        nav = []
        if page > 0:
            nav.append(InlineKeyboardButton(text="⬅️", callback_data=f"pl:page:0:{page - 1}"))
        if page < pages - 1:
            nav.append(InlineKeyboardButton(text="➡️", callback_data=f"pl:page:0:{page + 1}"))
        rows.append(nav)
    return InlineKeyboardMarkup(inline_keyboard=rows)


def build_language_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=name, callback_data=f"lang:{code}")]
            for code, name in LANGUAGES.items()
        ]
    )


def save_url(url: str) -> str:
    req_id = uuid.uuid4().hex[:12]
    url_cache[req_id] = url
    if len(url_cache) > MAX_CACHED_URLS:
        url_cache.popitem(last=False)
    return req_id


def build_format_keyboard(req_id: str, lang: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text=TEXTS[lang]["btn_video"], callback_data=f"dl:video:{req_id}"),
                InlineKeyboardButton(text=TEXTS[lang]["btn_audio"], callback_data=f"dl:audio:{req_id}"),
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
    global admin_chat_id
    waiting_for_admin.discard(message.from_user.id)
    lang = get_lang(message.from_user)
    await message.answer(
        TEXTS[lang]["start"],
        parse_mode="Markdown",
        reply_markup=build_menu_keyboard(lang),
    )

    if (message.from_user.username or "").lower() == ADMIN_USERNAME:
        admin_chat_id = message.chat.id
        storage.set_setting("admin_chat_id", str(admin_chat_id))
        await message.answer(
            "✅ Siz admin sifatida ulandingiz. Foydalanuvchi xabarlari shu yerga keladi, "
            "javob berish uchun xabarga Reply qiling.\n\n"
            f"Sizning ID raqamingiz: {message.from_user.id}"
        )


def is_admin_reply(message: Message) -> bool:
    original = message.reply_to_message
    return bool(
        message.chat.id == admin_chat_id
        and original
        and original.from_user
        and original.from_user.id == message.bot.id
        and RELAY_HEADER.match(original.text or original.caption or "")
    )


@dp.message(is_admin_reply)
async def send_admin_reply(message: Message) -> None:
    original = message.reply_to_message
    user_id = int(RELAY_HEADER.match(original.text or original.caption).group(1))
    lang = storage.get_language(user_id) or "uz"
    try:
        await message.bot.send_message(user_id, TEXTS[lang]["admin_reply"])
        await message.copy_to(user_id)
    except Exception:
        logging.warning("Could not deliver admin reply to %s", user_id, exc_info=True)
        await message.answer("❌ Javob yuborilmadi. Foydalanuvchi botni bloklagan bo'lishi mumkin.")
        return
    await message.answer("✅ Javob yuborildi.")


@dp.message(F.text.in_({t["btn_admin"] for t in TEXTS.values()}))
async def contact_admin(message: Message) -> None:
    lang = get_lang(message.from_user)
    waiting_for_admin.add(message.from_user.id)
    await message.answer(TEXTS[lang]["admin"])


@dp.message(F.text.in_({t["btn_language"] for t in TEXTS.values()}))
async def choose_language(message: Message) -> None:
    waiting_for_admin.discard(message.from_user.id)
    lang = get_lang(message.from_user)
    await message.answer(
        TEXTS[lang]["choose_language"],
        reply_markup=build_language_keyboard(),
    )


@dp.callback_query(F.data.startswith("lang:"))
async def handle_language_callback(callback: CallbackQuery) -> None:
    try:
        await callback.answer()
    except Exception:
        pass

    lang = callback.data.split(":", maxsplit=1)[1]
    if lang not in LANGUAGES:
        return

    storage.set_language(callback.from_user.id, lang)
    # A new message is needed to replace the menu buttons at the bottom.
    await callback.message.answer(
        TEXTS[lang]["language_set"],
        reply_markup=build_menu_keyboard(lang),
    )


@dp.message(F.text.in_({t["btn_playlist"] for t in TEXTS.values()}))
async def show_playlist(message: Message) -> None:
    waiting_for_admin.discard(message.from_user.id)
    lang = get_lang(message.from_user)
    items = storage.list_items(message.from_user.id)
    if not items:
        await message.answer(TEXTS[lang]["playlist_empty"])
        return
    await message.answer(
        TEXTS[lang]["playlist_title"], reply_markup=build_playlist_keyboard(items, 0)
    )


@dp.callback_query(F.data == "fav")
async def add_favorite(callback: CallbackQuery) -> None:
    lang = get_lang(callback.from_user)
    message = callback.message
    # Telegram may turn a video without sound into an animation or a document.
    for kind in ("audio", "video", "animation", "document"):
        media = getattr(message, kind, None)
        if media:
            break
    else:
        await callback.answer()
        return

    title = (message.caption or "").split("\n")[0].lstrip("🎵🎬 ") or "Media"
    added = storage.add_item(
        callback.from_user.id, kind, media.file_id, media.file_unique_id, title[:100]
    )
    await callback.answer(TEXTS[lang]["favorite_added" if added else "favorite_exists"])


@dp.callback_query(F.data.startswith("pl:"))
async def handle_playlist_callback(callback: CallbackQuery) -> None:
    _, action, item_id, page = callback.data.split(":")
    user_id = callback.from_user.id
    lang = get_lang(callback.from_user)

    if action == "play":
        item = storage.get_item(user_id, int(item_id))
        await callback.answer()
        if item:
            kind, file_id, title = item
            send = getattr(callback.message, f"answer_{kind}")
            await send(file_id, caption=f"{title}\n\n@Lyuboy_yuklabot")
        return

    if action == "del":
        storage.delete_item(user_id, int(item_id))
    await callback.answer()

    items = storage.list_items(user_id)
    if not items:
        await safe_edit(callback.message, TEXTS[lang]["playlist_empty"])
        return
    try:
        await callback.message.edit_reply_markup(
            reply_markup=build_playlist_keyboard(items, int(page))
        )
    except Exception:
        pass


@dp.message(lambda message: message.from_user.id in waiting_for_admin)
async def forward_to_admin(message: Message) -> None:
    lang = get_lang(message.from_user)
    if not (message.text or message.photo or message.video or message.document
            or message.voice or message.audio):
        await message.answer(TEXTS[lang]["admin"])
        return

    user = message.from_user
    username = f" (@{user.username})" if user.username else ""
    header = f"📩 ID: {user.id}\n{user.full_name}{username}\n\n"
    try:
        if admin_chat_id is None:
            raise RuntimeError("Admin has not sent /start to the bot yet")
        if message.text:
            await message.bot.send_message(admin_chat_id, (header + message.text)[:4096])
        else:
            await message.copy_to(admin_chat_id, caption=(header + (message.caption or ""))[:1024])
    except Exception:
        logging.warning("Could not relay a message to the admin", exc_info=True)
        await message.answer(TEXTS[lang]["admin_failed"])
        return

    waiting_for_admin.discard(user.id)
    await message.answer(TEXTS[lang]["admin_sent"])


@dp.message(F.text)
async def handle_link(message: Message) -> None:
    lang = get_lang(message.from_user)
    match = URL_PATTERN.search(message.text)
    if not match:
        await message.answer(TEXTS[lang]["invalid_link"])
        return

    url = match.group(0)
    req_id = save_url(url)
    await message.reply(
        TEXTS[lang]["choose_format"],
        reply_markup=build_format_keyboard(req_id, lang),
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
    lang = get_lang(callback.from_user)

    if not url:
        await safe_edit(callback.message, TEXTS[lang]["expired"])
        return

    status_msg = await callback.message.edit_text(
        TEXTS[lang]["downloading_audio" if mode == "audio" else "downloading_video"]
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
                        TEXTS[lang]["too_large"].format(size=size_mb),
                    )
                    return

                await safe_edit(status_msg, TEXTS[lang]["uploading"])

                if mode == "audio":
                    await callback.bot.send_chat_action(
                        callback.message.chat.id, ChatAction.UPLOAD_VOICE
                    )
                    await callback.message.answer_audio(
                        audio=FSInputFile(file_path),
                        title=title[:64],
                        caption=f"🎵 {title[:950]}\n\n@Lyuboy_yuklabot",
                        request_timeout=UPLOAD_TIMEOUT,
                        reply_markup=build_favorite_keyboard(lang),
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
                        reply_markup=build_favorite_keyboard(lang),
                    )

        try:
            await status_msg.delete()
        except Exception:
            pass

    except yt_dlp.utils.DownloadError as e:
        logging.warning("yt-dlp failed for %s: %s", url, e)
        await safe_edit(
            status_msg,
            TEXTS[lang]["download_failed"],
        )
    except TelegramNetworkError as e:
        logging.warning("Telegram network error for %s: %s", url, e)
        await safe_edit(
            status_msg,
            TEXTS[lang]["network_error"],
        )
    except Exception as e:
        logging.exception("Unexpected error processing %s", url)
        await safe_edit(status_msg, TEXTS[lang]["error"].format(name=type(e).__name__))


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
