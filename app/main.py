from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager, suppress
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from fastapi import APIRouter, FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles

from .config import (
    APP_NAME,
    APP_VERSION,
    KINOPOISK_API_VARIANTS,
    QUALITY_VALUES,
    SECRET_FIELDS,
    EnvConfig,
    parse_url_list,
)
from .cache import ResponseCache
from .images import ImageCacheError, ImageCacheService
from .db import Database, utcnow
from .monitor import (
    AlreadyDownloadedError,
    DuplicateSubscriptionError,
    GrabError,
    MonitorError,
    MonitorService,
    SubscriptionNotFoundError,
)
from .providers import (
    MegaPeerProvider,
    PirateBayProvider,
    ProwlarrProvider,
    ProviderError,
    ProviderManager,
    Release,
    RuTrackerProvider,
    RutorProvider,
    SearchOutcome,
    TorrentGalaxyProvider,
    format_size,
    infer_media_scope,
    is_animation_metadata,
    release_from_public,
)
from .qbittorrent import QBittorrentClient, QBittorrentError
from .release_parser import (
    QUALITY_LABELS,
    covered_episode_count,
    format_ranges,
    release_matches,
)
from .kinopoisk import KinopoiskClient, KinopoiskError
from .jellyfin import JellyfinClient, JellyfinError
from .localization import compact_seasons, localize_genres
from .schedule import next_episode_from_metadata
from .scheduler import scheduler_loop
from .schemas import LoginIn, ReleasePayload, SettingsIn, SubscribeIn, SubscriptionPatch, TestConnectionIn
from .security import (
    CONTENT_SECURITY_POLICY,
    MAX_BODY_BYTES,
    SAFE_METHODS,
    SESSION_COOKIE,
    AuthManager,
    RateLimiter,
    host_allowed,
    origin_allowed,
    validate_http_url,
)
from .settings import MIRROR_FIELDS, SettingsError, SettingsService, normalize_mirror_list
from .tmdb import CATEGORIES, MEDIA_TYPES, TMDBClient, TMDBError

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
logger = logging.getLogger("serialhub")

STATIC_DIR = Path(__file__).parent / "static"

DOWNLOAD_STATE_LABELS = {
    "pending": "Ожидает qBittorrent",
    "downloading": "Скачивается",
    "completed": "Скачано",
    "paused": "На паузе",
    "error": "Ошибка",
    "moving": "Перемещение",
    "not_found": "Не найдена в qBittorrent",
    "replaced": "Заменено новой раздачей",
}

_COMPLETED_STATES = {
    "uploading",
    "stalledUP",
    "forcedUP",
    "queuedUP",
    "checkingUP",
    "pausedUP",
    "stoppedUP",
}
_DOWNLOADING_STATES = {
    "downloading",
    "stalledDL",
    "forcedDL",
    "queuedDL",
    "checkingDL",
    "metaDL",
    "allocating",
    "forcedMetaDL",
}


def _download_status(download: dict[str, Any]) -> str:
    state = str(download.get("qbit_state") or "")
    if not state:
        return "pending"
    if state == "not_found":
        return "not_found"
    if state == "replaced":
        return "replaced"
    if state in _COMPLETED_STATES:
        return "completed"
    if state in {"error", "missingFiles"}:
        return "error"
    if state in {"pausedDL", "stoppedDL"}:
        return "paused"
    if state in _DOWNLOADING_STATES:
        return "downloading"
    if state == "moving":
        return "moving"
    return "completed" if float(download.get("qbit_progress") or 0) >= 1 else "downloading"


def _download_status_label(download: dict[str, Any], status: str) -> str:
    state = str(download.get("qbit_state") or "")
    if status == "downloading" and state in {"stalledDL", "metaDL", "forcedMetaDL"}:
        return "Ожидание сидов"
    if status == "completed" and state in {"uploading", "stalledUP", "forcedUP"}:
        return "Скачано · раздаётся"
    return DOWNLOAD_STATE_LABELS.get(status, status)


def serialize_download(download: dict[str, Any]) -> dict[str, Any]:
    status = _download_status(download)
    episodes = download.get("episodes") or []
    progress = float(download.get("qbit_progress") or 0)
    if status == "completed":
        progress = 1.0
    return {
        "id": download.get("id"),
        "subscription_id": download.get("subscription_id"),
        "release_id": download.get("release_id"),
        "info_hash": download.get("info_hash"),
        "title": download.get("title"),
        "source": download.get("source"),
        "source_label": download.get("source_label"),
        "url": download.get("url"),
        "size_bytes": download.get("size_bytes"),
        "size": format_size(download.get("size_bytes") or download.get("qbit_size")),
        "quality": download.get("quality"),
        "quality_label": QUALITY_LABELS.get(download.get("quality") or "unknown", download.get("quality") or ""),
        "episodes": episodes,
        "episodes_label": format_ranges(episodes) if episodes else "Без разбивки по сериям",
        "added_at": download.get("added_at"),
        "status": status,
        "status_label": _download_status_label(download, status),
        "qbit_state": download.get("qbit_state"),
        "progress": round(progress, 4),
        "downloaded": int(download.get("qbit_downloaded") or 0),
        "downloaded_label": format_size(int(download.get("qbit_downloaded") or 0)) if download.get("qbit_downloaded") else None,
        "eta": download.get("qbit_eta"),
        "download_speed": download.get("qbit_dlspeed"),
        "num_seeds": download.get("qbit_num_seeds"),
        "qbit_updated_at": download.get("qbit_updated_at"),
    }


def serialize_subscription(
    sub: dict[str, Any],
    downloads: list[dict[str, Any]],
    interval_minutes: int = 30,
) -> dict[str, Any]:
    own = [serialize_download(d) for d in downloads if d.get("subscription_id") == sub["id"]]
    metadata = sub.get("metadata") or {}
    media_type = sub.get("media_type") or "series"
    last_checked = sub.get("last_checked_at")
    next_check = None
    if sub.get("monitored") and last_checked:
        try:
            dt = datetime.fromisoformat(last_checked.replace("Z", "+00:00"))
            next_check = (dt + timedelta(minutes=interval_minutes)).isoformat(timespec="seconds")
        except ValueError:
            next_check = None
    return {
        "id": sub["id"],
        "title": sub["title"],
        "original_title": sub.get("original_title"),
        "tmdb_id": sub.get("tmdb_id"),
        "kinopoisk_id": sub.get("kinopoisk_id"),
        "metadata_source": sub.get("metadata_source")
        or ("kinopoisk" if sub.get("kinopoisk_id") and not sub.get("tmdb_id") else "tmdb"),
        "media_type": media_type,
        "movie_downloaded": bool(metadata.get("movie_downloaded")) if media_type == "movie" else False,
        "year": sub.get("year"),
        "poster_path": sub.get("poster_path"),
        "search_query": sub.get("search_query"),
        "seasons": sub.get("seasons") or [],
        "quality": sub.get("quality"),
        "quality_label": QUALITY_LABELS.get(sub.get("quality") or "", sub.get("quality") or ""),
        "min_seeders": sub.get("min_seeders"),
        "monitored": bool(sub.get("monitored")),
        "covered": sub.get("covered") or {},
        "covered_episodes": covered_episode_count(sub.get("covered") or {}),
        "metadata": metadata,
        "next_episode": next_episode_from_metadata(metadata),
        "last_episode": metadata.get("last_episode_to_air"),
        "status_label": metadata.get("status_label"),
        "genres": metadata.get("genres") or [],
        "overview": metadata.get("overview") or "",
        "last_checked_at": last_checked,
        "next_check_at": next_check,
        "last_status": sub.get("last_status"),
        "last_error": sub.get("last_error"),
        "jellyfin": metadata.get("jellyfin"),
        "created_at": sub.get("created_at"),
        "downloads": own,
    }


def series_metadata(details: dict[str, Any]) -> dict[str, Any]:
    metadata = dict(details.get("metadata") or {})
    detected_media, detected_category = infer_media_scope(
        details, details.get("media_type") or "series"
    )
    metadata.update(
        {
            "next_episode_to_air": details.get("next_episode_to_air"),
            "last_episode_to_air": details.get("last_episode_to_air"),
            "status": details.get("status"),
            "status_label": details.get("status_label"),
            "genres": localize_genres(details.get("genres") or []),
            "overview": details.get("overview") or "",
            "networks": details.get("networks") or [],
            "first_air_date": details.get("first_air_date"),
            "release_date": details.get("release_date") or details.get("first_air_date"),
            "runtime": details.get("runtime"),
            "media_type": details.get("media_type") or detected_media or "series",
            "original_language": details.get("original_language"),
            "origin_country": details.get("origin_country") or [],
            "is_russian": True
            if detected_category == "russian"
            else False
            if detected_category == "foreign"
            else None,
            "is_animation": is_animation_metadata(details),
            "backdrop_path": details.get("backdrop_path"),
            "vote_average": details.get("vote_average"),
            "seasons": compact_seasons(details),
        }
    )
    return metadata


def _filter_releases(
    releases: list[Release],
    *,
    season: int | None = None,
    quality: str | None = None,
    min_seeders: int = 0,
) -> list[Release]:
    result: list[Release] = []
    for release in releases:
        if release.seeders < min_seeders:
            continue
        if season is not None and season not in release.parsed.seasons:
            continue
        if quality and quality not in {"all", "any"} and release.quality != quality:
            continue
        result.append(release)
    return result


def _apply_outcome_filters(
    outcome: SearchOutcome,
    *,
    season: int | None = None,
    quality: str | None = None,
    min_seeders: int = 0,
) -> SearchOutcome:
    filtered = _filter_releases(outcome.releases, season=season, quality=quality, min_seeders=min_seeders)
    providers = {name: dict(info) for name, info in outcome.providers.items()}
    for name in providers:
        providers[name]["count"] = sum(1 for r in filtered if r.source == name)
    return SearchOutcome(releases=filtered, warnings=list(outcome.warnings), providers=providers)


def _public_check(summary: dict[str, Any] | None) -> dict[str, Any] | None:
    if summary is None:
        return None
    result = dict(summary)
    result["grabbed"] = [serialize_download(item) for item in summary.get("grabbed") or []]
    return result


def create_app(env: EnvConfig | None = None, *, start_scheduler: bool | None = None) -> FastAPI:
    env = env or EnvConfig.from_env()
    run_scheduler = env.scheduler_enabled if start_scheduler is None else start_scheduler

    db = Database(env.database_path)
    cache = ResponseCache(db)
    settings = SettingsService(db, env.defaults)
    providers = ProviderManager(settings, cache=cache)
    tmdb = TMDBClient(settings, cache=cache)
    kinopoisk = KinopoiskClient(settings, cache=cache)
    jellyfin = JellyfinClient(settings)
    images = ImageCacheService(env.images_cache_path)
    monitor = MonitorService(db, settings, providers, tmdb, kinopoisk, jellyfin, images=images)
    auth = AuthManager(env.auth_password)
    limiter = RateLimiter()

    @asynccontextmanager
    async def lifespan(application: FastAPI):
        repaired = monitor.repair_legacy_coverage()
        if repaired:
            logger.info("Repaired legacy coverage for %s subscription(s)", repaired)
        task: asyncio.Task | None = None
        if run_scheduler:
            task = asyncio.create_task(scheduler_loop(monitor), name="serialhub-scheduler")
            logger.info("Scheduler started (interval is managed by settings)")
        else:
            logger.info("Scheduler disabled")
        try:
            yield
        finally:
            if task is not None:
                task.cancel()
                with suppress(asyncio.CancelledError):
                    await task
            await monitor.close()

    application = FastAPI(
        title=f"{APP_NAME} API",
        version=APP_VERSION,
        description="Поиск российских и иностранных сериалов и фильмов, скачивание через qBittorrent и авто-докачка новых серий.",
        lifespan=lifespan,
    )
    application.state.env = env
    application.state.db = db
    application.state.cache = cache
    application.state.settings = settings
    application.state.providers = providers
    application.state.tmdb = tmdb
    application.state.kinopoisk = kinopoisk
    application.state.jellyfin = jellyfin
    application.state.images = images
    application.state.monitor = monitor
    application.state.auth = auth
    application.state.limiter = limiter

    _DOCS_PATHS = {"/docs", "/redoc", "/openapi.json", "/docs/oauth2-redirect"}

    def _client_ip(request: Request) -> str:
        return request.client.host if request.client else "unknown"

    def _rate_limit(request: Request, scope: str, limit: int, window: float = 60.0) -> None:
        allowed, retry_after = limiter.check(f"{scope}:{_client_ip(request)}", limit, window)
        if not allowed:
            raise HTTPException(
                status_code=429,
                detail="Слишком много запросов. Попробуйте немного позже.",
                headers={"Retry-After": str(retry_after)},
            )

    @application.middleware("http")
    async def security_headers(request: Request, call_next):
        path = request.url.path
        if env.allowed_hosts and not host_allowed(request.headers.get("host"), env.allowed_hosts):
            return JSONResponse(status_code=400, content={"detail": "Недопустимый заголовок Host"})

        content_length = request.headers.get("content-length")
        if content_length:
            try:
                if int(content_length) > MAX_BODY_BYTES:
                    return JSONResponse(status_code=413, content={"detail": "Слишком большой запрос"})
            except ValueError:
                return JSONResponse(status_code=400, content={"detail": "Некорректный Content-Length"})

        if request.method.upper() not in SAFE_METHODS:
            origin = request.headers.get("origin")
            if origin is not None:
                if not origin_allowed(origin, request.headers.get("host")):
                    return JSONResponse(status_code=403, content={"detail": "Запрос с недопустимого источника отклонён"})
            else:
                fetch_site = (request.headers.get("sec-fetch-site") or "").strip().lower()
                if fetch_site and fetch_site not in {"same-origin", "none"}:
                    return JSONResponse(status_code=403, content={"detail": "Кросс-сайтовый запрос отклонён"})

        if path.startswith("/api/"):
            public_api = path in {"/api/health", "/api/auth/status", "/api/auth/login", "/api/auth/logout"}
            if not public_api and auth.enabled:
                if not auth.is_authenticated(request.cookies.get(SESSION_COOKIE)):
                    return JSONResponse(status_code=401, content={"detail": "Требуется вход в СериалХаб"})

        response = await call_next(request)
        headers = response.headers
        headers.setdefault("X-Content-Type-Options", "nosniff")
        headers.setdefault("Referrer-Policy", "same-origin")
        headers.setdefault("X-Frame-Options", "DENY")
        headers.setdefault(
            "Permissions-Policy",
            "accelerometer=(), camera=(), geolocation=(), gyroscope=(), magnetometer=(), microphone=(), payment=(), usb=()",
        )
        headers.setdefault("Cross-Origin-Opener-Policy", "same-origin")
        if path not in _DOCS_PATHS and not path.startswith("/docs/"):
            headers.setdefault("Content-Security-Policy", CONTENT_SECURITY_POLICY)
        if path.startswith("/api/"):
            if path != "/api/images":
                headers.setdefault("Cache-Control", "no-store")
        elif path in {"/", "/index.html"}:
            headers.setdefault("Cache-Control", "no-store")
        elif path.startswith("/static/"):
            # Revalidate assets every time: without this browsers keep serving
            # old CSS/JS after a Docker image update (broken posters, stale UI).
            headers.setdefault("Cache-Control", "no-cache, must-revalidate")
        if env.cookie_secure or request.url.scheme == "https":
            headers.setdefault("Strict-Transport-Security", "max-age=15552000")
        return response

    api = APIRouter(prefix="/api")

    # ------------------------------------------------------------------
    # Authentication (optional single-password login via SERIALHUB_PASSWORD)
    # ------------------------------------------------------------------

    @api.get("/auth/status")
    async def auth_status(request: Request) -> dict[str, Any]:
        token = request.cookies.get(SESSION_COOKIE)
        return {
            "enabled": auth.enabled,
            "authenticated": (not auth.enabled) or auth.is_authenticated(token),
        }

    @api.post("/auth/login")
    async def auth_login(body: LoginIn, request: Request) -> JSONResponse:
        if not auth.enabled:
            return JSONResponse({"ok": True, "enabled": False})
        _rate_limit(request, "auth-login", 30, 60.0)
        ip = _client_ip(request)
        retry_after = auth.retry_after(ip)
        if retry_after:
            raise HTTPException(
                status_code=429,
                detail="Слишком много неудачных попыток входа. Попробуйте позже.",
                headers={"Retry-After": str(retry_after)},
            )
        if not auth.verify_password(body.password):
            auth.register_failure(ip)
            raise HTTPException(status_code=401, detail="Неверный пароль")
        auth.clear_failures(ip)
        token = auth.create_session()
        response = JSONResponse({"ok": True, "enabled": True})
        response.set_cookie(
            SESSION_COOKIE,
            token,
            max_age=auth.session_ttl,
            httponly=True,
            samesite="strict",
            secure=env.cookie_secure or request.url.scheme == "https",
            path="/",
        )
        return response

    @api.post("/auth/logout")
    async def auth_logout(request: Request) -> JSONResponse:
        auth.destroy(request.cookies.get(SESSION_COOKIE))
        response = JSONResponse({"ok": True})
        response.delete_cookie(SESSION_COOKIE, path="/")
        return response

    # ------------------------------------------------------------------
    # Health / status
    # ------------------------------------------------------------------

    @api.get("/health")
    async def health() -> dict[str, Any]:
        return {"status": "ok", "app": APP_NAME, "version": APP_VERSION}

    @api.get("/status")
    async def status() -> dict[str, Any]:
        eff = settings.effective()
        qbit = await monitor.qbit_status()
        return {
            "app": APP_NAME,
            "version": APP_VERSION,
            "qbittorrent": qbit,
            "tmdb": {"configured": tmdb.is_configured()},
            "kinopoisk": {"configured": kinopoisk.is_configured()},
            "metadata": {
                "provider": _active_provider(),
                "preferred": _preferred_provider(),
            },
            "rutor": {
                "configured": True,
                "base_url": eff.get("rutor_base_url"),
                "mirrors": parse_url_list(eff.get("rutor_mirrors")),
            },
            "rutracker": {
                "configured": bool(
                    str(eff.get("rutracker_cookie") or "").strip()
                    or (
                        str(eff.get("rutracker_username") or "").strip()
                        and str(eff.get("rutracker_password") or "")
                    )
                ),
                "base_url": eff.get("rutracker_base_url"),
                "mirrors": parse_url_list(eff.get("rutracker_mirrors")),
            },
            "megapeer": {
                "configured": bool(
                    eff.get("megapeer_enabled", True)
                    and str(eff.get("megapeer_base_url") or "").strip()
                ),
                "enabled": bool(eff.get("megapeer_enabled", True)),
                "base_url": eff.get("megapeer_base_url"),
                "mirrors": parse_url_list(eff.get("megapeer_mirrors")),
            },
            "torrentgalaxy": {
                "configured": bool(
                    eff.get("torrentgalaxy_enabled", True)
                    and str(eff.get("torrentgalaxy_base_url") or "").strip()
                ),
                "enabled": bool(eff.get("torrentgalaxy_enabled", True)),
                "base_url": eff.get("torrentgalaxy_base_url"),
                "mirrors": parse_url_list(eff.get("torrentgalaxy_mirrors")),
            },
            "piratebay": {
                "configured": bool(
                    eff.get("piratebay_enabled", True)
                    and str(eff.get("piratebay_base_url") or "").strip()
                ),
                "enabled": bool(eff.get("piratebay_enabled", True)),
                "base_url": eff.get("piratebay_base_url"),
                "mirrors": parse_url_list(eff.get("piratebay_mirrors")),
            },
            "prowlarr": {
                "configured": bool(eff.get("prowlarr_url") and eff.get("prowlarr_api_key")),
            },
            "jellyfin": {"configured": jellyfin.is_configured()},
            "monitor": {
                "enabled": bool(eff.get("monitor_enabled")),
                "interval_minutes": int(eff.get("monitor_interval_minutes") or 30),
            },
            "auth": {"enabled": auth.enabled},
            "scheduler_enabled": run_scheduler,
        }

    # ------------------------------------------------------------------
    # Settings
    # ------------------------------------------------------------------

    @api.get("/settings")
    async def get_settings() -> dict[str, Any]:
        return {"values": settings.public()}

    @api.put("/settings")
    async def put_settings(body: SettingsIn, request: Request) -> dict[str, Any]:
        _rate_limit(request, "settings-put", 60, 60.0)
        patch = body.model_dump(exclude_unset=True)
        clear_fields = patch.pop("clear_fields", []) or []
        try:
            updated = settings.update(patch, clear_fields)
        except SettingsError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        monitor.invalidate_qbit_status()
        return {"values": updated}

    TEST_OVERRIDE_FIELDS = {
        "qbittorrent": {
            "qbittorrent_url",
            "qbittorrent_username",
            "qbittorrent_password",
            "qbittorrent_api_key",
            "qbittorrent_verify_ssl",
        },
        "tmdb": {"tmdb_api_key"},
        "kinopoisk": {"kinopoisk_api_key", "kinopoisk_base_url", "kinopoisk_api"},
        "rutor": {"rutor_base_url", "rutor_mirrors"},
        "rutracker": {
            "rutracker_base_url",
            "rutracker_mirrors",
            "rutracker_username",
            "rutracker_password",
            "rutracker_cookie",
        },
        "megapeer": {"megapeer_base_url", "megapeer_mirrors"},
        "torrentgalaxy": {"torrentgalaxy_base_url", "torrentgalaxy_mirrors"},
        "piratebay": {"piratebay_base_url", "piratebay_mirrors"},
        "prowlarr": {"prowlarr_url", "prowlarr_api_key"},
        "jellyfin": {"jellyfin_url", "jellyfin_api_key"},
    }
    TEST_OVERRIDE_URLS = {
        "qbittorrent_url",
        "kinopoisk_base_url",
        "rutor_base_url",
        "rutracker_base_url",
        "megapeer_base_url",
        "torrentgalaxy_base_url",
        "piratebay_base_url",
        "prowlarr_url",
        "jellyfin_url",
    }

    def _clean_test_overrides(service: str, raw: dict[str, Any]) -> dict[str, Any]:
        allowed = TEST_OVERRIDE_FIELDS.get(service, set())
        clean: dict[str, Any] = {}
        for key, value in (raw or {}).items():
            if key not in allowed:
                raise HTTPException(status_code=422, detail=f"Недопустимый параметр проверки: {key}")
            if value is None:
                continue
            if key == "qbittorrent_verify_ssl":
                if not isinstance(value, bool):
                    raise HTTPException(status_code=422, detail="Параметр qbittorrent_verify_ssl должен быть true или false")
                clean[key] = value
                continue
            if not isinstance(value, str):
                raise HTTPException(status_code=422, detail=f"Параметр «{key}» должен быть строкой")
            text = value.strip()
            if len(text) > 4096:
                raise HTTPException(status_code=422, detail=f"Слишком длинное значение параметра «{key}»")
            if key in MIRROR_FIELDS:
                try:
                    text = normalize_mirror_list(text)
                except ValueError as exc:
                    raise HTTPException(status_code=422, detail=f"Параметр «{key}»: {exc}") from exc
                clean[key] = text
                continue
            if key in TEST_OVERRIDE_URLS and text:
                try:
                    text = validate_http_url(text)
                except ValueError as exc:
                    raise HTTPException(status_code=422, detail=f"Параметр «{key}»: {exc}") from exc
            if key == "kinopoisk_api" and text not in KINOPOISK_API_VARIANTS:
                raise HTTPException(
                    status_code=422,
                    detail="Параметр «kinopoisk_api» должен быть poiskkino или kinopoiskapiunofficial",
                )
            clean[key] = text
        return clean

    @api.post("/settings/test")
    async def test_settings(body: TestConnectionIn, request: Request) -> dict[str, Any]:
        _rate_limit(request, "settings-test", 30, 60.0)
        overrides = _clean_test_overrides(body.service, body.overrides or {})
        if body.service == "qbittorrent":
            client: QBittorrentClient | None = None
            try:
                client = QBittorrentClient.from_settings(settings, overrides=overrides, timeout=8.0)
                info = await client.test_connection()
                monitor.invalidate_qbit_status()
                return {
                    "ok": True,
                    "message": f"qBittorrent {info.get('version') or ''} на связи".strip(),
                    **info,
                }
            except QBittorrentError as exc:
                return {"ok": False, "message": str(exc)}
            except Exception as exc:  # e.g. malformed URL
                return {"ok": False, "message": f"Не удалось проверить qBittorrent: {exc}"}
            finally:
                close = getattr(client, "aclose", None)
                if callable(close):
                    with suppress(Exception):
                        await close()

        if body.service == "tmdb":
            key = str(overrides.get("tmdb_api_key") or "").strip() or None
            if key is None and not tmdb.is_configured():
                return {"ok": False, "message": "Сначала укажите API-ключ TMDB"}
            try:
                client = TMDBClient(settings, timeout=15.0, key_override=key)
                info = await client.test_connection()
                return {"ok": True, "message": info.get("message") or "TMDB доступен"}
            except TMDBError as exc:
                return {"ok": False, "message": exc.message}

        if body.service == "kinopoisk":
            key = str(overrides.get("kinopoisk_api_key") or "").strip() or None
            base = str(overrides.get("kinopoisk_base_url") or "").strip() or None
            variant = str(overrides.get("kinopoisk_api") or "").strip() or None
            if key is None and not kinopoisk.is_configured():
                return {"ok": False, "message": "Сначала укажите API-ключ Кинопоиска"}
            try:
                client = KinopoiskClient(
                    settings,
                    timeout=15.0,
                    key_override=key,
                    base_override=base,
                    variant_override=variant,
                )
                info = await client.test_connection()
                return {"ok": True, "message": info.get("message") or "Кинопоиск доступен"}
            except KinopoiskError as exc:
                return {"ok": False, "message": exc.message}

        if body.service == "rutor":
            cfg = settings.effective()
            base = str(overrides.get("rutor_base_url") or "").strip() or str(
                cfg.get("rutor_base_url") or ""
            )
            mirrors = (
                overrides["rutor_mirrors"]
                if "rutor_mirrors" in overrides
                else str(cfg.get("rutor_mirrors") or "")
            )
            provider = RutorProvider(base, mirrors, timeout=15.0)
            try:
                releases = await provider.search("Мажор")
                active = provider.active_base_url or provider.base_url
                return {
                    "ok": True,
                    "message": f"Rutor доступен (зеркало {active}), найдено раздач по запросу «Мажор»: {len(releases)}",
                }
            except ProviderError as exc:
                return {"ok": False, "message": str(exc)}
            except Exception as exc:
                return {"ok": False, "message": f"Не удалось проверить Rutor: {exc}"}

        if body.service == "rutracker":
            cfg = settings.effective()
            base = str(overrides.get("rutracker_base_url") or "").strip() or str(
                cfg.get("rutracker_base_url") or ""
            )
            mirrors = (
                overrides["rutracker_mirrors"]
                if "rutracker_mirrors" in overrides
                else str(cfg.get("rutracker_mirrors") or "")
            )
            username = (
                str(overrides["rutracker_username"]).strip()
                if "rutracker_username" in overrides
                else str(cfg.get("rutracker_username") or "").strip()
            )
            password = (
                str(overrides["rutracker_password"])
                if "rutracker_password" in overrides and overrides["rutracker_password"] != ""
                else str(cfg.get("rutracker_password") or "")
            )
            cookie = (
                str(overrides["rutracker_cookie"]).strip()
                if "rutracker_cookie" in overrides and overrides["rutracker_cookie"].strip() != ""
                else str(cfg.get("rutracker_cookie") or "").strip()
            )
            if not (cookie or (username and password)):
                return {"ok": False, "message": "Укажите логин и пароль или Cookie RuTracker"}
            provider = RuTrackerProvider(
                base,
                mirrors,
                username=username,
                password=password,
                cookie=cookie,
                timeout=20.0,
            )
            try:
                releases = await provider.search("Мажор")
                active = provider.active_base_url or provider.base_url
                return {
                    "ok": True,
                    "message": f"RuTracker доступен (зеркало {active}), найдено раздач по запросу «Мажор»: {len(releases)}",
                }
            except ProviderError as exc:
                return {"ok": False, "message": str(exc)}
            except Exception as exc:
                return {"ok": False, "message": f"Не удалось проверить RuTracker: {exc}"}

        if body.service in {"megapeer", "torrentgalaxy", "piratebay"}:
            cfg = settings.effective()
            base = str(overrides.get(f"{body.service}_base_url") or "").strip() or str(
                cfg.get(f"{body.service}_base_url") or ""
            )
            mirrors = (
                overrides[f"{body.service}_mirrors"]
                if f"{body.service}_mirrors" in overrides
                else str(cfg.get(f"{body.service}_mirrors") or "")
            )
            if body.service == "megapeer":
                provider: Any = MegaPeerProvider(base, mirrors, timeout=20.0)
                label = "MegaPeer"
            elif body.service == "torrentgalaxy":
                provider = TorrentGalaxyProvider(base, mirrors, timeout=20.0)
                label = "TorrentGalaxy"
            else:
                provider = PirateBayProvider(base, mirrors, timeout=20.0)
                label = "Pirate Bay"
            if not provider.candidates:
                return {"ok": False, "message": f"Укажите адрес {label}"}
            try:
                releases = await provider.search("Мажор", media_type="series", category="russian")
                active = provider.active_base_url or provider.base_url
                return {
                    "ok": True,
                    "message": f"{label} доступен (зеркало {active}), найдено раздач по запросу «Мажор»: {len(releases)}",
                }
            except ProviderError as exc:
                return {"ok": False, "message": str(exc)}
            except Exception as exc:
                return {"ok": False, "message": f"Не удалось проверить {label}: {exc}"}

        if body.service == "jellyfin":
            url_override = str(overrides.get("jellyfin_url") or "").strip() or None
            key_override = str(overrides.get("jellyfin_api_key") or "").strip() or None
            client = JellyfinClient(
                settings,
                url_override=url_override,
                api_key_override=key_override,
                timeout=8.0,
            )
            if not client.is_configured():
                await client.aclose()
                return {"ok": False, "message": "Укажите адрес Jellyfin и API-ключ"}
            try:
                info = await client.test_connection()
                message = info.get("message") or "Jellyfin доступен"
                return {**info, "ok": True, "message": message}
            except JellyfinError as exc:
                return {"ok": False, "message": exc.message}
            except Exception as exc:
                return {"ok": False, "message": f"Не удалось проверить Jellyfin: {exc}"}
            finally:
                await client.aclose()

        if body.service == "prowlarr":
            cfg = settings.effective()
            base = str(overrides.get("prowlarr_url") or "").strip() or str(cfg.get("prowlarr_url") or "")
            key = str(overrides.get("prowlarr_api_key") or "").strip() or str(cfg.get("prowlarr_api_key") or "")
            if not base or not key:
                return {"ok": False, "message": "Укажите URL Prowlarr и API-ключ"}
            try:
                releases = await ProwlarrProvider(base, key, timeout=20.0).search("Мажор")
                return {"ok": True, "message": f"Prowlarr доступен, найдено раздач по запросу «Мажор»: {len(releases)}"}
            except ProviderError as exc:
                return {"ok": False, "message": str(exc)}
            except Exception as exc:
                return {"ok": False, "message": f"Не удалось проверить Prowlarr: {exc}"}

        raise HTTPException(status_code=422, detail="Неизвестный сервис для проверки")

    # ------------------------------------------------------------------
    # Catalog (TMDB / Kinopoisk)
    # ------------------------------------------------------------------

    PROVIDER_LABELS = {"tmdb": "TMDB", "kinopoisk": "Кинопоиск"}

    def _configured_providers() -> dict[str, bool]:
        return {"tmdb": tmdb.is_configured(), "kinopoisk": kinopoisk.is_configured()}

    def _preferred_provider() -> str:
        preferred = str(settings.effective().get("metadata_provider") or "tmdb").strip().lower()
        return preferred if preferred in PROVIDER_LABELS else "tmdb"

    def _active_provider() -> str:
        preferred = _preferred_provider()
        configured = _configured_providers()
        if configured.get(preferred):
            return preferred
        other = "kinopoisk" if preferred == "tmdb" else "tmdb"
        return other if configured.get(other) else preferred

    def _metadata_client(source: str | None, *, for_subscription: bool = False) -> tuple[str, Any]:
        key = (source or _active_provider() or "").strip().lower()
        if key not in PROVIDER_LABELS:
            raise HTTPException(
                status_code=422,
                detail="Неизвестный источник метаданных. Допустимо: tmdb или kinopoisk.",
            )
        client: Any = tmdb if key == "tmdb" else kinopoisk
        if not client.is_configured():
            label = PROVIDER_LABELS[key]
            if for_subscription:
                raise HTTPException(status_code=400, detail=f"{label} API-ключ не настроен.")
            raise HTTPException(
                status_code=503,
                detail=f"{label} API-ключ не настроен. Добавьте ключ в «Настройках» или пользуйтесь поиском раздач.",
            )
        return key, client

    def _validate_catalog_filters(media_type: str, category: str) -> tuple[str, str]:
        if media_type not in MEDIA_TYPES:
            raise HTTPException(
                status_code=422,
                detail="Недопустимый тип медиа. Допустимо: series или movie.",
            )
        if category not in CATEGORIES:
            raise HTTPException(
                status_code=422,
                detail="Недопустимая категория. Допустимо: russian, foreign или all.",
            )
        return media_type, category

    def _normalize_catalog_results(
        key: str,
        data: dict[str, Any],
        *,
        media_type: str = "series",
        category: str = "russian",
    ) -> dict[str, Any]:
        data["source"] = key
        data["provider_label"] = PROVIDER_LABELS[key]
        data["media_type"] = data.get("media_type") or media_type
        data["category"] = data.get("category") or category
        for item in data.get("results") or []:
            if not isinstance(item, dict):
                continue
            item["source"] = key
            item["media_type"] = item.get("media_type") or data["media_type"]
            if "is_russian" not in item:
                countries = item.get("origin_country") or []
                item["is_russian"] = (
                    str(item.get("original_language") or "").lower() == "ru"
                    or "RU" in countries
                )
            if key == "kinopoisk":
                item["source_id"] = item.get("source_id") or item.get("kinopoisk_id")
            else:
                item["source_id"] = item.get("source_id") or item.get("tmdb_id")
        return data

    def _sub_matches_series(
        sub: dict[str, Any],
        key: str,
        series_id: int,
        media_type: str = "series",
    ) -> bool:
        source = sub.get("metadata_source") or (
            "kinopoisk" if sub.get("kinopoisk_id") and not sub.get("tmdb_id") else "tmdb"
        )
        if source != key:
            return False
        if (sub.get("media_type") or "series") != media_type:
            return False
        id_field = "kinopoisk_id" if key == "kinopoisk" else "tmdb_id"
        return sub.get(id_field) == series_id

    @api.get("/series/search")
    async def series_search(
        request: Request,
        q: str | None = Query(default=None, max_length=200),
        page: int = Query(default=1, ge=1, le=500),
        sort: str = Query(default="popular"),
        source: str | None = Query(default=None),
        media_type: str = Query(default="series"),
        category: str = Query(default="russian"),
    ) -> dict[str, Any]:
        _rate_limit(request, "series-search", 120, 60.0)
        media_type, category = _validate_catalog_filters(media_type, category)
        key, client = _metadata_client(source)
        try:
            data = await client.browse(
                q,
                page=page,
                sort=sort,
                media_type=media_type,
                category=category,
            )
        except (TMDBError, KinopoiskError) as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc
        return _normalize_catalog_results(key, data, media_type=media_type, category=category)

    @api.get("/images")
    async def image_proxy(
        request: Request,
        path: str = Query(min_length=1, max_length=2048),
        size: str = Query(default="w780", max_length=16),
    ) -> Response:
        _rate_limit(request, "images", 600, 60.0)
        if not images.resolve(path, size=size):
            raise HTTPException(status_code=400, detail="Недопустимая ссылка на изображение")
        try:
            data, content_type = await images.get(path, size=size)
        except ImageCacheError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc
        return Response(
            content=data,
            media_type=content_type,
            headers={"Cache-Control": "public, max-age=604800"},
        )

    @api.get("/series/{series_id}")
    async def series_detail(
        series_id: int,
        request: Request,
        source: str | None = Query(default=None),
        media_type: str = Query(default="series"),
    ) -> dict[str, Any]:
        _rate_limit(request, "series-detail", 120, 60.0)
        media_type, _ = _validate_catalog_filters(media_type, "all")
        key, client = _metadata_client(source)
        try:
            details = await client.get_series(series_id, media_type=media_type)
        except (TMDBError, KinopoiskError) as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc
        details["source"] = key
        details["source_id"] = series_id
        details["media_type"] = details.get("media_type") or media_type
        tracked = next(
            (
                s["id"]
                for s in db.list_subscriptions()
                if _sub_matches_series(s, key, series_id, details["media_type"])
            ),
            None,
        )
        details["tracked_subscription_id"] = tracked
        return details

    @api.get("/series/{series_id}/releases")
    async def series_releases(
        series_id: int,
        request: Request,
        source: str | None = Query(default=None),
        media_type: str = Query(default="series"),
    ) -> dict[str, Any]:
        _rate_limit(request, "series-releases", 30, 60.0)
        media_type, _ = _validate_catalog_filters(media_type, "all")
        key, client = _metadata_client(source)
        try:
            details = await client.get_series(series_id, media_type=media_type)
        except (TMDBError, KinopoiskError) as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc
        names = [name for name in (details.get("title"), details.get("original_title")) if name]
        queries: list[str] = []
        for name in names:
            if name.lower() not in {q.lower() for q in queries}:
                queries.append(name)
        detail_media_type = details.get("media_type") or media_type
        scope_media_type, scope_category = infer_media_scope(details, detail_media_type)
        animation = is_animation_metadata(details) or is_animation_metadata(details.get("metadata"))
        outcome = await providers.search(
            queries,
            media_type=scope_media_type,
            category=scope_category,
            animation=animation,
        )
        relevant = [r for r in outcome.releases if release_matches(r.title, names)]
        relevant_keys = {(r.id, r.info_hash) for r in relevant}
        filtered = _apply_outcome_filters(outcome, season=None, quality=None, min_seeders=0)
        filtered.releases = [r for r in filtered.releases if (r.id, r.info_hash) in relevant_keys]
        for name in filtered.providers:
            filtered.providers[name]["count"] = sum(1 for r in filtered.releases if r.source == name)
        series_block: dict[str, Any] = {
            "source": key,
            "source_id": series_id,
            "title": details.get("title"),
        }
        series_block["kinopoisk_id" if key == "kinopoisk" else "tmdb_id"] = series_id
        if detail_media_type == "movie" or media_type == "movie" or scope_media_type == "movie":
            series_block["media_type"] = "movie"
        return {
            "series": series_block,
            **filtered.to_public(),
        }

    # ------------------------------------------------------------------
    # Direct torrent search
    # ------------------------------------------------------------------

    @api.get("/torrents/search")
    async def torrents_search(
        request: Request,
        q: str = Query(min_length=1, max_length=200),
        season: int | None = Query(default=None, ge=0, le=100),
        quality: str | None = Query(default=None),
        min_seeders: int = Query(default=0, ge=0, le=10000),
        media_type: str | None = Query(default=None),
        category: str | None = Query(default=None),
        animation: bool | None = Query(default=None),
    ) -> dict[str, Any]:
        _rate_limit(request, "torrents-search", 30, 60.0)
        query = q.strip()
        if not query:
            raise HTTPException(status_code=422, detail="Пустой поисковый запрос")
        if media_type is not None and media_type not in MEDIA_TYPES:
            raise HTTPException(
                status_code=422,
                detail="Недопустимый тип медиа. Допустимо: series или movie.",
            )
        if category is not None and category not in CATEGORIES:
            raise HTTPException(
                status_code=422,
                detail="Недопустимая категория. Допустимо: russian, foreign или all.",
            )
        search_kwargs: dict[str, Any] = {}
        if media_type is not None:
            search_kwargs["media_type"] = media_type
        if category is not None:
            search_kwargs["category"] = category
        if animation:
            search_kwargs["animation"] = True
        outcome = await providers.search(query, **search_kwargs) if search_kwargs else await providers.search(query)
        filtered = _apply_outcome_filters(outcome, season=season, quality=quality, min_seeders=min_seeders)
        return {
            "query": query,
            "media_type": media_type,
            "category": category,
            "animation": bool(animation),
            **filtered.to_public(),
        }

    # ------------------------------------------------------------------
    # Subscriptions & downloads
    # ------------------------------------------------------------------

    def _downloads_by_sub() -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        return db.list_subscriptions(), db.list_downloads()

    def _serialize_sub(sub: dict[str, Any], downloads: list[dict[str, Any]] | None = None) -> dict[str, Any]:
        if downloads is None:
            downloads = db.list_downloads(sub["id"])
        interval = int(settings.effective().get("monitor_interval_minutes") or 30)
        return serialize_subscription(sub, downloads, interval)

    @api.get("/subscriptions")
    async def list_subscriptions() -> dict[str, Any]:
        qbit = await monitor.sync_downloads()
        subs, downloads = _downloads_by_sub()
        interval = int(settings.effective().get("monitor_interval_minutes") or 30)
        return {
            "items": [serialize_subscription(sub, downloads, interval) for sub in subs],
            "qbit": qbit,
        }

    @api.post("/subscriptions")
    async def create_subscription(body: SubscribeIn, request: Request) -> JSONResponse:
        _rate_limit(request, "subscriptions-create", 30, 60.0)
        release: Release | None = None
        if body.release is not None:
            try:
                release = release_from_public(body.release.model_dump())
            except ValueError as exc:
                raise HTTPException(status_code=422, detail=str(exc)) from exc

        payload = body.model_dump(exclude={"release"})
        requested_source = body.metadata_source
        if requested_source == "kinopoisk" and body.kinopoisk_id is None and body.tmdb_id is not None:
            requested_source = "tmdb"
        if requested_source is None:
            requested_source = (
                "kinopoisk"
                if body.kinopoisk_id is not None and body.tmdb_id is None
                else "tmdb"
            )
        series_id = body.kinopoisk_id if requested_source == "kinopoisk" else body.tmdb_id
        if series_id is not None:
            key, client = _metadata_client(requested_source, for_subscription=True)
            try:
                details = await client.get_series(int(series_id), media_type=body.media_type)
            except (TMDBError, KinopoiskError) as exc:
                raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc
            payload.update(
                {
                    "title": details["title"],
                    "original_title": details.get("original_title"),
                    "metadata_source": key,
                    "tmdb_id": details.get("tmdb_id") if key == "tmdb" else None,
                    "kinopoisk_id": details.get("kinopoisk_id") if key == "kinopoisk" else None,
                    "media_type": body.media_type,
                    "year": details.get("year"),
                    "poster_path": details.get("poster_path"),
                    "metadata": series_metadata(details),
                }
            )
            if body.media_type == "movie":
                payload["seasons"] = []
            elif body.seasons is None and release is None:
                season_numbers = [int(s["season_number"]) for s in details.get("seasons") or []]
                payload["seasons"] = [max(season_numbers)] if season_numbers else []
            if release is not None and release.quality in QUALITY_VALUES and body.quality == "1080p" and release.quality != "1080p":
                # A manually picked release defines the sensible default quality.
                payload["quality"] = release.quality if release.quality != "unknown" else "any"
        else:
            payload["metadata_source"] = requested_source
            payload["media_type"] = body.media_type
            payload["tmdb_id"] = None
            payload["kinopoisk_id"] = None
            if body.is_animation:
                payload["metadata"] = {"is_animation": True}
            if body.media_type == "movie":
                payload["seasons"] = []
            if release is not None:
                # Manual pick: prefer the quality of the selected release unless the
                # client explicitly set something else.
                if body.quality == "1080p" and release.quality not in {"1080p", "unknown"}:
                    payload["quality"] = release.quality if release.quality in QUALITY_VALUES else "any"

        try:
            sub, created, summary = await monitor.create_subscription(payload, release)
        except DuplicateSubscriptionError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except AlreadyDownloadedError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except GrabError as exc:
            raise HTTPException(status_code=502, detail=f"qBittorrent: {exc}") from exc
        except MonitorError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        content = {
            "subscription": _serialize_sub(sub),
            "created": created,
            "check": _public_check(summary),
        }
        return JSONResponse(status_code=201 if created else 200, content=content)

    @api.post("/subscriptions/check-all")
    async def check_all(request: Request) -> dict[str, Any]:
        _rate_limit(request, "subscriptions-check-all", 10, 60.0)
        summaries = await monitor.run_cycle(force=True)
        await monitor.sync_downloads(force=True)
        return {
            "checked": len(summaries),
            "results": [_public_check(item) for item in summaries],
        }

    @api.get("/subscriptions/{sub_id}")
    async def get_subscription(sub_id: int) -> dict[str, Any]:
        sub = db.get_subscription(sub_id)
        if not sub:
            raise HTTPException(status_code=404, detail="Подписка не найдена")
        return {"subscription": _serialize_sub(sub)}

    @api.patch("/subscriptions/{sub_id}")
    async def patch_subscription(sub_id: int, body: SubscriptionPatch, request: Request) -> dict[str, Any]:
        _rate_limit(request, "subscriptions-patch", 60, 60.0)
        fields: dict[str, Any] = {}
        if body.monitored is not None:
            fields["monitored"] = body.monitored
        if body.quality is not None:
            if body.quality not in QUALITY_VALUES:
                raise HTTPException(status_code=422, detail="Недопустимое значение качества")
            fields["quality"] = body.quality
        if body.min_seeders is not None:
            fields["min_seeders"] = body.min_seeders
        if body.seasons is not None:
            fields["seasons"] = sorted({int(s) for s in body.seasons if int(s) >= 1})
        sub = db.update_subscription(sub_id, fields)
        if not sub:
            raise HTTPException(status_code=404, detail="Подписка не найдена")
        return {"subscription": _serialize_sub(sub)}

    @api.delete("/subscriptions/{sub_id}")
    async def delete_subscription(sub_id: int, request: Request) -> dict[str, Any]:
        _rate_limit(request, "subscriptions-delete", 60, 60.0)
        async with monitor.lock:
            sub = db.get_subscription(sub_id)
            if not sub:
                raise HTTPException(status_code=404, detail="Подписка не найдена")
            db.delete_subscription(sub_id)
            db.add_event(
                "delete",
                f"Отслеживание «{sub['title']}» удалено. Раздачи в qBittorrent не тронуты.",
                None,
            )
        return {"ok": True}

    @api.post("/subscriptions/{sub_id}/jellyfin")
    async def sync_subscription_jellyfin(sub_id: int, request: Request) -> dict[str, Any]:
        _rate_limit(request, "subscriptions-jellyfin", 20, 60.0)
        if not jellyfin.is_configured():
            raise HTTPException(
                status_code=400,
                detail="Jellyfin не настроен: укажите адрес и API-ключ в настройках.",
            )
        try:
            result = await monitor.sync_jellyfin_now(sub_id)
        except SubscriptionNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        sub = db.get_subscription(sub_id)
        return {
            "jellyfin": result,
            "subscription": _serialize_sub(sub) if sub else None,
        }

    @api.post("/subscriptions/{sub_id}/check")
    async def check_subscription(sub_id: int, request: Request) -> dict[str, Any]:
        _rate_limit(request, "subscriptions-check", 30, 60.0)
        try:
            summary = await monitor.check_subscription(sub_id, manual=True)
        except SubscriptionNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        await monitor.sync_downloads(force=True)
        sub = db.get_subscription(sub_id)
        return {
            "check": _public_check(summary),
            "subscription": _serialize_sub(sub) if sub else None,
        }

    @api.post("/subscriptions/{sub_id}/grab")
    async def grab_for_subscription(sub_id: int, body: ReleasePayload, request: Request) -> dict[str, Any]:
        _rate_limit(request, "subscriptions-grab", 60, 60.0)
        try:
            release = release_from_public(body.model_dump())
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        try:
            download = await monitor.grab_release(sub_id, release)
        except SubscriptionNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except AlreadyDownloadedError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except GrabError as exc:
            raise HTTPException(status_code=502, detail=f"qBittorrent: {exc}") from exc
        sub = db.get_subscription(sub_id)
        return {"download": serialize_download(download), "subscription": _serialize_sub(sub) if sub else None}

    # ------------------------------------------------------------------
    # Dashboard & journal
    # ------------------------------------------------------------------

    @api.get("/stats")
    async def stats() -> dict[str, Any]:
        qbit = await monitor.sync_downloads()
        subs = db.list_subscriptions()
        downloads = db.list_downloads()
        public_downloads = [serialize_download(d) for d in downloads]
        downloading = sum(1 for d in public_downloads if d["status"] in {"downloading", "pending", "moving"})
        completed = sum(1 for d in public_downloads if d["status"] == "completed")

        today_dt = datetime.now(timezone.utc).date()
        today = today_dt.isoformat()
        upcoming: list[dict[str, Any]] = []
        for sub in subs:
            ep = next_episode_from_metadata(sub.get("metadata") or {}, today=today_dt)
            if ep and (not ep.get("air_date") or ep.get("air_date") >= today):
                upcoming.append(
                    {
                        "subscription_id": sub["id"],
                        "title": sub["title"],
                        "poster_path": sub.get("poster_path"),
                        "season_number": ep.get("season_number"),
                        "episode_number": ep.get("episode_number"),
                        "episode_name": ep.get("name") or "",
                        "air_date": ep.get("air_date"),
                    }
                )
        upcoming.sort(
            key=lambda item: (
                item["air_date"] is None,
                item["air_date"] or "",
                str(item.get("title") or "").lower(),
            )
        )

        return {
            "subscriptions_total": len(subs),
            "subscriptions_active": sum(1 for s in subs if s.get("monitored")),
            "downloads_total": len(downloads),
            "downloads_downloading": downloading,
            "downloads_completed": completed,
            "episodes_downloaded": sum(
                covered_episode_count(s.get("covered") or {})
                for s in subs
                if (s.get("media_type") or "series") == "series"
            ),
            "movies_downloaded": sum(
                1
                for s in subs
                if (s.get("media_type") or "series") == "movie"
                and bool((s.get("metadata") or {}).get("movie_downloaded"))
            ),
            "upcoming": upcoming[:6],
            "qbit": qbit,
        }

    @api.get("/events")
    async def events(
        limit: int = Query(default=50, ge=1, le=200),
        subscription_id: int | None = Query(default=None),
    ) -> dict[str, Any]:
        return {"items": db.list_events(limit=limit, subscription_id=subscription_id)}

    application.include_router(api)

    # ------------------------------------------------------------------
    # Static SPA
    # ------------------------------------------------------------------

    if STATIC_DIR.exists():
        application.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    @application.get("/", include_in_schema=False)
    async def index() -> FileResponse:
        return FileResponse(STATIC_DIR / "index.html")

    @application.get("/favicon.ico", include_in_schema=False)
    async def favicon() -> FileResponse:
        return FileResponse(STATIC_DIR / "favicon.svg", media_type="image/svg+xml")

    return application


def _load_local_env() -> None:
    """Load a .env file next to the project root for local (non-Docker) runs.

    Variables already present in the environment win over .env values.
    """
    try:
        from dotenv import load_dotenv
    except ImportError:  # pragma: no cover - python-dotenv ships with uvicorn[standard]
        return
    load_dotenv(Path(__file__).resolve().parent.parent / ".env", override=False)


_load_local_env()
app = create_app()
