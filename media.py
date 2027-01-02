"""Link preview, format choices and downloading with yt-dlp."""

import html
import io
import json
import os
import re
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from dataclasses import dataclass

import yt_dlp

import safety
import youtube

MAX_TELEGRAM_SIZE = 50 * 1024 * 1024
# Stops a runaway source from filling the disk before the final size check.
MAX_SOURCE_BYTES = 300 * 1024 * 1024
MAX_DURATION = int(os.getenv("MAX_DURATION_SECONDS") or 3600)
DOWNLOAD_TIMEOUT = int(os.getenv("DOWNLOAD_TIMEOUT_SECONDS") or 600)
# Protocols fetched by yt-dlp itself, where the network check applies.
PROTOCOLS = {"http", "https", "m3u8", "m3u8_native", "http_dash_segments"}
QUALITIES = (1080, 720, 480, 360)
# The "auto" video choice prefers something that fits in Telegram's limit.
AUTO_FORMAT = (
    "bestvideo[ext=mp4][filesize<45M]+bestaudio[ext=m4a]/"
    "best[ext=mp4][filesize<48M]/"
    "best[filesize<48M]/"
    "bestvideo[ext=mp4]+bestaudio[ext=m4a]/best"
)


@dataclass(frozen=True)
class Option:
    code: str  # short id used in button data
    kind: str  # "video" or "audio"
    label: str
    format: str
    bitrate: str = ""  # MP3 bitrate; empty keeps the original audio
    size: int | None = None  # estimated bytes


class Rejected(Exception):
    """Media that breaks a limit; `key` names the text that explains it."""

    def __init__(self, key: str) -> None:
        super().__init__(key)
        self.key = key


@dataclass(frozen=True)
class Download:
    path: str
    title: str
    platform: str
    duration: int | None


@dataclass(frozen=True)
class Preview:
    title: str
    platform: str
    duration: int | None
    thumbnail: str | None
    options: list[Option]


def _base_options(url: str) -> dict:
    opts = {
        "noplaylist": True,
        "playlist_items": "1",
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
        "socket_timeout": 30,
        "hls_prefer_native": True,
    }
    if "instagram.com" in url.lower():
        # The text of a Netscape cookies.txt, for posts Instagram hides from visitors.
        if cookies := os.getenv("INSTAGRAM_COOKIES", "").strip():
            opts["cookiefile"] = io.StringIO(f"# Netscape HTTP Cookie File\n{cookies}\n")
        elif os.path.exists("cookies.txt"):
            opts["cookiefile"] = "cookies.txt"
    elif "tiktok.com" in url.lower():
        try:
            import curl_cffi  # noqa: F401
            from yt_dlp.networking.impersonate import ImpersonateTarget
            opts["impersonate"] = ImpersonateTarget("chrome")
        except ImportError:
            pass
    return opts


def _size(fmt: dict, duration: float | None) -> int | None:
    if size := fmt.get("filesize") or fmt.get("filesize_approx"):
        return int(size)
    if duration and fmt.get("tbr"):
        return int(fmt["tbr"] * 1000 / 8 * duration)
    return None


def _quality(fmt: dict) -> int | None:
    # The short side, so a vertical 1080x1920 video counts as 1080p.
    sides = [s for s in (fmt.get("width"), fmt.get("height")) if s]
    return min(sides) if sides else None


def build_options(info: dict) -> list[Option]:
    """Only offer what the source says it has."""
    duration = info.get("duration")
    formats = info.get("formats") or [info]
    videos = [f for f in formats if f.get("vcodec") != "none" and _quality(f)]
    audios = [f for f in formats if f.get("vcodec") == "none" and f.get("acodec") != "none"]
    best_audio = max(audios, key=lambda f: f.get("abr") or f.get("tbr") or 0, default=None)

    options = [Option("vauto", "video", "auto", AUTO_FORMAT)]
    for quality in QUALITIES:
        # Sources label e.g. 718 or 1078 lines; treat them as 720p and 1080p.
        matching = [f for f in videos if quality - 8 <= _quality(f) <= quality + 8]
        if not matching:
            continue
        fmt = max(
            matching,
            key=lambda f: (
                f.get("ext") == "mp4",
                str(f.get("vcodec")).startswith(("avc", "h264")),
                f.get("tbr") or 0,
            ),
        )
        fid = fmt["format_id"]
        size = _size(fmt, duration)
        if fmt.get("acodec") == "none":
            selector = f"{fid}+ba[ext=m4a]/{fid}+ba/{fid}"
            audio_size = _size(best_audio, duration) if best_audio else None
            size = size + (audio_size or 0) if size else None
        else:
            selector = fid
        options.append(Option(f"v{quality}", "video", f"{quality}p", selector, size=size))

    has_audio = best_audio or any(f.get("acodec") != "none" for f in formats)
    if not has_audio:
        return options

    def mp3_size(kbps: int) -> int | None:
        return int(kbps * 1000 / 8 * duration) if duration else None

    bitrates = ["128", "192"]
    # 320 kbps only makes sense when the source audio is really that rich.
    if best_audio and (best_audio.get("abr") or 0) >= 256:
        bitrates.append("320")
    for kbps in bitrates:
        options.append(
            Option(f"a{kbps}", "audio", f"MP3 {kbps}", "bestaudio/best", kbps, mp3_size(int(kbps)))
        )
    m4a = [f for f in audios if f.get("ext") == "m4a"]
    if m4a:
        fmt = max(m4a, key=lambda f: f.get("abr") or f.get("tbr") or 0)
        options.append(
            Option("am4a", "audio", "M4A", "bestaudio[ext=m4a]", size=_size(fmt, duration))
        )
    return options


def _check_duration(info: dict) -> None:
    if (
        info.get("is_live")
        or info.get("live_status") in ("is_live", "is_upcoming")
        or (info.get("duration") or 0) > MAX_DURATION
    ):
        raise Rejected("fail_too_long")


def clean_url(url: str) -> str:
    """Undo phone keyboards turning "--" inside a link into a long dash."""
    return url.replace("\u2014", "--")


def resolve_instagram_share(url: str) -> str:
    """Follow Instagram /share/... redirect links to the canonical /p/ or /reel/ URL."""
    if "instagram.com/share/" not in url.lower():
        return url
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"}, method="HEAD")
    try:
        with safety.public_network_only(), urllib.request.urlopen(req, timeout=10) as resp:
            return resp.geturl() or url
    except Exception:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        try:
            with safety.public_network_only(), urllib.request.urlopen(req, timeout=10) as resp:
                return resp.geturl() or url
        except Exception:
            return url


def probe_sync(url: str) -> Preview:
    url = resolve_instagram_share(url)
    def extract(extra: dict) -> dict:
        with safety.public_network_only(), yt_dlp.YoutubeDL(_base_options(url) | extra) as ydl:
            return ydl.extract_info(url, download=False)

    info = youtube.run(url, extract)
    if "entries" in info:
        entries = [e for e in info["entries"] if e]
        if not entries:
            raise yt_dlp.utils.DownloadError("No media found")
        info = entries[0]
    _check_duration(info)
    duration = info.get("duration")
    return Preview(
        title=info.get("title") or "Media",
        platform=info.get("extractor_key") or "Web",
        duration=int(duration) if duration else None,
        thumbnail=info.get("thumbnail"),
        options=build_options(info),
    )


def download_sync(url: str, option: Option, temp_dir: str) -> tuple[str, str]:
    result = fetch_sync(url, option, temp_dir)
    return result.path, result.title


def fetch_sync(url: str, option: Option, temp_dir: str) -> Download:
    """The one downloader, used by private chat and inline mode."""
    deadline = 0.0  # set when the first attempt starts, not while queueing

    def check(info: dict, *, incomplete: bool = False) -> None:
        _check_duration(info)
        protocols = str(info.get("protocol") or "https").split("+")
        if not incomplete and not PROTOCOLS.issuperset(protocols):
            raise Rejected("fail_unsupported")

    def watch(progress: dict) -> None:
        if time.monotonic() > deadline:
            raise Rejected("fail_timeout")
        if (progress.get("downloaded_bytes") or 0) > MAX_SOURCE_BYTES:
            raise Rejected("fail_too_large")

    opts = _base_options(url) | {
        "outtmpl": os.path.join(temp_dir, "%(id)s.%(ext)s"),
        "format": option.format,
        "match_filter": check,
        "progress_hooks": [watch],
    }
    if option.kind == "video":
        opts["merge_output_format"] = "mp4"
    elif option.bitrate:
        opts["postprocessors"] = [
            {
                "key": "FFmpegExtractAudio",
                "preferredcodec": "mp3",
                "preferredquality": option.bitrate,
            }
        ]

    def extract(extra: dict) -> dict:
        nonlocal deadline
        deadline = deadline or time.monotonic() + DOWNLOAD_TIMEOUT
        with safety.public_network_only(), yt_dlp.YoutubeDL(opts | extra) as ydl:
            return ydl.extract_info(url, download=True)

    info = youtube.run(url, extract)
    if "entries" in info:
        info = next((e for e in info["entries"] if e), info)

    files = [
        e.path for e in os.scandir(temp_dir)
        if e.is_file() and not e.name.lower().endswith((".part", ".ytdl", ".temp"))
    ]
    if not files:
        raise FileNotFoundError("Download completed, but no output file was found.")
    expected = ".mp4" if option.kind == "video" else ".mp3" if option.bitrate else ".m4a"
    preferred = [f for f in files if f.lower().endswith(expected)]
    duration = info.get("duration")
    return Download(
        path=max(preferred or files, key=os.path.getsize),
        title=info.get("title") or "Media",
        platform=info.get("extractor_key") or "Web",
        duration=int(duration) if duration else None,
    )


def tiktok_photos_sync(url: str) -> tuple[str, list[str]] | None:
    """Fallback for TikTok /photo/ slideshows that yt-dlp does not support."""
    if "tiktok.com" not in url.lower():
        return None
    api_url = f"https://www.tikwm.com/api/?{urllib.parse.urlencode({'url': url})}"
    req = urllib.request.Request(api_url, headers={"User-Agent": "Mozilla/5.0"})
    with safety.public_network_only(), urllib.request.urlopen(req, timeout=15) as resp:
        payload = json.loads(resp.read().decode("utf-8"))
    if payload.get("code") != 0:
        return None
    data = payload.get("data") or {}
    images = [u for u in (data.get("images") or []) if isinstance(u, str) and u.startswith("https://")]
    if not images:
        return None
    title = (data.get("title") or "TikTok").strip()
    return title, images


def instagram_photos_sync(url: str) -> tuple[str, list[str]] | None:
    """Fallback for Instagram photo/carousel posts with no video."""
    url = resolve_instagram_share(url)
    match = re.search(r"instagram\.com/(?:p|reel|tv)/([A-Za-z0-9_-]+)", url)
    if not match:
        return None
    shortcode = match.group(1)
    embed_url = f"https://www.instagram.com/p/{shortcode}/embed/captioned/"
    req = urllib.request.Request(embed_url, headers={"User-Agent": "Mozilla/5.0"})
    with safety.public_network_only(), urllib.request.urlopen(req, timeout=15) as resp:
        page = resp.read().decode("utf-8", errors="ignore")

    images: list[str] = []
    seen: set[str] = set()
    for raw in re.findall(r'"display_url"\s*:\s*"([^"]+)"', page):
        img = raw.encode("utf-8").decode("unicode_escape").replace("\\/", "/")
        if img.startswith("https://") and img not in seen:
            seen.add(img)
            images.append(img)
    if not images:
        for raw in re.findall(r'class="EmbeddedMediaImage"[^>]*src="([^"]+)"', page):
            img = html.unescape(raw)
            if img.startswith("https://") and img not in seen:
                seen.add(img)
                images.append(img)
    if not images:
        return None
    return "Instagram", images


IMAGE_EXTENSIONS = (".jpg", ".jpeg", ".png", ".webp")


def gallery_photos_sync(url: str, temp_dir: str, limit: int = 10) -> tuple[str, list[str]] | None:
    """Universal photo fallback using gallery-dl (no shell, bounded count & time)."""
    cmd = [
        sys.executable,
        "-m",
        "gallery_dl",
        "--dest",
        temp_dir,
        "--range",
        f"1-{limit}",
        "--no-mtime",
        "--no-part",
        url,
    ]
    try:
        subprocess.run(
            cmd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None

    images: list[str] = []
    for root, _, files in os.walk(temp_dir):
        for name in sorted(files):
            if name.lower().endswith(IMAGE_EXTENSIONS):
                images.append(os.path.join(root, name))
                if len(images) >= limit:
                    break
        if len(images) >= limit:
            break
    if not images:
        return None
    host = (urllib.parse.urlsplit(url).hostname or "Photo").removeprefix("www.")
    return host, images


def failure_reason(error: Exception) -> str:
    """Map a yt-dlp error to a text key."""
    if isinstance(error, Rejected):
        return error.key
    if isinstance(error, youtube.Blocked):
        return "fail_blocked"
    message = str(error).lower()
    for key, needles in (
        ("fail_format", ("requested format is not available",)),
        ("fail_login", ("private", "log in", "login", "sign in", "cookies")),
        ("fail_unsupported", ("unsupported url",)),
        ("fail_gone", ("unavailable", "removed", "deleted", "http error 404")),
    ):
        if any(n in message for n in needles):
            return key
    return "download_failed"
