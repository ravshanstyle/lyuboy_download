import asyncio
from collections import OrderedDict
import logging
import os
import re
import tempfile
import uuid
from dataclasses import dataclass

from aiogram import Bot, Dispatcher, F
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.enums import ChatAction
from aiogram.exceptions import TelegramBadRequest, TelegramNetworkError
from aiogram.filters import CommandObject, CommandStart
from aiogram.types import (
    CallbackQuery,
    FSInputFile,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InputMediaPhoto,
    KeyboardButton,
    Message,
    ReplyKeyboardMarkup,
)
from dotenv import load_dotenv
import yt_dlp

import media
import safety
import storage
import youtube
from download_queue import DownloadQueue, Ticket
from inline import InlineMode, media_key
from texts import LANGUAGES, TEXTS

load_dotenv()

TOKEN = os.getenv("BOT_TOKEN")
# The admin's username is never shown to users; messages are relayed by the bot.
ADMIN_USERNAME = "ravshanstyle"
# Optional. Otherwise the chat is remembered when the admin sends /start.
ADMIN_ID = os.getenv("ADMIN_ID", "").strip()
# First line of every relayed message, so a reply still finds the user after a restart.
RELAY_HEADER = re.compile(r"^📩 ID: (\d+)\n")
MAX_CONCURRENT_DOWNLOADS = 3
MAX_PENDING_PER_USER = 5
MAX_CACHED_URLS = 2000
UPLOAD_TIMEOUT = 300  # 5 minutes for slower connections

URL_PATTERN = re.compile(r"https?://[^\s<>\"']+")

dp = Dispatcher()
download_queue = DownloadQueue(MAX_CONCURRENT_DOWNLOADS)
probe_semaphore = asyncio.Semaphore(MAX_CONCURRENT_DOWNLOADS)
PROBE_TIMEOUT = 90
# Per user, over ten minutes. Downloads are shared by private chat and inline mode.
link_limiter = safety.RateLimiter(30, 600)
download_limiter = safety.RateLimiter(20, 600)


@dataclass
class Request:
    url: str
    preview: media.Preview


request_cache: OrderedDict[str, Request] = OrderedDict()
# Requests that are still waiting, by history id, so they can be cancelled.
tickets: dict[int, Ticket] = {}
PLAYLIST_PAGE_SIZE = 8
_saved_admin = ADMIN_ID or storage.get_setting("admin_chat_id") or ""
admin_chat_id: int | None = int(_saved_admin) if _saved_admin.isdigit() else None
waiting_for_admin: set[int] = set()
waiting_for_broadcast: set[int] = set()
ADMIN_BROADCAST_BTN = "📢 E'lon tarqatish"


def get_lang(user) -> str:
    storage.track_user(user.id)
    if saved := storage.get_language(user.id):
        return saved
    code = (user.language_code or "").split("-")[0]
    return code if code in LANGUAGES else "uz"


def build_menu_keyboard(lang: str, user_id: int | None = None) -> ReplyKeyboardMarkup:
    rows = [
        [
            KeyboardButton(text=TEXTS[lang]["btn_playlist"]),
            KeyboardButton(text=TEXTS[lang]["btn_history"]),
        ],
        [
            KeyboardButton(text=TEXTS[lang]["btn_admin"]),
            KeyboardButton(text=TEXTS[lang]["btn_language"]),
        ],
    ]
    if user_id is not None and admin_chat_id is not None and user_id == admin_chat_id:
        rows.append([KeyboardButton(text=ADMIN_BROADCAST_BTN)])
    return ReplyKeyboardMarkup(
        keyboard=rows,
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


def save_request(request: Request) -> str:
    req_id = uuid.uuid4().hex[:12]
    request_cache[req_id] = request
    if len(request_cache) > MAX_CACHED_URLS:
        request_cache.popitem(last=False)
    return req_id


def too_big(option: media.Option) -> bool:
    return bool(option.size and option.size > media.MAX_TELEGRAM_SIZE)


def option_text(option: media.Option, lang: str) -> str:
    text = TEXTS[lang]["btn_auto"] if option.code == "vauto" else (
        f"{'🎬' if option.kind == 'video' else '🎵'} {option.label}"
    )
    if option.size:
        text += f" · ~{max(1, round(option.size / (1024 * 1024)))} MB"
    return f"{text} ⚠️" if too_big(option) else text


def build_format_keyboard(req_id: str, options: list[media.Option], lang: str) -> InlineKeyboardMarkup:
    rows = []
    for kind in ("video", "audio"):
        buttons = [
            InlineKeyboardButton(text=option_text(o, lang), callback_data=f"dl:{o.code}:{req_id}")
            for o in options
            if o.kind == kind
        ]
        rows += [buttons[i : i + 2] for i in range(0, len(buttons), 2)]
    return InlineKeyboardMarkup(inline_keyboard=rows)


def preview_text(preview: media.Preview, lang: str) -> str:
    lines = [preview.title[:700], f"🌐 {preview.platform}"]
    if preview.duration:
        minutes, seconds = divmod(preview.duration, 60)
        hours, minutes = divmod(minutes, 60)
        clock = f"{hours}:{minutes:02}:{seconds:02}" if hours else f"{minutes}:{seconds:02}"
        lines.append(f"⏱ {TEXTS[lang]['duration']}: {clock}")
    lines += ["", TEXTS[lang]["choose_format"]]
    if any(too_big(o) for o in preview.options):
        lines.append(TEXTS[lang]["size_warning"])
    return "\n".join(lines)


async def safe_edit(msg: Message, text: str) -> None:
    try:
        await msg.edit_text(text)
    except Exception:
        pass


@dp.message(CommandStart())
async def cmd_start(message: Message, command: CommandObject) -> None:
    global admin_chat_id
    waiting_for_admin.discard(message.from_user.id)
    waiting_for_broadcast.discard(message.from_user.id)
    lang = get_lang(message.from_user)
    if (message.from_user.username or "").lower() == ADMIN_USERNAME:
        admin_chat_id = message.chat.id
        storage.set_setting("admin_chat_id", str(admin_chat_id))
    await message.answer(
        TEXTS[lang]["start"],
        parse_mode="Markdown",
        reply_markup=build_menu_keyboard(lang, message.chat.id),
    )

    if (message.from_user.username or "").lower() == ADMIN_USERNAME:
        await message.answer(
            "✅ Siz admin sifatida ulandingiz. Foydalanuvchi xabarlari shu yerga keladi, "
            "javob berish uchun xabarga Reply qiling.\n\n"
            f"Sizning ID raqamingiz: {message.from_user.id}"
        )

    # The button above inline results opens the chat with the link attached.
    if command.args and command.args.startswith("dl_"):
        if url := storage.get_link(command.args.removeprefix("dl_")):
            await open_link(message, url, lang)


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


@dp.message(F.text == ADMIN_BROADCAST_BTN)
async def start_broadcast(message: Message) -> None:
    if admin_chat_id is None or message.chat.id != admin_chat_id:
        return
    waiting_for_admin.discard(message.from_user.id)
    waiting_for_broadcast.add(message.from_user.id)
    count = len(storage.all_user_ids())
    await message.answer(
        f"📢 E'lon xabarini yuboring (matn, rasm, video...).\n"
        f"Jami foydalanuvchilar: {count}\n\n"
        f"Bekor qilish uchun /cancel yuboring."
    )


@dp.message(lambda message: message.from_user.id in waiting_for_broadcast)
async def send_broadcast(message: Message) -> None:
    if admin_chat_id is None or message.chat.id != admin_chat_id:
        waiting_for_broadcast.discard(message.from_user.id)
        return
    waiting_for_broadcast.discard(message.from_user.id)
    if message.text and message.text.strip().lower() == "/cancel":
        await message.answer("🚫 E'lon tarqatish bekor qilindi.")
        return
    user_ids = storage.all_user_ids()
    status_msg = await message.answer(f"📤 Yuborilmoqda... (0/{len(user_ids)})")
    sent = 0
    failed = 0
    for uid in user_ids:
        try:
            await message.copy_to(uid)
            sent += 1
        except Exception:
            failed += 1
        await asyncio.sleep(0.05)
    await safe_edit(
        status_msg,
        f"✅ E'lon yakunlandi!\n"
        f"Yuborildi: {sent}\n"
        f"Yuborilmadi (bloklagan/xato): {failed}",
    )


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
        reply_markup=build_menu_keyboard(lang, callback.message.chat.id),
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


def build_history(user_id: int, lang: str) -> tuple[str, InlineKeyboardMarkup | None]:
    items = storage.list_history(user_id)
    if not items:
        return TEXTS[lang]["history_empty"], None

    icons = {"pending": "⏳", "done": "✅", "failed": "❌", "cancelled": "🚫"}
    lines = [TEXTS[lang]["history_title"], ""]
    again, rows = [], []
    for number, (item_id, title, platform, label, status, created) in enumerate(items, 1):
        lines.append(f"{number}. {icons[status]} {title[:60]}\n    {platform} · {label} · {created[:16]}")
        if status == "pending":
            ticket = tickets.get(item_id)
            if ticket and download_queue.position(ticket):
                rows.append([InlineKeyboardButton(
                    text=f"{TEXTS[lang]['btn_cancel']} #{number}", callback_data=f"cancel:{item_id}"
                )])
        else:
            again.append(InlineKeyboardButton(text=f"🔁 {number}", callback_data=f"h:again:{item_id}"))
    rows += [again[i : i + 4] for i in range(0, len(again), 4)]
    if again:
        rows.append([InlineKeyboardButton(text=TEXTS[lang]["btn_clear"], callback_data="h:clear:0")])
    return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=rows)


@dp.message(F.text.in_({t["btn_history"] for t in TEXTS.values()}))
async def show_history(message: Message) -> None:
    waiting_for_admin.discard(message.from_user.id)
    text, keyboard = build_history(message.from_user.id, get_lang(message.from_user))
    await message.answer(text, reply_markup=keyboard)


@dp.callback_query(F.data.startswith("h:"))
async def handle_history_callback(callback: CallbackQuery) -> None:
    try:
        await callback.answer()
    except Exception:
        pass
    parts = callback.data.split(":")
    if len(parts) != 3:
        return
    _, action, item_id = parts
    user_id = callback.from_user.id
    lang = get_lang(callback.from_user)

    if action == "clear":
        storage.clear_history(user_id)
        text, keyboard = build_history(user_id, lang)
        try:
            await callback.message.edit_text(text, reply_markup=keyboard)
        except Exception:
            pass
        return

    item = storage.get_history(user_id, int(item_id))
    if item:
        url, title, platform, kind, label, fmt, bitrate = item
        option = media.Option("again", kind, label, fmt, bitrate)
        await run_download(callback, url, title, platform, option)


@dp.callback_query(F.data.startswith("cancel:"))
async def handle_cancel(callback: CallbackQuery) -> None:
    lang = get_lang(callback.from_user)
    item_id = int(callback.data.split(":")[1])
    ticket = tickets.get(item_id)
    if ticket and ticket.user_id == callback.from_user.id and download_queue.cancel(ticket):
        await callback.answer(TEXTS[lang]["cancelled"])
    else:
        await callback.answer(TEXTS[lang]["cannot_cancel"])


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

    await process_link(message, media.clean_url(match.group(0)), lang)


async def open_link(message: Message, url: str, lang: str) -> None:
    """A link handed over from inline mode: send the saved video if there is one."""
    key = media_key(url)
    if item := storage.get_media(key):
        send = message.answer_animation if item["kind"] == "animation" else message.answer_video
        try:
            await send(
                item["file_id"],
                caption=f"🎬 {item['title'][:950]}\n\n@Lyuboy_yuklabot",
                reply_markup=build_favorite_keyboard(lang),
            )
            return
        except TelegramBadRequest:
            storage.delete_media(key)
    await process_link(message, url, lang)


async def process_link(message: Message, url: str, lang: str) -> None:
    if not link_limiter.allow(message.chat.id):
        await message.answer(TEXTS[lang]["rate_limited"])
        return
    try:
        await asyncio.wait_for(asyncio.to_thread(safety.validate_url, url), 5)
    except (safety.UnsafeURL, TimeoutError):
        await message.answer(TEXTS[lang]["invalid_link"])
        return

    status = await message.reply(TEXTS[lang]["checking"])
    try:
        async with probe_semaphore:
            preview = await asyncio.wait_for(
                asyncio.to_thread(media.probe_sync, url), PROBE_TIMEOUT
            )
    except (yt_dlp.utils.DownloadError, media.Rejected) as e:
        err_lower = str(e).lower()
        photos = None
        if isinstance(e, yt_dlp.utils.DownloadError):
            fallback = None
            if "tiktok.com" in url.lower() and "unsupported url" in err_lower:
                fallback = media.tiktok_photos_sync
            elif "instagram.com" in url.lower() and (
                "no video in this post" in err_lower or "no video formats found" in err_lower
            ):
                fallback = media.instagram_photos_sync
            if fallback:
                try:
                    photos = await asyncio.wait_for(asyncio.to_thread(fallback, url), 20)
                except Exception as photo_err:
                    logging.warning("Photo fallback failed for %s: %s", url, photo_err)
        if photos:
            title, images = photos
            caption = f"🖼 {title[:950]}\n\n@Lyuboy_yuklabot"
            try:
                if len(images) == 1:
                    await message.answer_photo(images[0], caption=caption)
                else:
                    for i in range(0, len(images), 10):
                        chunk = images[i : i + 10]
                        group = [
                            InputMediaPhoto(
                                media=img,
                                caption=caption if (i == 0 and idx == 0) else None,
                            )
                            for idx, img in enumerate(chunk)
                        ]
                        await message.answer_media_group(group)
                try:
                    await status.delete()
                except Exception:
                    pass
                return
            except Exception as send_err:
                logging.warning("Failed to send photos for %s: %s", url, send_err)
        if isinstance(e, yt_dlp.utils.DownloadError):
            with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as temp_dir:
                try:
                    gallery = await asyncio.wait_for(
                        asyncio.to_thread(media.gallery_photos_sync, url, temp_dir), 35
                    )
                except Exception as gallery_err:
                    logging.warning("gallery-dl fallback failed for %s: %s", url, gallery_err)
                    gallery = None
                if gallery:
                    title, paths = gallery
                    caption = f"🖼 {title[:950]}\n\n@Lyuboy_yuklabot"
                    try:
                        if len(paths) == 1:
                            await message.answer_photo(FSInputFile(paths[0]), caption=caption)
                        else:
                            group = [
                                InputMediaPhoto(
                                    media=FSInputFile(p),
                                    caption=caption if idx == 0 else None,
                                )
                                for idx, p in enumerate(paths[:10])
                            ]
                            await message.answer_media_group(group)
                        try:
                            await status.delete()
                        except Exception:
                            pass
                        return
                    except Exception as send_err:
                        logging.warning("Failed to send gallery-dl photos for %s: %s", url, send_err)
        logging.warning("yt-dlp could not read %s: %s", url, e)
        await safe_edit(status, TEXTS[lang][media.failure_reason(e)])
        return
    except Exception as e:
        logging.exception("Unexpected error reading %s", url)
        await safe_edit(status, TEXTS[lang]["error"].format(name=type(e).__name__))
        return

    req_id = save_request(Request(url, preview))
    text = preview_text(preview, lang)
    keyboard = build_format_keyboard(req_id, preview.options, lang)
    if preview.thumbnail:
        try:
            await message.reply_photo(preview.thumbnail, caption=text[:1024], reply_markup=keyboard)
        except Exception:
            # Telegram cannot fetch every source's thumbnail.
            logging.info("Thumbnail rejected for %s", url, exc_info=True)
        else:
            try:
                await status.delete()
            except Exception:
                pass
            return
    await status.edit_text(text, reply_markup=keyboard)


@dp.callback_query(F.data.startswith("dl:"))
async def handle_download_callback(callback: CallbackQuery) -> None:
    try:
        await callback.answer()
    except Exception:
        pass

    parts = callback.data.split(":", maxsplit=2)
    if len(parts) != 3:
        return

    _, code, req_id = parts
    request = request_cache.get(req_id)
    option = request and next((o for o in request.preview.options if o.code == code), None)

    if not option:
        await callback.message.answer(TEXTS[get_lang(callback.from_user)]["expired"])
        return

    await run_download(
        callback, request.url, request.preview.title, request.preview.platform, option
    )


async def wait_for_turn(ticket: Ticket, status_msg: Message, item_id: int, lang: str) -> None:
    """Keep the queue position up to date. Raises CancelledError if cancelled."""
    cancel = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text=TEXTS[lang]["btn_cancel"], callback_data=f"cancel:{item_id}")
    ]])
    while not ticket.turn.done():
        position = download_queue.position(ticket)
        if position != ticket.position_shown:
            ticket.position_shown = position
            try:
                await status_msg.edit_text(
                    TEXTS[lang]["queued"].format(position=position), reply_markup=cancel
                )
            except Exception:
                pass
        await asyncio.wait({ticket.turn}, timeout=3)
    ticket.turn.result()


async def run_download(
    callback: CallbackQuery, url: str, title: str, platform: str, option: media.Option
) -> None:
    lang = get_lang(callback.from_user)
    user_id = callback.from_user.id
    if download_queue.count(user_id) >= MAX_PENDING_PER_USER:
        await callback.message.answer(TEXTS[lang]["queue_full"].format(limit=MAX_PENDING_PER_USER))
        return
    if not download_limiter.allow(user_id):
        await callback.message.answer(TEXTS[lang]["rate_limited"])
        return

    ticket = download_queue.join(user_id)
    status = "failed"
    item_id = None
    status_msg = None
    try:
        item_id = storage.add_history(
            user_id, url, title[:200], platform, option.kind, option.label,
            option.format, option.bitrate,
        )
        tickets[item_id] = ticket
        downloading = TEXTS[lang][f"downloading_{option.kind}"]
        queued = not ticket.turn.done()
        status_msg = await callback.message.answer(f"{downloading}\n{title[:100]}")
        if queued:
            await wait_for_turn(ticket, status_msg, item_id, lang)
            await safe_edit(status_msg, f"{downloading}\n{title[:100]}")

        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as temp_dir:
            file_path, title = await asyncio.to_thread(media.download_sync, url, option, temp_dir)
            file_size = os.path.getsize(file_path)

            if file_size > media.MAX_TELEGRAM_SIZE:
                size_mb = file_size / (1024 * 1024)
                await safe_edit(status_msg, TEXTS[lang]["too_large"].format(size=size_mb))
                return

            await safe_edit(status_msg, TEXTS[lang]["uploading"])

            if option.kind == "audio":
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

        status = "done"
        # The new media message notifies the user that it is ready.
        await safe_edit(status_msg, TEXTS[lang]["ready"])

    except asyncio.CancelledError:
        if not ticket.turn.cancelled():
            raise  # the bot is shutting down
        status = "cancelled"
        await safe_edit(status_msg, TEXTS[lang]["cancelled"])
    except (yt_dlp.utils.DownloadError, media.Rejected) as e:
        logging.warning("yt-dlp failed for %s: %s", url, e)
        await safe_edit(status_msg, TEXTS[lang][media.failure_reason(e)])
    except TelegramNetworkError as e:
        logging.warning("Telegram network error for %s: %s", url, e)
        await safe_edit(status_msg, TEXTS[lang]["network_error"])
    except Exception as e:
        logging.exception("Unexpected error processing %s", url)
        if status_msg:
            await safe_edit(status_msg, TEXTS[lang]["error"].format(name=type(e).__name__))
    finally:
        download_queue.leave(ticket)
        if item_id is not None:
            tickets.pop(item_id, None)
            storage.finish_history(item_id, status)


inline_mode = InlineMode(download_queue, download_limiter, MAX_PENDING_PER_USER, get_lang)
inline_mode.register(dp)


async def main() -> None:
    if not TOKEN or TOKEN == "YOUR_NEW_TELEGRAM_BOT_TOKEN_HERE":
        raise RuntimeError("Please set a valid BOT_TOKEN in your .env file.")

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
    )
    instagram = os.getenv("INSTAGRAM_COOKIES", "").splitlines()
    hidden = [TOKEN, *(line.split("\t")[-1] for line in instagram)]
    safety.redact_logs(lambda: [s for s in hidden if len(s) >= 8] + youtube.secrets())
    youtube.log_status()
    storage.fail_interrupted()
    storage.clean_cache()
    session = AiohttpSession(timeout=UPLOAD_TIMEOUT)
    bot = Bot(token=TOKEN, session=session)
    await inline_mode.check_channel(bot)
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
