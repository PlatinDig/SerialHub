from __future__ import annotations

import asyncio
import hashlib
import json
import os
import time
from pathlib import Path
from typing import Any, Awaitable, Callable

import httpx

from .jellyfin import ALLOWED_IMAGE_HOSTS, MAX_IMAGE_BYTES, fetch_remote_image, resolve_image_url


class ImageCacheError(Exception):
    pass


ImageFetcher = Callable[[str], Awaitable[tuple[bytes, str]]]


class ImageCacheService:
    """On-disk cache for posters/backdrops fetched from allowlisted image hosts."""

    def __init__(
        self,
        cache_dir: str | Path,
        *,
        max_bytes: int = MAX_IMAGE_BYTES,
        max_files: int = 5000,
        timeout: float = 20.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ):
        self.cache_dir = Path(cache_dir).expanduser()
        self.max_bytes = int(max_bytes)
        self.max_files = int(max_files)
        self.timeout = float(timeout)
        self.transport = transport
        self._locks: dict[str, asyncio.Lock] = {}

    def resolve(self, raw: Any, *, size: str = "w780") -> str | None:
        return resolve_image_url(raw, size=size)

    @staticmethod
    def _digest(resolved_url: str) -> str:
        return hashlib.sha256(resolved_url.encode("utf-8")).hexdigest()

    def _paths(self, digest: str) -> tuple[Path, Path]:
        return self.cache_dir / f"{digest}.bin", self.cache_dir / f"{digest}.json"

    def _read_cached(self, digest: str) -> tuple[bytes, str] | None:
        data_path, meta_path = self._paths(digest)
        try:
            if not data_path.is_file() or not meta_path.is_file():
                return None
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            content_type = str(meta.get("content_type") or "").split(";")[0].strip().lower()
            if not content_type.startswith("image/"):
                return None
            data = data_path.read_bytes()
            if not data or len(data) > self.max_bytes:
                return None
            return data, content_type
        except (OSError, ValueError, TypeError):
            return None

    def _write_cached(self, digest: str, resolved_url: str, size: str, data: bytes, content_type: str) -> None:
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        data_path, meta_path = self._paths(digest)
        token = f"{os.getpid()}-{time.time_ns()}"
        data_tmp = data_path.with_name(f".{data_path.name}.{token}.tmp")
        meta_tmp = meta_path.with_name(f".{meta_path.name}.{token}.tmp")
        meta = {
            "url": resolved_url,
            "size": size,
            "content_type": content_type,
            "bytes": len(data),
            "cached_at": int(time.time()),
        }
        try:
            data_tmp.write_bytes(data)
            meta_tmp.write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")
            os.replace(data_tmp, data_path)
            os.replace(meta_tmp, meta_path)
        except OSError as exc:
            for tmp in (data_tmp, meta_tmp):
                try:
                    tmp.unlink(missing_ok=True)
                except OSError:
                    pass
            raise ImageCacheError(f"Не удалось сохранить изображение в кэш: {exc}") from exc
        self._prune()

    def _prune(self) -> None:
        if self.max_files <= 0:
            return
        try:
            files = sorted(
                self.cache_dir.glob("*.bin"),
                key=lambda item: item.stat().st_mtime,
            )
        except OSError:
            return
        excess = len(files) - self.max_files
        if excess <= 0:
            return
        for path in files[:excess]:
            try:
                path.unlink(missing_ok=True)
                path.with_suffix(".json").unlink(missing_ok=True)
            except OSError:
                continue

    async def get(self, raw: Any, *, size: str = "w780", fetcher: ImageFetcher | None = None) -> tuple[bytes, str]:
        resolved = resolve_image_url(raw, size=size)
        if not resolved:
            raise ImageCacheError("Недопустимая ссылка на изображение.")
        digest = self._digest(resolved)
        cached = self._read_cached(digest)
        if cached is not None:
            return cached
        lock = self._locks.setdefault(digest, asyncio.Lock())
        try:
            async with lock:
                cached = self._read_cached(digest)
                if cached is not None:
                    return cached
                try:
                    if fetcher is not None:
                        data, content_type = await fetcher(resolved)
                    else:
                        data, content_type = await fetch_remote_image(
                            resolved,
                            timeout=self.timeout,
                            max_bytes=self.max_bytes,
                            transport=self.transport,
                        )
                except ImageCacheError:
                    raise
                except Exception as exc:
                    message = getattr(exc, "message", str(exc)) or exc.__class__.__name__
                    raise ImageCacheError(str(message)) from exc
                content_type = str(content_type or "").split(";")[0].strip().lower()
                if not content_type.startswith("image/"):
                    raise ImageCacheError("Сервер изображений вернул не изображение.")
                if not data:
                    raise ImageCacheError("Сервер изображений вернул пустой файл.")
                if len(data) > self.max_bytes:
                    raise ImageCacheError("Изображение слишком большое.")
                try:
                    self._write_cached(digest, resolved, size, data, content_type)
                except ImageCacheError:
                    # The image is still usable even when the cache disk is read-only.
                    pass
                return data, content_type
        finally:
            if not lock.locked():
                self._locks.pop(digest, None)

    def stats(self) -> dict[str, Any]:
        files = list(self.cache_dir.glob("*.bin")) if self.cache_dir.is_dir() else []
        total_bytes = 0
        for path in files:
            try:
                total_bytes += path.stat().st_size
            except OSError:
                continue
        return {"files": len(files), "bytes": total_bytes, "path": str(self.cache_dir), "allowed_hosts": list(ALLOWED_IMAGE_HOSTS)}
