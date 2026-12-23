from __future__ import annotations

import hmac
import ipaddress
import secrets
import time
from collections import deque
from typing import Any
from urllib.parse import urlsplit

SESSION_COOKIE = "serialhub_session"

MAX_BODY_BYTES = 1_048_576

CONTENT_SECURITY_POLICY = (
    "default-src 'self'; "
    "base-uri 'self'; "
    "form-action 'self'; "
    "frame-ancestors 'none'; "
    "object-src 'none'; "
    "script-src 'self'; "
    "style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data: https: http:; "
    "font-src 'self'; "
    "connect-src 'self'; "
    "media-src 'none'; "
    "worker-src 'none'"
)


SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS", "TRACE"})


def validate_http_url(value: str, *, allow_empty: bool = False, max_length: int = 2048) -> str:
    """Validate an admin-configured base URL and strip a trailing slash.

    Only http(s) URLs without embedded credentials, queries or fragments are allowed.
    """
    raw = str(value or "").strip()
    if not raw:
        if allow_empty:
            return ""
        raise ValueError("URL не может быть пустым")
    if len(raw) > max_length:
        raise ValueError("URL слишком длинный")
    if any(ord(ch) <= 32 or ord(ch) == 127 for ch in raw):
        raise ValueError("URL не должен содержать пробелы и управляющие символы")
    try:
        parsed = urlsplit(raw)
    except ValueError as exc:
        raise ValueError("Некорректный URL") from exc
    if parsed.scheme.lower() not in {"http", "https"}:
        raise ValueError("URL должен начинаться с http:// или https://")
    if not parsed.netloc or not parsed.hostname:
        raise ValueError("URL должен содержать адрес сервера")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("URL не должен содержать логин и пароль")
    if parsed.query:
        raise ValueError("URL не должен содержать параметры запроса (?)")
    if parsed.fragment:
        raise ValueError("URL не должен содержать фрагмент (#...)")
    if "\\" in raw:
        raise ValueError("URL содержит недопустимый символ")
    try:
        parsed.port
    except ValueError as exc:
        raise ValueError("Некорректный порт в URL") from exc
    return raw.rstrip("/")


def is_http_url(value: Any, *, max_length: int = 2048) -> str | None:
    """Return a trimmed http(s) URL or None when the value is unsafe/unsupported.

    Used for links that came from external trackers/metadata and are shown in the UI.
    """
    raw = str(value or "").strip()
    if not raw or len(raw) > max_length:
        return None
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in raw):
        return None
    try:
        parsed = urlsplit(raw)
    except ValueError:
        return None
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.netloc or not parsed.hostname:
        return None
    if parsed.username is not None or parsed.password is not None:
        return None
    return raw


def _split_host_port(host_header: str | None) -> tuple[str, int | None]:
    host = str(host_header or "").strip().lower()
    if not host:
        return "", None
    if host.startswith("["):
        end = host.find("]")
        if end == -1:
            return "", None
        hostname = host[1:end]
        rest = host[end + 1 :]
        if rest.startswith(":") and rest[1:].isdigit():
            return hostname, int(rest[1:])
        return hostname, None
    if host.count(":") == 1:
        name, port_text = host.rsplit(":", 1)
        if port_text.isdigit():
            return name, int(port_text)
    return host, None


def host_allowed(host_header: str | None, allowed_hosts: tuple[str, ...] | list[str] = ()) -> bool:
    """Protect against DNS-rebinding and Host-header attacks.

    Loopback, IP literals, single-label names (Docker services) and local
    network suffixes are always accepted so local/LAN installs keep working.
    Custom domains must be listed in SERIALHUB_ALLOWED_HOSTS (or use ``*``).
    """
    patterns = [str(item).strip().lower().rstrip(".") for item in (allowed_hosts or ()) if str(item).strip()]
    if "*" in patterns:
        return True
    hostname, _ = _split_host_port(host_header)
    hostname = hostname.rstrip(".")
    if not hostname:
        return False
    if hostname == "localhost":
        return True
    try:
        ipaddress.ip_address(hostname)
        return True
    except ValueError:
        pass
    if "." not in hostname:
        return True
    if hostname.endswith((".local", ".lan", ".home", ".internal", ".localdomain")):
        return True
    for pattern in patterns:
        pattern_host, _ = _split_host_port(pattern)
        candidate = pattern_host or pattern
        if candidate.startswith("*."):
            suffix = candidate[1:]
            if hostname.endswith(suffix) and hostname != suffix[1:]:
                return True
        elif hostname == candidate:
            return True
    return False


def origin_allowed(origin: str | None, host_header: str | None) -> bool:
    """Check that a browser-sent Origin header belongs to this host."""
    if not origin:
        return True
    origin = origin.strip()
    if origin.lower() == "null":
        return False
    try:
        parsed = urlsplit(origin)
    except ValueError:
        return False
    scheme = parsed.scheme.lower()
    if scheme not in {"http", "https"} or not parsed.hostname:
        return False
    if parsed.username is not None or parsed.password is not None:
        return False
    try:
        origin_port = parsed.port or (443 if scheme == "https" else 80)
    except ValueError:
        return False
    host, host_port = _split_host_port(host_header)
    if not host:
        return False
    if host_port is None:
        host_port = 443 if scheme == "https" else 80
    return parsed.hostname.lower().rstrip(".") == host.rstrip(".") and origin_port == host_port


class AuthManager:
    """Optional single-password web login with server-side sessions."""

    def __init__(
        self,
        password: str = "",
        *,
        session_ttl: int = 30 * 24 * 3600,
        max_failures: int = 8,
        failure_window: int = 600,
    ):
        self._password = password or ""
        self.session_ttl = int(session_ttl)
        self.max_failures = max_failures
        self.failure_window = failure_window
        self._sessions: dict[str, float] = {}
        self._failures: dict[str, deque[float]] = {}

    @property
    def enabled(self) -> bool:
        return bool(self._password.strip())

    def verify_password(self, candidate: str) -> bool:
        if not self.enabled:
            return False
        return hmac.compare_digest(
            str(candidate or "").encode("utf-8"),
            self._password.encode("utf-8"),
        )

    def _cleanup_sessions(self) -> None:
        now = time.time()
        expired = [token for token, expires in self._sessions.items() if expires <= now]
        for token in expired:
            self._sessions.pop(token, None)

    def create_session(self) -> str:
        self._cleanup_sessions()
        token = secrets.token_urlsafe(32)
        self._sessions[token] = time.time() + self.session_ttl
        if len(self._sessions) > 128:
            for token in sorted(self._sessions, key=self._sessions.get)[: len(self._sessions) - 64]:
                self._sessions.pop(token, None)
        return token

    def is_authenticated(self, token: str | None) -> bool:
        if not token:
            return False
        expires = self._sessions.get(token)
        if expires is None:
            return False
        if expires <= time.time():
            self._sessions.pop(token, None)
            return False
        return True

    def destroy(self, token: str | None) -> None:
        if token:
            self._sessions.pop(token, None)

    def retry_after(self, ip: str) -> int:
        now = time.time()
        bucket = self._failures.get(ip)
        if not bucket:
            return 0
        cutoff = now - self.failure_window
        while bucket and bucket[0] <= cutoff:
            bucket.popleft()
        if not bucket:
            self._failures.pop(ip, None)
            return 0
        if len(bucket) >= self.max_failures:
            return max(1, int(bucket[0] + self.failure_window - now) + 1)
        return 0

    def register_failure(self, ip: str) -> None:
        bucket = self._failures.setdefault(ip, deque())
        bucket.append(time.time())
        if len(self._failures) > 1000:
            cutoff = time.time() - self.failure_window
            for key in list(self._failures):
                values = self._failures[key]
                if not values or values[-1] <= cutoff:
                    self._failures.pop(key, None)

    def clear_failures(self, ip: str) -> None:
        self._failures.pop(ip, None)


class RateLimiter:
    """Small in-memory sliding-window limiter for expensive endpoints."""

    def __init__(self) -> None:
        self._events: dict[str, deque[float]] = {}

    def check(self, key: str, limit: int, window: float = 60.0) -> tuple[bool, int]:
        now = time.time()
        bucket = self._events.setdefault(key, deque())
        cutoff = now - window
        while bucket and bucket[0] <= cutoff:
            bucket.popleft()
        if len(bucket) >= limit:
            retry = max(1, int(bucket[0] + window - now) + 1)
            return False, retry
        bucket.append(now)
        if len(self._events) > 5000:
            for item_key in list(self._events):
                if not self._events[item_key] or self._events[item_key][-1] <= cutoff:
                    self._events.pop(item_key, None)
        return True, 0
