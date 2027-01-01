from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from app.config import EnvConfig
from app.main import create_app
from app.providers import release_from_public
from app.security import MAX_BODY_BYTES
from tests.conftest import make_magnet, make_release, release_payload


def _app(tmp_path: Path, **env_kwargs) -> TestClient:
    env = EnvConfig(
        database_path=str(tmp_path / "security-test.db"),
        scheduler_enabled=False,
        **env_kwargs,
    )
    return TestClient(create_app(env, start_scheduler=False))


# ---------------------------------------------------------------------------
# Headers / CSP / static frontend hygiene
# ---------------------------------------------------------------------------


def test_security_headers_on_ui_and_api(client):
    for path in ("/", "/api/health", "/static/js/app.js"):
        r = client.get(path)
        assert r.status_code == 200, path
        csp = r.headers.get("content-security-policy", "")
        assert "default-src 'self'" in csp
        assert "script-src 'self'" in csp
        assert "frame-ancestors 'none'" in csp
        assert "object-src 'none'" in csp
        assert r.headers.get("x-frame-options") == "DENY"
        assert r.headers.get("x-content-type-options") == "nosniff"
        assert r.headers.get("referrer-policy") == "same-origin"
        assert "camera=()" in r.headers.get("permissions-policy", "")
        assert r.headers.get("cross-origin-opener-policy") == "same-origin"

    api = client.get("/api/health")
    assert api.headers.get("cache-control") == "no-store"
    index = client.get("/")
    assert index.headers.get("cache-control") == "no-store"
    asset = client.get("/static/css/views.css")
    assert asset.headers.get("cache-control") == "no-cache, must-revalidate"


def test_docker_image_and_compose_hardening():
    root = Path(__file__).resolve().parents[1]
    dockerfile = (root / "Dockerfile").read_text(encoding="utf-8")
    compose = (root / "docker-compose.yml").read_text(encoding="utf-8")

    entrypoint = (root / "docker-entrypoint.sh").read_text(encoding="utf-8")

    assert "AS builder" in dockerfile and "AS runtime" in dockerfile
    assert "apk upgrade --no-cache" in dockerfile
    assert "apk add --no-cache su-exec" in dockerfile
    assert "pip uninstall" in dockerfile and "ensurepip" in dockerfile
    assert "USER serialhub" in dockerfile
    assert "COPY --chown=root:root docker-entrypoint.sh /usr/local/bin/docker-entrypoint.sh" in dockerfile
    assert 'ENTRYPOINT ["/usr/local/bin/docker-entrypoint.sh"]' in dockerfile
    assert "--forwarded-allow-ips" not in dockerfile
    assert "HEALTHCHECK" in dockerfile and 'CMD ["/opt/venv/bin/python"' in dockerfile

    for required in (
        "read_only: true",
        "cap_drop:",
        "- ALL",
        "no-new-privileges:true",
        "tmpfs:",
        "pids_limit:",
        'user: "0:0"',
        "- CHOWN",
        "- DAC_OVERRIDE",
        "- SETGID",
        "- SETUID",
        "PUID:",
        "PGID:",
    ):
        assert required in compose, required

    # The entrypoint fixes /data ownership and drops privileges; it must never
    # leave the application running as root.
    assert 'exec su-exec "$PUID:$PGID" "$@"' in entrypoint
    assert "chown" in entrypoint
    assert "sudo chown -R 1000:1000 ./data" in entrypoint
    # Only the capabilities needed for chown + privilege drop are added.
    cap_add_block = compose.split("cap_add:", 1)[1].split("read_only:", 1)[0]
    caps = [line.strip().lstrip("- ") for line in cap_add_block.splitlines() if line.strip().startswith("- ")]
    assert sorted(caps) == ["CHOWN", "DAC_OVERRIDE", "SETGID", "SETUID"]


def test_docker_entrypoint_explains_permission_error(tmp_path):
    import os
    import subprocess

    if os.geteuid() == 0:
        pytest.skip("root ignores directory permissions")
    root = Path(__file__).resolve().parents[1]
    data = tmp_path / "ro-data"
    data.mkdir(mode=0o555)
    env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "DATABASE_PATH": str(data / "serialhub.db")}
    try:
        proc = subprocess.run(
            ["/bin/sh", str(root / "docker-entrypoint.sh"), "true"],
            env=env,
            capture_output=True,
            text=True,
            timeout=10,
        )
    finally:
        data.chmod(0o755)
    assert proc.returncode == 1
    assert "нет прав на запись" in proc.stderr
    assert "sudo chown -R 1000:1000 ./data" in proc.stderr


def test_frontend_has_no_inline_event_handlers():
    root = Path(__file__).resolve().parents[1] / "app" / "static"
    for path in list((root / "js").glob("*.js")) + [root / "index.html"]:
        text = path.read_text(encoding="utf-8")
        assert "onerror=" not in text, path
        assert "onclick=" not in text, path
        assert 'style="background-image:url(' not in text or "esc(backdrop)" in text, path


# ---------------------------------------------------------------------------
# CSRF / Host / body limits
# ---------------------------------------------------------------------------


def test_csrf_origin_and_fetch_site_checks(client):
    cross_origin = client.post("/api/subscriptions/check-all", headers={"origin": "http://evil.example"})
    assert cross_origin.status_code == 403

    null_origin = client.post("/api/subscriptions/check-all", headers={"origin": "null"})
    assert null_origin.status_code == 403

    cross_site = client.post("/api/subscriptions/check-all", headers={"sec-fetch-site": "cross-site"})
    assert cross_site.status_code == 403

    same_origin = client.post(
        "/api/subscriptions/check-all",
        headers={"origin": "http://testserver", "sec-fetch-site": "same-origin"},
    )
    assert same_origin.status_code == 200

    # Non-browser API clients (no Origin / Sec-Fetch-Site) keep working.
    assert client.post("/api/subscriptions/check-all").status_code == 200


def test_host_allowlist(tmp_path):
    with _app(tmp_path, allowed_hosts=("serialhub.example.com",)) as client:
        assert client.get("/api/health").status_code == 200
        assert client.get("/api/health", headers={"host": "evil.example.net"}).status_code == 400
        assert client.get("/api/health", headers={"host": "sub.serialhub.example.com"}).status_code == 400
        assert client.get("/api/health", headers={"host": "serialhub.example.com"}).status_code == 200
        assert client.get("/api/health", headers={"host": "192.168.1.10:8088"}).status_code == 200


def test_oversized_body_is_rejected(client):
    r = client.post(
        "/api/subscriptions",
        content=b"x" * (MAX_BODY_BYTES + 1),
        headers={"content-type": "application/json"},
    )
    assert r.status_code == 413


# ---------------------------------------------------------------------------
# Rate limiting
# ---------------------------------------------------------------------------


def test_rate_limit_returns_429_with_retry_after(client):
    for _ in range(10):
        assert client.post("/api/subscriptions/check-all").status_code == 200
    blocked = client.post("/api/subscriptions/check-all")
    assert blocked.status_code == 429
    assert int(blocked.headers["retry-after"]) >= 1
    assert "Слишком много запросов" in blocked.json()["detail"]


# ---------------------------------------------------------------------------
# Optional password authentication
# ---------------------------------------------------------------------------


def test_auth_is_disabled_by_default(client):
    assert client.get("/api/auth/status").json() == {"enabled": False, "authenticated": True}
    assert client.get("/api/settings").status_code == 200


def test_password_login_cookie_and_logout(tmp_path):
    with _app(tmp_path, auth_password="s3cret") as client:
        assert client.get("/api/health").status_code == 200
        assert client.get("/api/auth/status").json() == {"enabled": True, "authenticated": False}
        assert client.get("/api/settings").status_code == 401
        # The SPA shell itself is public so it can render the login screen.
        assert client.get("/").status_code == 200

        wrong = client.post("/api/auth/login", json={"password": "wrong"})
        assert wrong.status_code == 401

        ok = client.post("/api/auth/login", json={"password": "s3cret"})
        assert ok.status_code == 200
        cookie = ok.headers["set-cookie"].lower()
        assert "httponly" in cookie
        assert "samesite=strict" in cookie
        assert "path=/" in cookie

        assert client.get("/api/auth/status").json() == {"enabled": True, "authenticated": True}
        assert client.get("/api/settings").status_code == 200

        assert client.post("/api/auth/logout").status_code == 200
        assert client.get("/api/settings").status_code == 401


def test_login_secure_cookie_and_hsts_over_https(tmp_path):
    app = create_app(
        EnvConfig(
            database_path=str(tmp_path / "https.db"),
            scheduler_enabled=False,
            auth_password="pw",
        ),
        start_scheduler=False,
    )
    with TestClient(app, base_url="https://testserver") as client:
        r = client.post("/api/auth/login", json={"password": "pw"})
        assert r.status_code == 200
        assert "secure" in r.headers["set-cookie"].lower()
        assert "strict-transport-security" in r.headers


def test_login_bruteforce_lockout(tmp_path):
    with _app(tmp_path, auth_password="s3cret") as client:
        for _ in range(8):
            assert client.post("/api/auth/login", json={"password": "wrong"}).status_code == 401
        blocked = client.post("/api/auth/login", json={"password": "s3cret"})
        assert blocked.status_code == 429
        assert int(blocked.headers["retry-after"]) >= 1


def test_auth_middleware_protects_mutating_endpoints(tmp_path):
    with _app(tmp_path, auth_password="s3cret") as client:
        for method, path in (
            ("POST", "/api/subscriptions/check-all"),
            ("PUT", "/api/settings"),
            ("DELETE", "/api/subscriptions/1"),
            ("POST", "/api/torrents/search"),
        ):
            r = client.request(method, path, json={})
            assert r.status_code == 401, (method, path)


# ---------------------------------------------------------------------------
# Input validation / URL sanitization
# ---------------------------------------------------------------------------


def test_settings_test_overrides_are_validated(client):
    for overrides in (
        {"rutor_base_url": "ftp://evil.example"},
        {"rutor_base_url": "javascript:alert(1)"},
        {"rutor_base_url": "http://user:pass@evil.example"},
        {"rutor_base_url": "http://evil.example?x=1"},
        {"rutor_mirrors": "https://good.example, javascript:alert(1)"},
        {"rutor_mirrors": "ftp://evil.example"},
        {"rutor_mirrors": "https://good.example, http://user:pass@evil.example"},
        {"unknown_field": "x"},
        {"qbittorrent_verify_ssl": "yes"},
    ):
        service = "qbittorrent" if "qbittorrent_verify_ssl" in overrides else "rutor"
        r = client.post("/api/settings/test", json={"service": service, "overrides": overrides})
        assert r.status_code == 422, overrides


def test_settings_rejects_unsafe_urls(client):
    for patch in (
        {"prowlarr_url": "http://user:pass@p.local:9696"},
        {"prowlarr_url": "http://p.local:9696/?x=1"},
        {"qbittorrent_url": "http://q.local:8080/#frag"},
        {"rutor_base_url": "javascript:alert(1)"},
        {"rutor_mirrors": "https://good.example, http://user:pass@evil.example"},
        {"rutor_mirrors": "https://good.example, https://evil.example/path?x=1"},
    ):
        r = client.put("/api/settings", json=patch)
        assert r.status_code == 422, patch


def test_release_payload_limits_and_url_sanitization(client):
    huge = {"title": "x" * 501, "magnet": make_magnet("huge")}
    assert client.post("/api/subscriptions/9999/grab", json=huge).status_code == 422

    negative = {"title": "Мажор [S05E01]", "magnet": make_magnet("neg"), "seeders": -5}
    assert client.post("/api/subscriptions/9999/grab", json=negative).status_code == 422

    release = release_from_public(
        {
            "title": "Мажор [S05E01] 1080p",
            "magnet": make_magnet("xss"),
            "url": "javascript:alert(1)",
            "download_url": "data:text/html,<script>alert(1)</script>",
            "published_at": {"nested": "ignored"},
            "source_type": "x" * 100,
            "group": "g" * 300,
        }
    )
    assert release.url is None
    assert release.download_url is None
    assert len(release.source_type or "") <= 64
    assert len(release.group or "") <= 200
    assert isinstance(release.published_at, str)


def test_release_with_url_saved_without_javascript_scheme(client):
    release = make_release(77, "Мажор [S05E01] (2026) WEBRip 1080p")
    payload = release_payload(release)
    payload["url"] = "javascript:alert(1)"
    r = client.post("/api/subscriptions", json={"title": "Мажор", "release": payload})
    assert r.status_code == 201
    download = r.json()["subscription"]["downloads"][0]
    assert download["url"] is None
