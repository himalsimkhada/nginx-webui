"""API-only nginx management backend.

Serves a JSON API for nginx status, config editing, server-block wizard,
sites, validation (nginx -t), reload/restart, logs, and backup/restore.
No templates, no static files — the webui facade talks to this over HTTP.
"""
import base64
import binascii
import hmac
import json
import logging
import os
import threading

from flask import Flask, Response, g, jsonify, request

import metrics
import nginx_manager as mgr

log = logging.getLogger("nginx-webui")

# Who may call this API: the webui portal, which sends API_TOKEN as a bearer
# token on every request. There is no human login here; people log in to the
# portal, and the portal holds one token per backend.
API_TOKEN = os.environ.get("API_TOKEN", "").strip()
ALLOW_NO_AUTH = os.environ.get("ALLOW_NO_AUTH", "").strip().lower() in ("1", "true", "yes", "on")
MIN_TOKEN_LENGTH = 32
PORT = int(os.environ.get("NGINX_WEBUI_PORT", "8400"))
VERSION = "2.1.0"  # the release workflow checks the git tag against this

app = Flask(__name__)
# Backups are JSON with a base64 tarball; cap request bodies.
app.config["MAX_CONTENT_LENGTH"] = int(os.environ.get("MAX_UPLOAD_MB", "32")) * 1024 * 1024


# ── API versioning ──────────────────────────────────────────────────────────
# The API is served at /api/v1/... (current version). The unversioned /api/...
# paths are an alias of v1, kept so existing scripts keep working; a future
# breaking change would become /api/v2 next to v1.
API_VERSION = 1


class _ApiVersionPrefix:
    """WSGI middleware: route /api/v1/... to the /api/... routes."""

    def __init__(self, wsgi_app):
        self.wsgi_app = wsgi_app

    def __call__(self, environ, start_response):
        path = environ.get("PATH_INFO", "")
        if path == "/api/v1" or path.startswith("/api/v1/"):
            environ["PATH_INFO"] = "/api" + path[len("/api/v1"):]
        return self.wsgi_app(environ, start_response)


app.wsgi_app = _ApiVersionPrefix(app.wsgi_app)


@app.errorhandler(413)
def _too_large(_e):
    mb = app.config["MAX_CONTENT_LENGTH"] // (1024 * 1024)
    return jsonify({"ok": False, "error": f"Upload too large (limit {mb} MB, set MAX_UPLOAD_MB)"}), 413


def _token_problem():
    """Why the API cannot authenticate anyone, or None when it can."""
    if not API_TOKEN:
        return "API_TOKEN is not set"
    if len(API_TOKEN) < MIN_TOKEN_LENGTH:
        return f"API_TOKEN is shorter than {MIN_TOKEN_LENGTH} characters"
    return None


if _token_problem():
    if ALLOW_NO_AUTH and not API_TOKEN:
        log.warning("Authentication is DISABLED (ALLOW_NO_AUTH=true). Anyone who can reach this API controls nginx.")
    else:
        log.error("%s: the API will reject requests. Generate one with "
                  "`openssl rand -hex 32` and add it to this service in the webui portal.", _token_problem())

# Older releases stored pasted private keys in the store JSON (readable, and
# returned by GET /api/ssl). Strip them and tighten key file permissions.
try:
    mgr.harden_ssl_store()
except Exception as e:  # never block startup on this
    log.warning("Could not harden the SSL store: %s", e)

metrics.set_ready(True)
OPEN_PATHS = {"/healthz", "/readyz"}


def _bearer_ok():
    scheme, _, value = request.headers.get("Authorization", "").partition(" ")
    value = value.strip()
    if scheme.lower() != "bearer" or not value:
        return False
    return hmac.compare_digest(value.encode(), API_TOKEN.encode())


@app.before_request
def protect_endpoints():
    metrics.record_request_started()
    if request.path in OPEN_PATHS:
        return None
    problem = _token_problem()
    if problem:
        if ALLOW_NO_AUTH and not API_TOKEN:
            return None
        return _err(f"Authentication is not configured: {problem} "
                    "(or set ALLOW_NO_AUTH=true to run without one)", 503)
    if not _bearer_ok():
        resp = _err("Unauthorized: send the API token as 'Authorization: Bearer <token>'", 401)
        resp.headers["WWW-Authenticate"] = "Bearer"
        return resp
    return None


@app.after_request
def tally(resp):
    metrics.record_request_finished(resp.status_code)
    return resp


# The portal names the user acting in X-Webui-User. It is informational (the
# token is the auth), but it puts who changed what into this service's log.
_READ_METHODS = ("GET", "HEAD", "OPTIONS")


@app.after_request
def log_changes(resp):
    if request.method in _READ_METHODS or request.url_rule is None or resp.status_code in (401, 503):
        return resp
    user = "".join(ch for ch in request.headers.get("X-Webui-User", "") if ch.isprintable())[:64]
    log.info("%s %s -> %s by %s", request.method, request.path, resp.status_code, user or "(no user)")
    return resp


# One change at a time: two saves editing the same file at once could lose
# one of them. Reads still run in parallel. Registered after the auth check,
# so unauthenticated requests never wait for (or hold) the lock.
_WRITE_LOCK = threading.Lock()
WRITE_LOCK_TIMEOUT = 60  # seconds a change waits for the one before it


@app.before_request
def serialize_writes():
    if request.method in ("GET", "HEAD", "OPTIONS"):
        return None
    if not _WRITE_LOCK.acquire(timeout=WRITE_LOCK_TIMEOUT):
        return _err("Another change is still running; try again shortly", 503)
    g.holds_write_lock = True
    return None


@app.teardown_request
def release_write_lock(_exc):
    if g.pop("holds_write_lock", False):
        _WRITE_LOCK.release()


# ── Probes ──────────────────────────────────────────────────────────────────

@app.route("/healthz")
def healthz():
    metrics.set_healthy(True)
    return Response("OK", content_type="text/plain")


@app.route("/readyz")
def readyz():
    metrics.set_ready(True)
    return Response("OK", content_type="text/plain")


@app.route("/metrics")
def api_metrics():
    return Response(metrics.metrics_text(), content_type="text/plain; version=0.0.4; charset=utf-8")


@app.route("/api/metrics/portal", methods=["GET"])
def api_metrics_portal():
    return _ok(metrics.summarize(metrics.metrics_text()))


# What this backend offers, for the portal's compatibility check. Add a
# capability when adding a feature the portal may need to detect.
CAPABILITIES = (
    "status",
    "control",
    "config-files",
    "sites",
    "ssl-store",
    "logs",
    "backup",
)


@app.route("/api/info", methods=["GET"])
def api_info():
    """Service identity, versions and capabilities (behind the token, so a
    200 also tells the portal its token works)."""
    return _ok({
        "service": "nginx-webui",
        "type": "nginx",
        "version": VERSION,
        "api_version": API_VERSION,
        "api_versions": [API_VERSION],
        "capabilities": list(CAPABILITIES),
    })


# ── nginx API ───────────────────────────────────────────────────────────────

@app.route("/api/status", methods=["GET"])
def api_status():
    return _ok(mgr.status())


@app.route("/api/check", methods=["GET", "POST"])
def api_check():
    try:
        result = mgr.check_config()
    except RuntimeError as e:
        return _err(str(e), 500)
    return _ok(result)


@app.route("/api/control/check", methods=["GET", "POST"])
def api_control_check():
    """Alias of /api/check for the shared /api/control/<action> pattern the
    webui facade uses for check/reload/restart."""
    return api_check()


@app.route("/api/system", methods=["GET"])
def api_system():
    return _ok({"service": "nginx-webui"})


@app.route("/api/control/reload", methods=["POST"])
def api_reload():
    try:
        return _ok(mgr.reload())
    except RuntimeError as e:
        return _err(str(e), 500)


@app.route("/api/control/restart", methods=["POST"])
def api_restart():
    try:
        return _ok(mgr.restart())
    except RuntimeError as e:
        return _err(str(e), 500)


@app.route("/api/config/files", methods=["GET"])
def api_config_files():
    return _ok(mgr.config_files())


@app.route("/api/config/file/<path:name>", methods=["GET", "PUT"])
def api_config_file(name=""):
    if request.method == "GET":
        try:
            return _ok(mgr.read_config(name))
        except RuntimeError as e:
            return _err(str(e), 404)
    body = request.get_json(silent=True) or {}
    try:
        return _ok(mgr.write_config(name, body.get("content", "")))
    except RuntimeError as e:
        return _err(str(e), 400)


@app.route("/api/sites", methods=["GET"])
def api_sites():
    return _ok(mgr.sites())


@app.route("/api/site/<name>", methods=["GET", "PUT", "DELETE"])
def api_site(name=""):
    if request.method == "GET":
        try:
            return _ok(mgr.read_site(name))
        except RuntimeError as e:
            return _err(str(e), 404)
    if request.method == "DELETE":
        try:
            return _ok(mgr.delete_site(name))
        except RuntimeError as e:
            return _err(str(e), 400)
    body = request.get_json(silent=True) or {}
    try:
        if "content" in body:
            result = mgr.update_site(
                name,
                content=body.get("content", ""),
                new_name=body.get("new_name"),
            )
        else:
            result = mgr.update_site(
                name,
                domain=body.get("domain"),
                upstream=body.get("upstream"),
                port=body.get("port", 80),
                http_port=body.get("http_port", 80),
                websocket=bool(body.get("websocket")),
                new_name=body.get("new_name"),
                tls=body.get("tls"),
                cert=body.get("cert"),
                key=body.get("key"),
                redirect_http=body.get("redirect_http"),
                client_max_body_size=body.get("client_max_body_size"),
                proxy_read_timeout=body.get("proxy_read_timeout"),
            )
        return _ok(result)
    except RuntimeError as e:
        return _err(str(e), 400)


@app.route("/api/site/<name>/toggle", methods=["POST"])
def api_site_toggle(name=""):
    try:
        return _ok(mgr.toggle_site(name))
    except RuntimeError as e:
        return _err(str(e), 400)


@app.route("/api/site", methods=["POST"])
def api_create_site():
    body = request.get_json(silent=True) or {}
    try:
        result = mgr.create_site(
            body.get("name") or body.get("domain", "").split(".")[0],
            body.get("domain", ""),
            body.get("upstream", ""),
            port=body.get("port", 80),
            http_port=body.get("http_port", 80),
            websocket=bool(body.get("websocket")),
            overwrite=bool(body.get("overwrite")),
            tls=bool(body.get("tls")),
            cert=body.get("cert"),
            key=body.get("key"),
            redirect_http=bool(body.get("redirect_http")),
            client_max_body_size=body.get("client_max_body_size"),
            proxy_read_timeout=body.get("proxy_read_timeout"),
        )
        return _ok(result)
    except RuntimeError as e:
        return _err(str(e), 400)


@app.route("/api/ssl", methods=["GET", "POST"])
def api_ssl():
    if request.method == "GET":
        return _ok(mgr.ssl_certs())
    body = request.get_json(silent=True) or {}
    try:
        return _ok(mgr.add_ssl(
            body.get("name", ""),
            cert=body.get("cert"),
            key=body.get("key"),
            cert_content=body.get("cert_content"),
            key_content=body.get("key_content"),
        ))
    except RuntimeError as e:
        return _err(str(e), 400)


@app.route("/api/ssl/<name>", methods=["PUT", "DELETE"])
def api_ssl_one(name=""):
    if request.method == "DELETE":
        try:
            return _ok(mgr.delete_ssl(name))
        except RuntimeError as e:
            return _err(str(e), 404)
    body = request.get_json(silent=True) or {}
    try:
        return _ok(mgr.update_ssl(
            name,
            cert=body.get("cert"),
            key=body.get("key"),
            cert_content=body.get("cert_content"),
            key_content=body.get("key_content"),
        ))
    except RuntimeError as e:
        return _err(str(e), 400)


@app.route("/api/logs", methods=["GET"])
def api_logs():
    lines = request.args.get("lines", 100, type=int) or 100
    return _ok(mgr.get_logs(lines=lines, query=request.args.get("query", "")))


@app.route("/api/backup", methods=["GET"])
def api_backup():
    data = mgr.backup_data()
    return Response(json.dumps({"data": base64.b64encode(data).decode()}), content_type="application/json")


@app.route("/api/restore", methods=["POST"])
def api_restore():
    body = request.get_json(silent=True) or {}
    try:
        data = base64.b64decode(body.get("data", ""))
        return _ok(mgr.restore_backup(data, apply_check=bool(body.get("check", True))))
    except (ValueError, RuntimeError, binascii.Error) as e:
        return _err(str(e), 400)


# ── JSON helpers ────────────────────────────────────────────────────────────

def _ok(data):
    return jsonify({"ok": True, "data": data})


def _err(error, code=400):
    resp = jsonify({"ok": False, "error": error})
    resp.status_code = code
    return resp


# ── Production server ───────────────────────────────────────────────────────
# waitress: one process, several threads. One process on purpose: the write
# lock and the request metrics live in memory, and separate worker
# processes would each keep their own copy.

def _env_int(name, default):
    try:
        return int(os.environ.get(name, default))
    except ValueError:
        log.warning("Ignoring invalid %s=%r; using %s", name, os.environ.get(name), default)
        return default


def _server_options():
    """waitress settings, from the environment."""
    return {
        "host": os.environ.get("LISTEN_HOST", "0.0.0.0"),
        "port": PORT,
        "threads": max(1, _env_int("THREADS", 8)),
        # Refuse oversized bodies before buffering them all. The slack leaves
        # the exact limit to Flask, which answers with a JSON error.
        "max_request_body_size": app.config["MAX_CONTENT_LENGTH"] + 1024 * 1024,
        "ident": "",  # no "Server:" header
    }


def main():
    from waitress import serve

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    opts = _server_options()
    log.info("nginx-webui API listening on %s:%s (%s threads)", opts["host"], opts["port"], opts["threads"])
    serve(app, **opts)


if __name__ == "__main__":
    main()
