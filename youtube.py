"""Everything that applies to YouTube only.

Login cookies of a dedicated account, the PO Token provider, limited retries,
and a pause when YouTube blocks the server. Cookies stay in memory: they are
never written to disk by the bot.
"""

import base64
import binascii
import io
import logging
import os
import shutil
import threading
import time
from urllib.parse import urlsplit

import yt_dlp

log = logging.getLogger("youtube")

HOSTS = ("youtube.com", "youtu.be", "youtube-nocookie.com")
SESSION_COOKIES = ("SAPISID", "__Secure-1PAPISID", "__Secure-3PAPISID")
ATTEMPTS = 3
TRANSIENT = (
    "http error 403",
    "http error 500",
    "http error 502",
    "http error 503",
    "timed out",
    "connection reset",
    "connection aborted",
    "remote end closed",
    "temporary failure",
)
BLOCKED = ("not a bot", "http error 429", "rate-limited by youtube")
_sleep = time.sleep


class Blocked(yt_dlp.utils.DownloadError):
    """YouTube refuses this server. Asking again right away only makes it worse."""


class BadCookies(ValueError):
    pass


def is_youtube(url: str) -> bool:
    host = (urlsplit(url).hostname or "").rstrip(".").lower()
    return any(host == h or host.endswith("." + h) for h in HOSTS)


def _flag(name: str, default: bool = True) -> bool:
    value = os.getenv(name, "").strip().lower()
    return default if not value else value not in ("0", "false", "no", "off")


def _number(name: str, default: int) -> int:
    try:
        return int(os.getenv(name) or default)
    except ValueError:
        return default


def parse_cookies(text: str) -> str:
    """Check a Netscape cookies.txt and keep only its YouTube and Google lines.

    Error messages never contain any part of the file.
    """
    lines = text.lstrip("\ufeff").splitlines()
    if not lines or not lines[0].startswith(("# Netscape HTTP Cookie File", "# HTTP Cookie File")):
        raise BadCookies("not a Netscape cookies.txt file (the header line is missing)")
    kept, found = ["# Netscape HTTP Cookie File"], {}
    for line in lines[1:]:
        if not line.strip() or (line.startswith("#") and not line.startswith("#HttpOnly_")):
            continue
        fields = line.split("\t")
        if len(fields) != 7 or not fields[4].isdigit():
            raise BadCookies("not a Netscape cookies.txt file (a line is damaged)")
        domain = fields[0].removeprefix("#HttpOnly_").lstrip(".").lower()
        youtube = domain == "youtube.com" or domain.endswith(".youtube.com")
        if not (youtube or domain == "google.com" or domain.endswith(".google.com")):
            continue
        kept.append(line)
        if youtube:
            found[fields[5]] = int(fields[4])
    sessions = [found[n] for n in SESSION_COOKIES if n in found]
    if "LOGIN_INFO" not in found or not sessions:
        raise BadCookies("no YouTube login cookies: export them while signed in")

    def expired(expiry: int) -> bool:
        return 0 < expiry < time.time()

    if expired(found["LOGIN_INFO"]) or all(map(expired, sessions)):
        raise BadCookies("the login cookies have expired: export them again")
    return "\n".join(kept) + "\n"


class _State:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.slots = threading.BoundedSemaphore(max(1, _number("YOUTUBE_MAX_CONCURRENT", 2)))
        self.cooldown = _number("YOUTUBE_BLOCK_COOLDOWN_SECONDS", 900)
        self.blocked_until = 0.0
        self.strikes = 0
        self.cookies: str | None = None
        self.hidden: set[str] = set()  # every cookie value seen, old ones included
        self.auth = "off (no cookies configured)"
        self._load_cookies()
        self.pot_home = os.getenv("YOUTUBE_POT_SERVER_HOME") or "/opt/bgutil/server"
        if not _flag("YOUTUBE_POT_ENABLED"):
            self.provider = "off"
        elif os.path.isdir(os.path.join(self.pot_home, "node_modules")) and shutil.which("deno"):
            self.provider = "ready"
        else:
            self.provider = "unavailable"
        # Loads the plugins now: two first requests doing it at once break them.
        yt_dlp.YoutubeDL({"quiet": True}).close()

    def _load_cookies(self) -> None:
        if not _flag("YOUTUBE_AUTH_ENABLED"):
            self.auth = "off (YOUTUBE_AUTH_ENABLED)"
            return
        encoded = "".join(os.getenv("YOUTUBE_COOKIES_B64", "").split())
        path = os.getenv("YOUTUBE_COOKIES_FILE", "").strip()
        try:
            if encoded:
                text = base64.b64decode(encoded, validate=True).decode("utf-8")
            elif path:
                with open(path, encoding="utf-8") as file:
                    text = file.read()
            else:
                return
            self.use(parse_cookies(text))
            self.auth = "on"
        except BadCookies as error:
            self.auth = f"off ({error})"
        except (binascii.Error, UnicodeError):
            self.auth = "off (YOUTUBE_COOKIES_B64 is not valid base64 of a text file)"
        except OSError as error:
            self.auth = f"off (cannot read YOUTUBE_COOKIES_FILE: {error.strerror})"

    def use(self, cookies: str) -> None:
        self.cookies = cookies
        self.hidden.update(line.split("\t")[-1] for line in cookies.splitlines()[1:])


_state: _State | None = None
_state_lock = threading.Lock()


def state() -> _State:
    global _state
    with _state_lock:
        if _state is None:
            _state = _State()
        return _state


def reset() -> None:
    """Forget everything, so the variables are read again."""
    global _state
    with _state_lock:
        _state = None


def log_status() -> None:
    current = state()
    level = logging.INFO if current.auth == "on" else logging.WARNING
    log.log(level, "YouTube login: %s", current.auth)
    level = logging.WARNING if current.provider == "unavailable" else logging.INFO
    log.log(level, "YouTube PO Token provider: %s", current.provider)


def secrets() -> list[str]:
    """Strings that must never reach a log."""
    values = ["".join(os.getenv("YOUTUBE_COOKIES_B64", "").split()), *list(state().hidden)]
    return [v for v in values if len(v) >= 8]


class _Logger:
    """Receives yt-dlp's messages for one attempt."""

    def __init__(self) -> None:
        self.warnings: list[str] = []

    def debug(self, message: str) -> None:
        # Provider and JavaScript challenge steps. The local ping is expected to fail.
        if ("[pot" in message or "[jsc" in message) and "127.0.0.1:4416" not in message:
            log.info("%s", message)

    def info(self, message: str) -> None:
        self.debug(message)

    def warning(self, message: str) -> None:
        if message.lower() not in self.warnings:
            self.warnings.append(message.lower())
            log.warning("yt-dlp: %s", message)

    def error(self, message: str) -> None:
        pass  # the raised exception carries it and is logged once

    def saw(self, *needles: str) -> bool:
        return any(n in w for w in self.warnings for n in needles)


def _backoff(attempt: int) -> float:
    return min(2**attempt, 10)


def _options(current: _State, cookies: io.StringIO | None, logger: _Logger) -> dict:
    opts = {
        "logger": logger,
        "no_warnings": False,
        "socket_timeout": 20,
        "retries": 3,
        "fragment_retries": 3,
        "extractor_retries": 1,
        "retry_sleep_functions": {k: _backoff for k in ("http", "fragment", "extractor")},
        "sleep_interval_requests": 0.75,
    }
    if cookies is not None:
        opts["cookiefile"] = cookies
    if current.provider == "ready":
        clients = os.getenv("YOUTUBE_PLAYER_CLIENTS") or "default,mweb"
        opts["extractor_args"] = {
            "youtubepot-bgutilscript": {"server_home": [current.pot_home]},
            "youtube": {"player_client": [c.strip() for c in clients.split(",")]},
        }
    return opts


def diagnose(message: str, logger: _Logger) -> str:
    message = message.lower()
    if any(n in message for n in BLOCKED):
        return "blocked"
    if logger.saw("challenge solving failed", "no supported javascript runtime"):
        return "javascript-runtime"
    if any(n in message for n in TRANSIENT):
        return "forbidden" if "http error 403" in message else "network"
    if any(n in message for n in ("sign in", "private video", "members-only", "confirm your age")):
        return "login-required"
    return "other"


def _check_pause(current: _State) -> None:
    if (left := current.blocked_until - time.monotonic()) > 0:
        raise Blocked(f"YouTube is blocking this server; paused for {int(left)} more seconds")


def run(url: str, attempt):
    """Call `attempt(extra_yt_dlp_options)`, adding the YouTube rules when they apply."""
    if not is_youtube(url):
        return attempt({})
    current = state()
    _check_pause(current)
    if not current.slots.acquire(timeout=60):
        raise yt_dlp.utils.DownloadError("Too many YouTube downloads at once")
    try:
        _check_pause(current)  # it may have started while this request was waiting
        for number in range(1, ATTEMPTS + 1):
            logger = _Logger()
            used = current.cookies
            buffer = io.StringIO(used) if used else None
            try:
                result = attempt(_options(current, buffer, logger))
            except yt_dlp.utils.DownloadError as error:
                kind = diagnose(str(error), logger)
                provider = current.provider
                if provider == "ready" and any("[pot" in w for w in logger.warnings):
                    provider = "failed"
                log.warning(
                    "YouTube failed: reason=%s login=%s provider=%s attempt=%d/%d",
                    kind,
                    "cookies" if used else "none",
                    provider,
                    number,
                    ATTEMPTS,
                )
                if kind == "blocked":
                    _strike(current, bool(used))
                    raise Blocked(str(error)) from error
                if kind not in ("network", "forbidden") or number == ATTEMPTS:
                    raise
                _sleep(_backoff(number))
            else:
                current.strikes = 0
                return result
            finally:
                if used:
                    _after_login(current, buffer, logger)
    finally:
        current.slots.release()


def _strike(current: _State, with_cookies: bool) -> None:
    with current.lock:
        current.strikes += 1
        # With the account, stop at once; without it, one odd video is not a block.
        if current.strikes >= (1 if with_cookies else 2):
            current.blocked_until = time.monotonic() + current.cooldown
            log.error(
                "YouTube is blocking this server (bot check or rate limit). "
                "No YouTube requests for %d seconds.",
                current.cooldown,
            )


def _after_login(current: _State, buffer: io.StringIO, logger: _Logger) -> None:
    with current.lock:
        if logger.saw("cookies are no longer valid"):
            current.cookies = None
            current.auth = "off (YouTube rejected the cookies: export them again)"
            log.error("YouTube login: %s", current.auth)
        elif current.cookies:
            # yt-dlp saves cookies YouTube refreshed; keep them while the bot runs.
            try:
                current.use(parse_cookies(buffer.getvalue()))
            except BadCookies:
                pass
