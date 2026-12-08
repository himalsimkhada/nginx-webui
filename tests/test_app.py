"""Tests for the nginx-webui Flask API: auth, probes, metrics, routes."""
import base64
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import app as a  # noqa: E402
import nginx_manager as mgr  # noqa: E402

TOKEN = "t" * 64


@pytest.fixture()
def client(tmp_path, monkeypatch):
    a.API_TOKEN = TOKEN
    a.ALLOW_NO_AUTH = False
    a.app.config["TESTING"] = True
    (tmp_path / "sites-available").mkdir(parents=True)
    (tmp_path / "sites-enabled").mkdir()
    (tmp_path / "nginx.conf").write_text("user www-data;\n")
    monkeypatch.setattr(mgr, "NGINX_CONF_DIR", str(tmp_path))
    monkeypatch.setattr(mgr, "NGINX_CONF", str(tmp_path / "nginx.conf"))
    monkeypatch.setattr(mgr, "_IS_ROOT", True)
    return a.app.test_client()


def _auth(client, token=TOKEN):
    """Send the bearer token on every later request from this client."""
    client.environ_base["HTTP_AUTHORIZATION"] = f"Bearer {token}"


# ── Auth ───────────────────────────────────────────────────────────────

def test_api_requires_auth(client):
    r = client.get("/api/status")
    assert r.status_code == 401
    assert r.headers["WWW-Authenticate"] == "Bearer"
    assert client.get("/metrics").status_code == 401


def test_probes_open(client):
    assert client.get("/healthz").status_code == 200
    assert client.get("/readyz").status_code == 200


def test_valid_token_is_accepted(client, monkeypatch):
    monkeypatch.setattr(mgr, "status", lambda: {"running": True})
    _auth(client)
    assert client.get("/api/status").status_code == 200


@pytest.mark.parametrize("header", [
    "Bearer wrong-token",
    "Bearer ",
    "Basic " + base64.b64encode(b"admin:" + TOKEN.encode()).decode(),
    TOKEN,
    "Bearer " + TOKEN + "x",
    "Bearer pässwörd",
])
def test_bad_authorization_headers_are_rejected(client, header):
    r = client.get("/api/status", headers={"Authorization": header})
    assert r.status_code == 401


def test_scheme_is_case_insensitive(client, monkeypatch):
    monkeypatch.setattr(mgr, "status", lambda: {"running": True})
    r = client.get("/api/status", headers={"Authorization": "bearer " + TOKEN})
    assert r.status_code == 200


def test_info_requires_token(client):
    assert client.get("/api/v1/info").status_code == 401


def test_info_describes_the_backend(client):
    _auth(client)
    d = client.get("/api/v1/info").get_json()["data"]
    assert d["service"] == "nginx-webui"
    assert d["type"] == "nginx"
    assert d["version"] == a.VERSION
    assert d["api_version"] == 1 and d["api_versions"] == [1]
    assert "sites" in d["capabilities"]


def test_v1_prefix_reaches_the_same_routes(client, monkeypatch):
    monkeypatch.setattr(mgr, "sites", lambda *a_, **k: [])
    _auth(client)
    v1 = client.get("/api/v1/sites")
    legacy = client.get("/api/sites")
    assert v1.status_code == legacy.status_code == 200
    assert v1.get_json() == legacy.get_json()


def test_v1_prefix_keeps_the_token_gate(client):
    assert client.get("/api/v1/sites").status_code == 401


@pytest.mark.parametrize("path", ["/api/v1x/info", "/api/v2/info", "/v1/api/info"])
def test_only_the_exact_v1_prefix_is_rewritten(client, path):
    _auth(client)
    assert client.get(path).status_code == 404


def test_password_login_is_gone(client):
    assert client.post("/api/login", json={"password": "x"}).status_code == 401
    _auth(client)
    assert client.post("/api/login", json={"password": "x"}).status_code == 404
    assert client.get("/api/session").status_code == 404


def test_metrics_with_token(client):
    _auth(client)
    r = client.get("/metrics")
    assert r.status_code == 200
    assert "nginx-webui" in r.get_data(as_text=True)
    assert "process_resident_memory_bytes" in r.get_data(as_text=True)


# ── nginx routes ────────────────────────────────────────────────────────

def test_status_returns_dict(client, monkeypatch):
    monkeypatch.setattr(mgr, "status", lambda: {"running": True, "version": "1.24"})
    _auth(client)
    r = client.get("/api/status")
    assert r.status_code == 200
    assert r.get_json()["data"]["running"] is True


def test_check_ok(client, monkeypatch):
    monkeypatch.setattr(mgr, "check_config", lambda: {"valid": True, "output": "ok"})
    _auth(client)
    assert client.get("/api/check").get_json()["data"]["valid"] is True


def test_control_check_alias(client, monkeypatch):
    monkeypatch.setattr(mgr, "check_config", lambda: {"valid": True, "output": "ok", "error": ""})
    _auth(client)
    r = client.post("/api/control/check")
    assert r.status_code == 200
    assert r.get_json()["data"]["valid"] is True


def test_reload_error_maps_to_500(client, monkeypatch):
    def boom():
        raise RuntimeError("no master running")
    monkeypatch.setattr(mgr, "reload", boom)
    _auth(client)
    r = client.post("/api/control/reload")
    assert r.status_code == 500
    assert "no master" in r.get_json()["error"]


def test_site_read_write_flow(client):
    _auth(client)
    r = client.put("/api/site/new.test", json={"content": "server {}"})
    assert r.status_code == 200
    assert client.get("/api/site/new.test").get_json()["data"]["content"] == "server {}"
    assert client.get("/api/sites").get_json()["data"][0]["name"] == "new.test"


def test_site_toggle(client):
    _auth(client)
    client.put("/api/site/a.test", json={"content": "server {}"})
    assert client.post("/api/site/a.test/toggle").get_json()["data"]["enabled"] is True


def test_unknown_site_404(client):
    _auth(client)
    assert client.get("/api/site/missing.test").status_code == 404


def test_create_site_route(client):
    _auth(client)
    r = client.post("/api/site", json={"name": "api", "domain": "api.x.com", "upstream": "http://127.0.0.1:1"})
    assert r.status_code == 200
    assert "server_name api.x.com;" in client.get("/api/site/api").get_json()["data"]["content"]


def test_create_site_route_tls(client):
    _auth(client)
    r = client.post("/api/site", json={
        "name": "secure", "domain": "secure.x.com", "upstream": "http://127.0.0.1:1",
        "port": 443, "tls": True, "cert": "/etc/ssl/f.pem", "key": "/etc/ssl/k.pem",
        "redirect_http": True, "client_max_body_size": "25m",
    })
    assert r.status_code == 200
    d = client.get("/api/site/secure").get_json()["data"]
    assert "listen 443 ssl;" in d["content"]
    assert d["fields"]["redirect_http"] is True
    assert d["fields"]["client_max_body_size"] == "25m"


def test_site_update_from_fields(client):
    _auth(client)
    client.post("/api/site", json={"name": "api", "domain": "api.x.com", "upstream": "http://127.0.0.1:1"})
    r = client.put("/api/site/api", json={"domain": "api2.x.com", "upstream": "http://10.0.0.9:9000", "port": 443})
    assert r.status_code == 200
    d = client.get("/api/site/api").get_json()["data"]
    assert "server_name api2.x.com;" in d["content"]
    assert d["fields"]["listen"] == 443
    assert d["fields"]["proxy_pass"] == "http://10.0.0.9:9000"


def test_site_route_separate_http_https_ports(client):
    _auth(client)
    r = client.post("/api/site", json={
        "name": "sep", "domain": "sep.x.com", "upstream": "http://10.0.0.1:1",
        "port": 8443, "http_port": 8080, "tls": True,
        "cert": "/etc/ssl/f.pem", "key": "/etc/ssl/k.pem", "redirect_http": True,
    })
    assert r.status_code == 200
    d = client.get("/api/site/sep").get_json()["data"]
    assert "listen 8080;" in d["content"]
    assert "listen 8443 ssl;" in d["content"]
    assert d["fields"]["listen"] == 8443
    assert d["fields"]["http_listen"] == 8080


def test_site_update_requires_valid_state(client):
    _auth(client)
    r = client.put("/api/site/ghost", json={"domain": "x.test", "upstream": "http://x"})
    assert r.status_code == 400


def test_site_rename_via_put(client):
    _auth(client)
    client.post("/api/site", json={"name": "api", "domain": "api.x.com", "upstream": "http://127.0.0.1:1"})
    r = client.put("/api/site/api", json={"domain": "api.x.com", "upstream": "http://10.0.0.9:9000", "new_name": "api2"})
    assert r.status_code == 200
    assert r.get_json()["data"]["name"] == "api2"
    assert client.get("/api/site/api").status_code == 404
    assert "proxy_pass http://10.0.0.9:9000;" in client.get("/api/site/api2").get_json()["data"]["content"]


def test_backup_and_restore_roundtrip(client):
    _auth(client)
    client.put("/api/site/a.test", json={"content": "server {}"})
    b = client.get("/api/backup").get_json()["data"]
    assert base64.b64decode(b).startswith(b"\x1f\x8b")
    r = client.post("/api/restore", json={"data": b, "check": False})
    assert r.status_code == 200
    assert r.get_json()["ok"] is True


def test_restore_rejects_garbage(client):
    _auth(client)
    r = client.post("/api/restore", json={"data": "not-base64!!", "check": False})
    assert r.status_code == 400
    assert r.get_json()["ok"] is False


# ── SSL certificate store routes ────────────────────────────────────────

def _ssl_path():
    return str(mgr.NGINX_CONF_DIR) + "/ssl-store.json"


def test_ssl_route_crud(client, monkeypatch):
    monkeypatch.setattr(mgr, "SSL_STORE_FILE", _ssl_path())
    _auth(client)
    assert client.get("/api/ssl").get_json()["data"] == []
    r = client.post("/api/ssl", json={"name": "le", "cert": "/c.pem", "key": "/k.pem"})
    assert r.status_code == 200
    assert client.get("/api/ssl").get_json()["data"][0]["name"] == "le"
    r = client.put("/api/ssl/le", json={"cert": "/c2.pem", "key": "/k2.pem"})
    assert r.status_code == 200
    assert client.get("/api/ssl").get_json()["data"][0]["cert"] == "/c2.pem"
    assert client.delete("/api/ssl/le").status_code == 200
    assert client.get("/api/ssl").get_json()["data"] == []


def test_ssl_route_errors(client, monkeypatch):
    monkeypatch.setattr(mgr, "SSL_STORE_FILE", _ssl_path())
    _auth(client)
    assert client.post("/api/ssl", json={"name": "", "cert": "/c", "key": "/k"}).status_code == 400
    assert client.post("/api/ssl", json={"name": "dup", "cert": "/c", "key": "/k"}).status_code == 200
    assert client.post("/api/ssl", json={"name": "dup", "cert": "/x", "key": "/y"}).status_code == 400
    assert client.delete("/api/ssl/ghost").status_code == 404
    assert client.put("/api/ssl/ghost", json={"cert": "/c", "key": "/k"}).status_code == 400


def test_ssl_route_content_mode(client, monkeypatch):
    monkeypatch.setattr(mgr, "SSL_STORE_FILE", _ssl_path())
    monkeypatch.setattr(mgr, "SSL_CERTS_DIR", str(mgr.NGINX_CONF_DIR) + "/ssl")
    _auth(client)
    cert = "-----BEGIN CERTIFICATE-----\nAAA\n-----END CERTIFICATE-----\n"
    key = "-----BEGIN PRIVATE KEY-----\nBBB\n-----END PRIVATE KEY-----\n"
    r = client.post("/api/ssl", json={"name": "pasted", "cert_content": cert, "key_content": key})
    assert r.status_code == 200
    d = r.get_json()["data"]
    assert d["mode"] == "content"
    assert d["cert"].endswith("ssl/pasted/fullchain.pem")
    assert client.get("/api/ssl").get_json()["data"][0]["mode"] == "content"
    assert client.delete("/api/ssl/pasted").status_code == 200
    assert client.post("/api/ssl", json={"name": "bad", "cert_content": "nope", "key_content": key}).status_code == 400

# ── Hardening: missing or weak token, odd input ────────────────────────────

def test_no_token_rejects_api_by_default(client):
    a.API_TOKEN = ""
    r = client.get("/api/status")
    assert r.status_code == 503
    assert "API_TOKEN is not set" in r.get_json()["error"]
    assert client.get("/healthz").status_code == 200


def test_short_token_is_refused(client):
    a.API_TOKEN = "short"
    _auth(client, "short")
    r = client.get("/api/status")
    assert r.status_code == 503
    assert "shorter than" in r.get_json()["error"]


def test_short_token_is_refused_even_with_opt_out(client):
    a.API_TOKEN = "short"
    a.ALLOW_NO_AUTH = True
    assert client.get("/api/status").status_code == 503


def test_no_token_with_explicit_opt_out(client, monkeypatch):
    a.API_TOKEN = ""
    a.ALLOW_NO_AUTH = True
    monkeypatch.setattr(mgr, "status", lambda: {"running": True})
    assert client.get("/api/status").status_code == 200


def test_logs_with_bad_lines_param(client, monkeypatch):
    _auth(client)
    monkeypatch.setattr(mgr, "get_logs", lambda lines=100, query="": f"{lines}")
    r = client.get("/api/logs?lines=abc")
    assert r.status_code == 200 and r.get_json()["data"] == "100"


# ── Production server (waitress) ──────────────────────────────────────────

def test_server_options_defaults(monkeypatch):
    monkeypatch.setattr(a, "PORT", 8400)
    for var in ("LISTEN_HOST", "THREADS"):
        monkeypatch.delenv(var, raising=False)
    opts = a._server_options()
    assert opts["host"] == "0.0.0.0"
    assert opts["port"] == 8400
    assert opts["threads"] == 8
    assert opts["ident"] == ""
    # Flask enforces the exact limit; waitress only stops far bigger bodies.
    assert opts["max_request_body_size"] > a.app.config["MAX_CONTENT_LENGTH"]


def test_server_options_from_env(monkeypatch):
    monkeypatch.setenv("LISTEN_HOST", "127.0.0.1")
    monkeypatch.setenv("THREADS", "3")
    monkeypatch.setattr(a, "PORT", 9999)
    opts = a._server_options()
    assert (opts["host"], opts["port"], opts["threads"]) == ("127.0.0.1", 9999, 3)


def test_server_options_ignore_bad_numbers(monkeypatch):
    monkeypatch.setenv("THREADS", "lots")
    opts = a._server_options()
    assert opts["threads"] == 8
    monkeypatch.setenv("THREADS", "0")
    assert a._server_options()["threads"] == 1


def test_main_runs_waitress(monkeypatch):
    import waitress
    seen = {}
    monkeypatch.setattr(waitress, "serve", lambda app, **kw: seen.update(app=app, **kw))
    a.main()
    assert seen["app"] is a.app
    assert seen["threads"] >= 1


# ── Write lock: one change at a time ──────────────────────────────────────

def test_write_waits_for_the_lock_and_gives_up(client, monkeypatch):
    _auth(client)
    monkeypatch.setattr(a, "WRITE_LOCK_TIMEOUT", 0.05)
    assert a._WRITE_LOCK.acquire(blocking=False)
    try:
        r = client.put("/api/site/lock.test", json={"content": "server {}"})
        assert r.status_code == 503
        assert "Another change" in r.get_json()["error"]
        assert client.get("/healthz").status_code == 200   # reads don't wait
    finally:
        a._WRITE_LOCK.release()


def test_write_lock_released_after_each_request(client):
    _auth(client)
    client.put("/api/site/lock.test", json={"content": "server {}"})
    assert a._WRITE_LOCK.acquire(blocking=False)
    a._WRITE_LOCK.release()


def test_write_lock_released_after_an_error(client, monkeypatch):
    _auth(client)
    monkeypatch.setattr(a.app, "testing", False)  # turn the exception into a 500
    def boom(*a_, **k):
        raise ValueError("boom")
    monkeypatch.setattr(mgr, "toggle_site", boom)
    r = client.post("/api/site/x.test/toggle")
    assert r.status_code >= 400  # failed, whether caught by the route or not
    assert a._WRITE_LOCK.acquire(blocking=False)
    a._WRITE_LOCK.release()


def test_unauthenticated_writes_never_take_the_lock(client, monkeypatch):
    monkeypatch.setattr(a, "WRITE_LOCK_TIMEOUT", 0.05)
    assert a._WRITE_LOCK.acquire(blocking=False)
    try:
        assert client.put("/api/site/lock.test", json={"content": "server {}"}).status_code == 401
    finally:
        a._WRITE_LOCK.release()


def test_too_large_upload_is_json_413(client, monkeypatch):
    _auth(client)
    monkeypatch.setitem(a.app.config, "MAX_CONTENT_LENGTH", 1024)
    r = client.post("/api/restore", json={"data": "x" * 4096})
    assert r.status_code == 413
    assert r.get_json()["ok"] is False
    assert "too large" in r.get_json()["error"]


# ── Change log ──────────────────────────────────────────────────────────

def test_changes_are_logged_with_the_portal_user(client, caplog):
    _auth(client)
    caplog.set_level("INFO", logger="nginx-webui")
    client.post("/api/site", json={}, headers={"X-Webui-User": "olivia\x1b[2J"})
    client.get("/api/sites", headers={"X-Webui-User": "olivia"})
    lines = [r.getMessage() for r in caplog.records if r.name == "nginx-webui"]
    assert lines == ["POST /api/site -> 400 by olivia[2J"]


def test_refused_requests_are_not_logged_as_changes(client, caplog):
    caplog.set_level("INFO", logger="nginx-webui")
    client.post("/api/site", json={}, headers={"X-Webui-User": "mallory"})
    assert not [r for r in caplog.records if "mallory" in r.getMessage()]
