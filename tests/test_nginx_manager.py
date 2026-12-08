"""Tests for nginx_manager — status, config, sites, server blocks, backup.

All file operations run against a temp nginx layout and the nginx binary
is faked via _run, so the suite works on CI without nginx installed.
"""
import json
import os
import sys
import urllib.request
from pathlib import Path

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import nginx_manager as mgr  # noqa: E402

CONF = """user www-data;
worker_processes auto;
events {{ worker_connections 768; }}
http {{ include /etc/nginx/conf.d/*.conf; }}
"""

SITE = """server {
    listen 80;
    server_name example.test;
    location / { proxy_pass http://127.0.0.1:3000; }
}
"""


@pytest.fixture()
def conf(tmp_path, monkeypatch):
    base = tmp_path / "etc-nginx"
    (base / "sites-available").mkdir(parents=True)
    (base / "sites-enabled").mkdir(parents=True)
    (base / "conf.d").mkdir()
    (base / "nginx.conf").write_text(CONF.format())
    (base / "sites-available" / "example.test").write_text(SITE)
    (base / "conf.d" / "compression.conf").write_text("gzip on;")
    pidfile = tmp_path / "nginx.pid"
    pidfile.write_text("1234\n")
    monkeypatch.setattr(mgr, "NGINX_CONF_DIR", str(base))
    monkeypatch.setattr(mgr, "NGINX_CONF", str(base / "nginx.conf"))
    monkeypatch.setattr(mgr, "NGINX_PIDFILE", str(pidfile))
    monkeypatch.setattr(mgr, "_IS_ROOT", True)
    return base


def fake_run(status_canned=None):
    def _run(cmd, timeout=10):
        cmd = " ".join(cmd)
        if "nginx -v" in cmd:
            return "", "nginx version: nginx/1.24.0 (Ubuntu)", 0
        if "nginx -T" in cmd:
            return "configuration file: /etc/nginx/nginx.conf", "", 0
        if "kill -0" in cmd:
            return "", "", 0
        if "nginx -t" in cmd:
            return status_canned or ("syntax is ok", "", 0)
        return "", "", 0
    return _run


def test_status(conf, monkeypatch):
    monkeypatch.setattr(mgr, "_run", fake_run())
    s = mgr.status()
    assert s["running"] is True
    assert s["version"] == "1.24.0 (Ubuntu)"
    assert s["master_pid"] == "1234"
    assert s["workers"] == 0
    assert s["conf_dir"] == str(conf)


def test_status_not_running(conf, monkeypatch):
    # A PID above Linux's maximum (4194304): no real process can have it, so
    # the /proc check can't find one on the machine running the tests.
    Path(mgr.NGINX_PIDFILE).write_text("4194999\n")

    def _run(cmd, timeout=10):
        cmd = " ".join(cmd)
        if "kill -0" in cmd:
            return "", "", 1
        if "nginx -v" in cmd:
            return "", "nginx version: nginx/1.24.0", 0
        return "", "", 0
    monkeypatch.setattr(mgr, "_run", _run)
    assert mgr.status()["running"] is False


def test_check_config_valid(conf, monkeypatch):
    monkeypatch.setattr(mgr, "_run", fake_run(("syntax is ok\n", "", 0)))
    assert mgr.check_config()["valid"] is True


def test_check_config_invalid(conf, monkeypatch):
    monkeypatch.setattr(mgr, "_run", fake_run(("", "syntax error", 1)))
    assert mgr.check_config()["valid"] is False


def test_config_files_lists_entries_and_dirs(conf):
    files = mgr.config_files()
    assert "nginx.conf" in files
    assert "conf.d/compression.conf" in files


def test_env_file_listed_when_present(conf, monkeypatch, tmp_path):
    env_file = tmp_path / "nginx-webui.env"
    env_file.write_text("NGINX_STATUS_URL=\nNGINX_CTL_URL=\n")
    monkeypatch.setattr(mgr, "ENV_FILE_PATH", env_file)
    files = mgr.config_files()
    assert ".env" in files
    got = mgr.read_config(".env")
    assert "NGINX_STATUS_URL" in got["content"]
    assert got["path"] == str(env_file)
    mgr.write_config(".env", "NGINX_STATUS_URL=http://x\n")
    assert env_file.read_text() == "NGINX_STATUS_URL=http://x\n"


def test_env_file_omitted_when_absent(conf, monkeypatch, tmp_path):
    monkeypatch.setattr(mgr, "ENV_FILE_PATH", tmp_path / "missing.env")
    assert ".env" not in mgr.config_files()
    with pytest.raises(RuntimeError):
        mgr.read_config(".env")


def test_read_write_config_roundtrip(conf):
    mgr.write_config("conf.d/extra.conf", "client_max_body_size 25m;")
    out = mgr.read_config("conf.d/extra.conf")
    assert out["content"] == "client_max_body_size 25m;"


def test_read_config_rejects_traversal(conf):
    with pytest.raises(RuntimeError):
        mgr.read_config("../nginx.conf")


def test_write_config_rejects_traversal(conf):
    with pytest.raises(RuntimeError):
        mgr.write_config("../../etc/passwd", "x")


def test_sites_list(conf):
    sites = mgr.sites()
    assert len(sites) == 1
    assert sites[0]["name"] == "example.test"
    assert sites[0]["enabled"] is False


def test_toggle_site_enable_disable(conf):
    assert mgr.toggle_site("example.test")["enabled"] is True
    assert (conf / "sites-enabled" / "example.test").exists()
    assert mgr.toggle_site("example.test")["enabled"] is False


def test_site_crud(conf):
    mgr.write_site("other.test", SITE)
    assert mgr.read_site("other.test")["name"] == "other.test"
    mgr.delete_site("other.test")
    with pytest.raises(RuntimeError):
        mgr.read_site("other.test")


def test_site_name_safety(conf):
    with pytest.raises(RuntimeError):
        mgr.write_site("../evil", SITE)


def test_create_site_generates_server_block(conf):
    r = mgr.create_site("api", "api.example.com", "http://127.0.0.1:8080")
    content = mgr.read_site("api")["content"]
    assert "server_name api.example.com;" in content
    assert "proxy_pass http://127.0.0.1:8080;" in content
    assert r["enabled"] is False


def test_create_site_websocket(conf):
    mgr.create_site("ws", "ws.example.com", "http://127.0.0.1:3000", websocket=True)
    content = mgr.read_site("ws")["content"]
    assert "proxy_set_header Upgrade $http_upgrade;" in content


def test_create_site_duplicate(conf):
    mgr.create_site("api", "api.example.com", "http://x")
    with pytest.raises(RuntimeError):
        mgr.create_site("api", "api.example.com", "http://y")
    r = mgr.create_site("api", "api.example.com", "http://y", overwrite=True)
    assert r["name"] == "api"


def test_make_server_block_sanity():
    body = mgr.make_server_block("Example.COM", "http://10.0.0.1:9000", port=443)
    assert "server_name example.com;" in body
    assert "listen 443" in body


def test_make_server_block_tls():
    body = mgr.make_server_block("s.test", "http://10.0.0.1:9000", port=443, tls=True,
                                 cert="/etc/ssl/full.pem", key="/etc/ssl/key.pem", redirect_http=True,
                                 client_max_body_size="10m", proxy_read_timeout="90s")
    assert "listen 443 ssl;" in body
    assert "ssl_certificate /etc/ssl/full.pem;" in body
    assert "ssl_certificate_key /etc/ssl/key.pem;" in body
    assert "client_max_body_size 10m;" in body
    assert "proxy_read_timeout 90s;" in body
    assert "return 301 https://$host$request_uri;" in body
    assert body.count("server {") == 2


def test_make_server_block_tls_requires_cert():
    with pytest.raises(RuntimeError):
        mgr.make_server_block("s.test", "http://x", tls=True)


def test_make_server_block_http_port_for_redirect():
    body = mgr.make_server_block("s.test", "http://10.0.0.1:9000", port=8443, http_port=8080,
                                 tls=True, cert="/c.pem", key="/k.pem", redirect_http=True)
    assert "listen 8080;" in body
    assert "listen 8443 ssl;" in body
    assert body.count("server {") == 2


def test_create_site_parses_separate_ports(conf):
    mgr.create_site("sep", "sep.test", "http://127.0.0.1:3000", port=8443, http_port=8080,
                    tls=True, cert="/c.pem", key="/k.pem", redirect_http=True)
    f = mgr.read_site("sep")["fields"]
    assert f["listen"] == 8443
    assert f["http_listen"] == 8080
    assert f["redirect_http"] is True


def test_read_site_parses_common_fields(conf):
    mgr.create_site(
        "tls.test", "tls.test", "http://127.0.0.1:3000", port=443,
        tls=True, cert="/etc/ssl/full.pem", key="/etc/ssl/key.pem",
        redirect_http=True, client_max_body_size="10m", proxy_read_timeout="90s",
    )
    f = mgr.read_site("tls.test")["fields"]
    assert f["ssl"] is True
    assert f["ssl_certificate"] == "/etc/ssl/full.pem"
    assert f["ssl_certificate_key"] == "/etc/ssl/key.pem"
    assert f["redirect_http"] is True
    assert f["client_max_body_size"] == "10m"
    assert f["proxy_read_timeout"] == "90s"


def test_update_site_tls_off_removes_ssl(conf):
    mgr.create_site("x.test", "x.test", "http://127.0.0.1:3000", port=443,
                    tls=True, cert="/etc/ssl/full.pem", key="/etc/ssl/key.pem", redirect_http=True)
    mgr.update_site("x.test", tls=False)
    f = mgr.read_site("x.test")["fields"]
    assert f["ssl"] is False
    assert f["redirect_http"] is False
    assert "ssl_certificate" not in mgr.read_site("x.test")["content"]


def test_read_site_parses_fields(conf):
    d = mgr.read_site("example.test")
    assert d["fields"]["server_name"] == "example.test"
    assert d["fields"]["listen"] == 80
    assert d["fields"]["proxy_pass"] == "http://127.0.0.1:3000"
    assert d["fields"]["websocket"] is False


def test_update_site_from_fields(conf):
    mgr.update_site("example.test", domain="new.test", upstream="http://10.0.0.5:9000", port=443, websocket=True)
    content = mgr.read_site("example.test")["content"]
    assert "server_name new.test;" in content
    assert "proxy_pass http://10.0.0.5:9000;" in content
    assert "listen 443" in content
    assert "Connection 'upgrade'" in content


def test_update_site_unknown(conf):
    with pytest.raises(RuntimeError):
        mgr.update_site("ghost", domain="x.test", upstream="http://x")


def test_update_site_needs_domain(conf):
    mgr.write_site("plain", "server { listen 80; }")
    with pytest.raises(RuntimeError):
        mgr.update_site("plain")  # no content, no fields, no server_name => raise


def test_update_site_rename(conf):
    mgr.toggle_site("example.test", enable=True)
    res = mgr.update_site("example.test", domain="renamed.test", new_name="moved")
    assert res["name"] == "moved"
    assert (conf / "sites-available" / "moved").exists()
    assert not (conf / "sites-available" / "example.test").exists()
    assert (conf / "sites-enabled" / "moved").exists()  # symlink followed the rename
    content = mgr.read_site("moved")["content"]
    assert "server_name renamed.test;" in content


def test_update_site_rename_collision(conf):
    mgr.create_site("other", "other.test", "http://10.0.0.1:1")
    with pytest.raises(RuntimeError):
        mgr.update_site("example.test", new_name="other")


def test_update_site_rename_keeps_content(conf):
    mgr.update_site("example.test", content="server { listen 90; }", new_name="rawsite")
    assert not (conf / "sites-available" / "example.test").exists()
    assert (conf / "sites-available" / "rawsite").exists()


# ── Saved SSL certificates ───────────────────────────────────────────────

CERT_PEM = "-----BEGIN CERTIFICATE-----\nMIIB\n-----END CERTIFICATE-----\n"
KEY_PEM = "-----BEGIN PRIVATE KEY-----\nMIIE\n-----END PRIVATE KEY-----\n"


@pytest.fixture()
def ssl_store(conf, monkeypatch):
    path = conf / "webui-ssl-store.json"
    certs_dir = conf / "ssl"
    monkeypatch.setattr(mgr, "SSL_STORE_FILE", str(path))
    monkeypatch.setattr(mgr, "SSL_CERTS_DIR", str(certs_dir))
    if path.exists():
        path.unlink()
    return path


def test_ssl_crud(ssl_store):
    assert mgr.ssl_certs() == []
    mgr.add_ssl("le-main", cert="/etc/letsencrypt/full.pem", key="/etc/letsencrypt/key.pem")
    certs = mgr.ssl_certs()
    assert len(certs) == 1
    assert certs[0]["name"] == "le-main"
    assert certs[0]["cert"] == "/etc/letsencrypt/full.pem"
    assert certs[0]["key"] == "/etc/letsencrypt/key.pem"
    mgr.update_ssl("le-main", cert="/c2.pem", key="/k2.pem")
    assert mgr.get_ssl("le-main")["cert"] == "/c2.pem"
    assert mgr.get_ssl("le-main")["key"] == "/k2.pem"
    mgr.delete_ssl("le-main")
    assert mgr.ssl_certs() == []


def test_ssl_content_mode_writes_files(ssl_store):
    r = mgr.add_ssl("pasted", cert_content=CERT_PEM, key_content=KEY_PEM)
    assert r["mode"] == "content"
    assert r["cert"] == str(Path(ssl_store).parent / "ssl" / "pasted" / "fullchain.pem")
    assert Path(r["cert"]).read_text().strip() == CERT_PEM.strip()
    assert Path(r["key"]).read_text().strip() == KEY_PEM.strip()
    e = mgr.get_ssl("pasted")
    assert e["cert_content"] == CERT_PEM.strip()
    assert "key_content" not in e


def test_ssl_content_validation(ssl_store):
    with pytest.raises(RuntimeError):
        mgr.add_ssl("x", cert_content="not a pem", key_content=KEY_PEM)
    with pytest.raises(RuntimeError):
        mgr.add_ssl("x", cert_content=CERT_PEM, key_content="not a key")
    with pytest.raises(RuntimeError):
        mgr.add_ssl("x", cert_content=CERT_PEM)  # key content missing


def test_ssl_content_update_rewrites_files(ssl_store):
    mgr.add_ssl("pasted", cert_content=CERT_PEM, key_content=KEY_PEM)
    cert2 = CERT_PEM.replace("MIIB", "MIIC")
    mgr.update_ssl("pasted", cert_content=cert2, key_content=KEY_PEM)
    e = mgr.get_ssl("pasted")
    assert Path(e["cert"]).read_text().strip() == cert2.strip()
    assert e["mode"] == "content"


def test_ssl_content_delete_removes_files(ssl_store):
    mgr.add_ssl("pasted", cert_content=CERT_PEM, key_content=KEY_PEM)
    d = Path(mgr.get_ssl("pasted")["cert"]).parent
    assert d.exists()
    mgr.delete_ssl("pasted")
    assert not d.exists()
    assert mgr.ssl_certs() == []


def test_ssl_path_to_content_switch(ssl_store):
    mgr.add_ssl("x", cert="/c.pem", key="/k.pem")
    mgr.update_ssl("x", cert_content=CERT_PEM, key_content=KEY_PEM)
    e = mgr.get_ssl("x")
    assert e["mode"] == "content"
    assert Path(e["cert"]).read_text().strip() == CERT_PEM.strip()


def test_ssl_validation(ssl_store):
    with pytest.raises(RuntimeError):
        mgr.add_ssl("", cert="/c", key="/k")
    with pytest.raises(RuntimeError):
        mgr.add_ssl("bad/name", cert="/c", key="/k")
    with pytest.raises(RuntimeError):
        mgr.add_ssl("x", cert="", key="/k")
    with pytest.raises(RuntimeError):
        mgr.add_ssl("x", cert="/c", key="")


def test_ssl_duplicate(ssl_store):
    mgr.add_ssl("x", cert="/c", key="/k")
    with pytest.raises(RuntimeError):
        mgr.add_ssl("x", cert="/c2", key="/k2")


def test_ssl_missing_ops(ssl_store):
    with pytest.raises(RuntimeError):
        mgr.update_ssl("ghost", cert="/c", key="/k")
    with pytest.raises(RuntimeError):
        mgr.delete_ssl("ghost")


def test_ssl_store_persists_reload(conf, monkeypatch):
    path = conf / "webui-ssl-store.json"
    monkeypatch.setattr(mgr, "SSL_STORE_FILE", str(path))
    monkeypatch.setattr(mgr, "SSL_CERTS_DIR", str(conf / "ssl"))
    mgr.add_ssl("persist", cert="/c.pem", key="/k.pem")
    assert mgr._load_ssl_store()["persist"]["cert"] == "/c.pem"
    assert path.exists()


def test_ssl_store_corrupt_file_ignored(ssl_store):
    ssl_store.write_text("{not json")
    assert mgr.ssl_certs() == []
    mgr.add_ssl("fresh", cert="/c", key="/k")
    assert len(mgr.ssl_certs()) == 1


class FakeHTTPResp:
    def __init__(self, body, status=200, server="nginx/1.24.0"):
        self.body = body
        self.status = status
        self.headers = {"Server": server}

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def read(self, n):
        return self.body.encode()


class FakeCTLResp:
    """Control-agent response: returns the given JSON payload."""

    def __init__(self, payload):
        self.payload = payload

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def read(self, n=-1):
        return json.dumps(self.payload).encode()


def test_status_via_agent(conf, monkeypatch):
    def urlopen(req, timeout=None):
        return FakeCTLResp({
            "version": "1.26.0", "running": True, "master_pid": "999",
            "workers": 4, "config_file": "/etc/nginx/nginx.conf",
            "conf_dir": "/etc/nginx", "status_source": "agent",
        })

    monkeypatch.setattr(mgr, "NGINX_CTL_URL", "http://127.0.0.1:9401")
    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    s = mgr.status()
    assert s["status_source"] == "agent"
    assert s["version"] == "1.26.0"
    assert s["master_pid"] == "999"
    assert s["running"] is True
    assert s["workers"] == 4


def test_control_via_agent(conf, monkeypatch):
    requests = []

    def urlopen(req, timeout=None):
        requests.append(req.full_url)
        if req.full_url.endswith("/status"):
            return FakeCTLResp({"version": "v", "running": True})
        return FakeCTLResp({"ok": True, "output": "sent", "error": ""})

    monkeypatch.setattr(mgr, "NGINX_CTL_URL", "http://127.0.0.1:9401")
    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    assert mgr.reload()["message"].startswith("nginx reloaded via host agent")
    assert mgr.restart()["message"].startswith("nginx restarted via host agent")
    assert mgr.check_config()["valid"] is True
    assert any(u.endswith("/reload") for u in requests)
    assert any(u.endswith("/restart") for u in requests)
    assert any(u.endswith("/check") for u in requests)


def test_control_via_agent_failure(conf, monkeypatch):
    def urlopen(req, timeout=None):
        return FakeCTLResp({"ok": False, "output": "", "error": "syntax error"})

    monkeypatch.setattr(mgr, "NGINX_CTL_URL", "http://127.0.0.1:9401")
    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    with pytest.raises(RuntimeError):
        mgr.reload()
    assert mgr.check_config()["valid"] is False


def test_control_agent_unreachable(conf, monkeypatch):
    import urllib.error

    def boom(req, timeout=None):
        raise urllib.error.URLError("refused")

    monkeypatch.setattr(mgr, "NGINX_CTL_URL", "http://127.0.0.1:9")
    monkeypatch.setattr(urllib.request, "urlopen", boom)
    with pytest.raises(RuntimeError):
        mgr.reload()


def test_status_local_preferred_without_agent(conf, monkeypatch):
    monkeypatch.setattr(mgr, "NGINX_CTL_URL", "")
    monkeypatch.setattr(mgr, "NGINX_STATUS_URL", "")
    monkeypatch.setattr(mgr, "_run", fake_run())
    s = mgr.status()
    assert s.get("status_source") != "agent"
    assert s["running"] is True


def test_re_status_http(conf, monkeypatch):
    monkeypatch.setattr(mgr, "NGINX_STATUS_URL", "http://example/nginx_status")
    monkeypatch.setattr(
        urllib.request, "urlopen",
        lambda req, timeout=None: FakeHTTPResp("Active connections: 12\nserver accepts handled requests"),
    )
    s = mgr.status()
    assert s["running"] is True
    assert s["status_source"] == "http"
    assert s["version"] == "1.24.0"
    assert s["active_connections"] == 12


def test_status_http_down(conf, monkeypatch):
    import urllib.error

    def boom(req, timeout=None):
        raise urllib.error.URLError("connection refused")
    monkeypatch.setattr(mgr, "NGINX_STATUS_URL", "http://example/nginx_status")
    monkeypatch.setattr(urllib.request, "urlopen", boom)
    s = mgr.status()
    assert s["running"] is False
    assert "failed" in s["error"]


def test_status_http_ignored_when_unset(conf, monkeypatch):
    monkeypatch.setattr(mgr, "NGINX_STATUS_URL", "")
    monkeypatch.setattr(mgr, "_run", fake_run())
    s = mgr.status()
    assert s.get("status_source") != "http"
    assert s["running"] is True


def test_backup_restore_roundtrip(conf):
    blob = mgr.backup_data()
    assert blob.startswith(b"\x1f\x8b")
    (conf / "nginx.conf").write_text("user nobody;\n")
    (conf / "sites-available" / "post-backup.test").write_text(SITE)
    mgr.restore_backup(blob, apply_check=False)
    assert (conf / "nginx.conf").read_text() == CONF.format()
    assert (conf / "sites-available" / "post-backup.test").exists()


def test_restore_traversal_ignored(conf):
    from tarfile import TarInfo
    import io
    import tarfile
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        info = TarInfo("nginx-config/../../escape.txt")
        info.size = 4
        tf.addfile(info, io.BytesIO(b"evil"))
    outside = conf.parent / "escape.txt"
    if outside.exists():
        outside.unlink()
    mgr.restore_backup(buf.getvalue(), apply_check=False)
    assert not outside.exists()

# ── Hardening: no shell, names, form fields, restart, keys, restore ────────

POSIX = os.name != "nt"


def test_run_refuses_shell_strings():
    with pytest.raises(TypeError):
        mgr._run("nginx -t; id")


@pytest.mark.parametrize("kwargs", [
    {"domain": "a.com; root /", "upstream": "http://127.0.0.1:3000"},
    {"domain": "a.com", "upstream": "http://127.0.0.1:3000; }\nserver {"},
    {"domain": "a.com", "upstream": "http://x y"},
    {"domain": "a.com", "upstream": "ftp://x"},
    {"domain": "a.com", "upstream": "http://x", "client_max_body_size": "10m; autoindex on"},
    {"domain": "a.com", "upstream": "http://x", "proxy_read_timeout": "60s;"},
    {"domain": "a.com", "upstream": "http://x", "port": 70000},
    {"domain": "a.com", "upstream": "http://x", "tls": True, "cert": "/c.pem; include /x", "key": "/k.pem"},
    {"domain": "a.com", "upstream": "http://x", "tls": True, "cert": "relative.pem", "key": "/k.pem"},
])
def test_make_server_block_rejects_injection(kwargs):
    with pytest.raises(RuntimeError):
        mgr.make_server_block(**kwargs)


@pytest.mark.parametrize("domain,upstream", [
    ("app.example.com", "http://127.0.0.1:3000"),
    ("*.example.com", "https://backend:8443/api/"),
    ("_", "http://unix:/run/app.sock:"),
    ("Example.COM", "http://[::1]:8080"),
])
def test_make_server_block_accepts_normal_values(domain, upstream):
    body = mgr.make_server_block(domain, upstream, client_max_body_size="10m", proxy_read_timeout="60s")
    assert f"server_name {domain.lower()};" in body
    assert f"proxy_pass {upstream};" in body


def test_new_names_are_restricted_but_existing_files_still_work(conf):
    for bad in ("x');alert(1);('", "a b", "-flag", ".hidden", "x;id"):
        with pytest.raises(RuntimeError, match="Invalid site name"):
            mgr.create_site(bad, "a.test", "http://127.0.0.1:1")
    odd = conf / "sites-available" / "legacy site"
    odd.write_text(SITE)
    assert mgr.read_site("legacy site")["name"] == "legacy site"


def test_restart_refused_when_config_test_fails(conf, monkeypatch):
    calls = []

    def _run(cmd, timeout=10):
        calls.append(cmd)
        if "-t" in cmd:
            return "", "nginx: [emerg] unexpected '}'", 1
        return "", "", 0
    monkeypatch.setattr(mgr, "NGINX_CTL_URL", "")
    monkeypatch.setattr(mgr, "_run", _run)
    with pytest.raises(RuntimeError, match="not restarting"):
        mgr.restart()
    assert not any("systemctl" in c for c in calls)


def test_restart_via_agent_refused_when_check_fails(conf, monkeypatch):
    seen = []

    def urlopen(req, timeout=None):
        seen.append(req.full_url)
        return FakeCTLResp({"ok": False, "error": "syntax error"})
    monkeypatch.setattr(mgr, "NGINX_CTL_URL", "http://127.0.0.1:9401")
    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    with pytest.raises(RuntimeError, match="not restarting"):
        mgr.restart()
    assert not any(u.endswith("/restart") for u in seen)


def test_agent_requests_carry_token(conf, monkeypatch):
    headers = {}

    def urlopen(req, timeout=None):
        headers.update(req.header_items())
        return FakeCTLResp({"ok": True})
    monkeypatch.setattr(mgr, "NGINX_CTL_URL", "http://127.0.0.1:9401")
    monkeypatch.setattr(mgr, "NGINX_CTL_TOKEN", "s3cret")
    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    mgr.reload()
    assert headers.get("X-agent-token") == "s3cret"


def test_private_key_is_owner_only_and_never_stored_or_returned(ssl_store):
    r = mgr.add_ssl("pasted", cert_content=CERT_PEM, key_content=KEY_PEM)
    assert "key_content" not in r
    assert "key_content" not in json.loads(Path(ssl_store).read_text())["pasted"]
    assert all("key_content" not in c for c in mgr.ssl_certs())
    assert Path(r["key"]).read_text().strip() == KEY_PEM.strip()
    if POSIX:
        assert (os.stat(r["key"]).st_mode & 0o777) == 0o600
        assert (os.stat(ssl_store).st_mode & 0o777) == 0o600


def test_update_pasted_cert_keeps_key_when_key_left_empty(ssl_store):
    r = mgr.add_ssl("pasted", cert_content=CERT_PEM, key_content=KEY_PEM)
    cert2 = CERT_PEM.replace("MIIB", "MIIC")
    mgr.update_ssl("pasted", cert_content=cert2, key_content="")
    assert Path(r["cert"]).read_text().strip() == cert2.strip()
    assert Path(r["key"]).read_text().strip() == KEY_PEM.strip()


def test_harden_ssl_store_strips_legacy_keys(ssl_store):
    keyfile = Path(ssl_store).parent / "legacy.key"
    keyfile.write_text(KEY_PEM)
    Path(ssl_store).write_text(json.dumps({"old": {
        "cert": "/c.pem", "key": str(keyfile), "mode": "content",
        "cert_content": CERT_PEM, "key_content": KEY_PEM}}))
    assert mgr.harden_ssl_store() is True
    assert "key_content" not in json.loads(Path(ssl_store).read_text())["old"]
    if POSIX:
        assert (os.stat(keyfile).st_mode & 0o777) == 0o600
    assert mgr.harden_ssl_store() is False  # already clean


def test_restore_rollback_removes_files_the_backup_added(conf, monkeypatch):
    import io
    import tarfile
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for name, data in {"nginx-config/nginx.conf": b"BROKEN {",
                           "nginx-config/conf.d/new.conf": b"evil on;"}.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))
    before = (conf / "nginx.conf").read_text()
    monkeypatch.setattr(mgr, "check_config", lambda: {"valid": False, "error": "emerg", "output": ""})
    with pytest.raises(RuntimeError, match="files added by the backup removed"):
        mgr.restore_backup(buf.getvalue(), apply_check=True)
    assert (conf / "nginx.conf").read_text() == before
    assert not (conf / "conf.d" / "new.conf").exists()
