"""Limits that apply to every request, from private chat and inline mode alike.

Links are checked before use, and while yt-dlp works, name lookups that lead to
localhost or a private network are refused. The second check also covers
redirects and addresses found inside a page.
"""

import ipaddress
import logging
import re
import socket
import threading
import time
from collections import defaultdict, deque
from contextlib import contextmanager
from urllib.parse import urlsplit

BLOCKED_SUFFIXES = ("localhost", ".local", ".internal", ".lan", ".home.arpa")
MAX_URL_LENGTH = 2048

# A bot token in a Telegram API address, and PO Tokens in media addresses.
TOKEN_PATTERNS = re.compile(r"(/bot(?=\d+:)|[?&/](?:pot|po_token)[=/])[^\s/&\"']+")

_guard = threading.local()
_real_getaddrinfo = socket.getaddrinfo


class UnsafeURL(ValueError):
    pass


def is_public_address(address: str) -> bool:
    ip = ipaddress.ip_address(address.split("%")[0])
    ip = getattr(ip, "ipv4_mapped", None) or ip
    return ip.is_global and not ip.is_multicast


def _guarded_getaddrinfo(host, *args, **kwargs):
    results = _real_getaddrinfo(host, *args, **kwargs)
    if getattr(_guard, "active", False):
        if not all(is_public_address(r[4][0]) for r in results):
            raise socket.gaierror(socket.EAI_NONAME, "address is not public")
    return results


socket.getaddrinfo = _guarded_getaddrinfo


@contextmanager
def public_network_only():
    """Restrict name lookups made by the current thread."""
    previous = getattr(_guard, "active", False)
    _guard.active = True
    try:
        yield
    finally:
        _guard.active = previous


def validate_url(url: str) -> None:
    """Raise UnsafeURL unless this is an ordinary public http(s) link. Does DNS."""
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError as error:
        raise UnsafeURL("malformed") from error
    host = (parts.hostname or "").rstrip(".").lower()
    if (
        len(url) > MAX_URL_LENGTH
        or parts.scheme not in ("http", "https")
        or not host
        or parts.username
        or parts.password
        or host.endswith(BLOCKED_SUFFIXES)
    ):
        raise UnsafeURL("not allowed")
    try:
        results = _real_getaddrinfo(host, port or 443, type=socket.SOCK_STREAM)
    except (OSError, UnicodeError) as error:
        raise UnsafeURL("unknown host") from error
    if not all(is_public_address(r[4][0]) for r in results):
        raise UnsafeURL("private address")


class RedactingFormatter(logging.Formatter):
    """Removes secrets from every finished log line, tracebacks included."""

    def __init__(self, inner: logging.Formatter, secrets) -> None:
        super().__init__()
        self.inner = inner
        self.secrets = secrets

    def format(self, record: logging.LogRecord) -> str:
        text = self.inner.format(record)
        for secret in self.secrets():
            text = text.replace(secret, "[redacted]")
        return TOKEN_PATTERNS.sub(r"\1[redacted]", text)


def redact_logs(secrets) -> None:
    """`secrets` is called for each line and returns the strings to hide."""
    for handler in logging.getLogger().handlers:
        inner = handler.formatter or logging.Formatter()
        handler.setFormatter(RedactingFormatter(inner, secrets))


class RateLimiter:
    """At most `limit` actions per user in a sliding window."""

    def __init__(self, limit: int, window: float) -> None:
        self.limit = limit
        self.window = window
        self.hits: defaultdict[int, deque[float]] = defaultdict(deque)

    def allow(self, user_id: int) -> bool:
        now = time.monotonic()
        if len(self.hits) > 1000:
            stale = [uid for uid, q in self.hits.items() if not q or now - q[-1] > self.window]
            for uid in stale:
                del self.hits[uid]
        hits = self.hits[user_id]
        while hits and now - hits[0] > self.window:
            hits.popleft()
        if len(hits) >= self.limit:
            return False
        hits.append(now)
        return True
