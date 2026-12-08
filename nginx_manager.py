"""Operate an nginx installation from Python: status, config, sites,
validation (nginx -t), reload, logs, backup/restore, and server-block
generation. API-only backend — no UI served here.
"""
import io
import json
import os
import re
import subprocess
import tarfile
import tempfile
import urllib.request
from pathlib import Path

NGINX_CONF_DIR = os.environ.get("NGINX_CONF_DIR", "/etc/nginx")
NGINX_PIDFILE = "/run/nginx.pid"
LOG_FILE = os.environ.get("LOG_FILE", "").strip()
TIMEOUT = int(os.environ.get("NGINX_TIMEOUT", "10"))
# Set this to an HTTP endpoint nginx itself serves (e.g. stub_status at
# /nginx_status) to detect "running" over HTTP — required when nginx-webui
# runs in a container and cannot see the host's /proc or /run/nginx.pid.
NGINX_STATUS_URL = os.environ.get("NGINX_STATUS_URL", "").strip()
# Set this to the host-side control agent (repo: host_agent.py) so status,
# `nginx -t`, reload and restart act on the HOST nginx — required when
# nginx-webui runs in a container (it cannot signal the host master itself).
NGINX_CTL_URL = os.environ.get("NGINX_CTL_URL", "").strip()

# The nginx-webui environment file (NGINX_STATUS_URL / NGINX_CTL_URL / …).
# Shown as ".env" in the config-file editor when present. The bare-metal
# default matches the systemd EnvironmentFile; docker-compose mounts ./.env
# at this path. Edits take effect after the service is restarted.
ENV_FILE_PATH = Path(os.environ.get("NGINX_WEBUI_ENV_FILE", "/etc/nginx-webui.env"))

NGINX_CONF = f"{NGINX_CONF_DIR}/nginx.conf"
_IS_ROOT = hasattr(os, "geteuid") and os.geteuid() == 0


def _sudo():
    return [] if _IS_ROOT else ["sudo", "-n"]


def _run(cmd, timeout=TIMEOUT):
    """Run a command given as an argument list. Never through a shell: site
    and certificate names end up in paths, and must not be shell syntax."""
    if isinstance(cmd, str):
        raise TypeError("_run takes an argument list, not a shell string")
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return r.stdout.strip(), r.stderr.strip(), r.returncode
    except subprocess.TimeoutExpired:
        raise RuntimeError("Command timed out") from None
    except FileNotFoundError:
        return "", f"command not found: {cmd[0]}", 127


def _read_file(path):
    try:
        return Path(path).read_text()
    except FileNotFoundError:
        return ""
    except PermissionError:
        out, _, _ = _run(_sudo() + ["cat", "--", str(path)])
        return out


def _write_file(path, content, mode=None):
    """Write a file. mode (e.g. 0o600 for private keys) is applied before any
    content is written, so a secret is never briefly world-readable."""
    path = str(path)
    try:
        if mode is None:
            Path(path).write_text(content)
        else:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
            if hasattr(os, "fchmod"):   # also tightens a file that already existed
                os.fchmod(fd, mode)
            with os.fdopen(fd, "w") as f:
                f.write(content)
            if not hasattr(os, "fchmod"):
                os.chmod(path, mode)
        return
    except PermissionError:
        pass
    # Unprivileged: stage in a private temp file (mkstemp is 0600) and copy with sudo.
    fd, tmp = tempfile.mkstemp(prefix="nginx-ui-")
    try:
        with os.fdopen(fd, "w") as f:
            f.write(content)
        _, err, rc = _run(_sudo() + ["cp", "--", tmp, path], timeout=15)
        if rc != 0:
            raise RuntimeError(err or f"could not write {path}")
        _run(_sudo() + ["chmod", oct(mode or 0o644)[2:], "--", path], timeout=15)
    finally:
        try:
            os.unlink(tmp)
        except OSError:
            pass


# ── Status ──────────────────────────────────────────────────────────────────

def _process_alive(pid):
    """Liveness without signalling: /proc entry exists for any owner; fall
    back to signal 0 for cooperative processes."""
    if not pid:
        return False
    if os.path.exists(f"/proc/{pid}"):
        return True
    if not str(pid).isdigit():
        return False
    _, _, rc = _run(["kill", "-0", str(pid)])
    return rc == 0


# Shared secret for the host agent (AGENT_TOKEN on the host side).
NGINX_CTL_TOKEN = os.environ.get("NGINX_CTL_TOKEN", "").strip()


def _host_probe(action, method="POST", timeout=20):
    """Talk to the host-side control agent (NGINX_CTL_URL)."""
    url = f"{NGINX_CTL_URL.rstrip('/')}/{action}"
    if method == "GET":
        req = urllib.request.Request(url, method="GET")
    else:
        req = urllib.request.Request(url, method="POST", data=b"{}")
        req.add_header("Content-Type", "application/json")
    if NGINX_CTL_TOKEN:
        req.add_header("X-Agent-Token", NGINX_CTL_TOKEN)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8", "replace") or "{}")
    except OSError as e:
        raise RuntimeError(f"nginx control agent unreachable at {NGINX_CTL_URL}: {e}") from e


def status():
    if NGINX_CTL_URL:
        p = _host_probe("status", method="GET")
        if not isinstance(p, dict):
            raise RuntimeError("nginx control agent returned an invalid status")
        return {
            "version": p.get("version") or "(unknown)",
            "running": bool(p.get("running")),
            "master_pid": p.get("master_pid", ""),
            "workers": p.get("workers", 0),
            "config_file": p.get("config_file") or NGINX_CONF,
            "conf_dir": p.get("conf_dir") or NGINX_CONF_DIR,
            "status_source": "agent",
        }
    if NGINX_STATUS_URL:
        return _status_http()
    return _status_local()


def _status_local():
    version = ""
    out, err, _ = _run(["nginx", "-v"])
    version = (err or out).strip().replace("nginx version:", "").replace("nginx/", "", 1).strip()

    pid_path = Path(NGINX_PIDFILE)
    master_pid = ""
    running = False
    if pid_path.exists():
        try:
            master_pid = pid_path.read_text().strip()
        except Exception:
            pass
        running = pid_path.exists() and _process_alive(master_pid)

    workers = 0
    try:
        workers = int(_run(["pgrep", "-fc", "nginx: worker"])[0] or 0)
    except (ValueError, RuntimeError):
        workers = 0

    config = ""
    out, _, _ = _run(["nginx", "-T"])
    m = re.search(r"configuration file: (\S+)", out)
    if m:
        config = m.group(1)

    return {
        "version": version or "(unknown)",
        "running": running,
        "master_pid": master_pid,
        "workers": workers,
        "config_file": config or NGINX_CONF,
        "conf_dir": NGINX_CONF_DIR,
    }


def _status_http():
    """Status via an HTTP probe of nginx itself (works from inside a container).

    Point NGINX_STATUS_URL at a stub_status endpoint, e.g.
    NGINX_STATUS_URL=http://host.docker.internal:8080/nginx_status
    """
    info = {
        "version": "(unknown)", "running": False, "master_pid": "", "workers": 0,
        "config_file": NGINX_CONF, "conf_dir": NGINX_CONF_DIR, "status_source": "http",
    }
    try:
        req = urllib.request.Request(NGINX_STATUS_URL, headers={"User-Agent": "nginx-webui/1"})
        with urllib.request.urlopen(req, timeout=3) as resp:
            body = resp.read(4096).decode("utf-8", errors="replace")
            server = resp.headers.get("Server", "")
    except OSError as e:
        info["error"] = f"status probe failed: {e}"
        return info
    m = re.search(r"nginx/([\d.]+)", server or "")
    if m:
        info["version"] = m.group(1)
    m = re.search(r"Active connections:\s*(\d+)", body)
    if m:
        info["active_connections"] = int(m.group(1))
    info["running"] = True
    return info


def check_config():
    if NGINX_CTL_URL:
        p = _host_probe("check")
        return {"valid": bool(p.get("ok") or p.get("valid")), "output": p.get("output", ""), "error": p.get("error", "")}
    out, err, rc = _run(_sudo() + ["nginx", "-t", "-c", NGINX_CONF])
    return {"valid": rc == 0, "output": out, "error": err}


def reload():
    if NGINX_CTL_URL:
        p = _host_probe("reload")
        if not p.get("ok"):
            raise RuntimeError(p.get("error") or "nginx reload failed on host")
        return {"output": p.get("output", ""), "message": "nginx reloaded via host agent"}
    out, err, rc = _run(_sudo() + ["nginx", "-s", "reload"])
    if rc != 0:
        raise RuntimeError(err or out or "nginx reload failed")
    return {"output": out, "message": "nginx reloaded"}


def restart():
    # Restarting with a broken config stops nginx and leaves every site down,
    # while a failed test keeps the running master on the previous config.
    check = check_config()
    if not check["valid"]:
        raise RuntimeError("nginx -t failed; not restarting (nginx keeps running with the "
                           "previous config):\n" + (check.get("error") or check.get("output") or ""))
    if NGINX_CTL_URL:
        p = _host_probe("restart")
        if not p.get("ok"):
            raise RuntimeError(p.get("error") or "nginx restart failed on host")
        return {"output": p.get("output", ""), "message": "nginx restarted via host agent"}
    out, err, rc = _run(_sudo() + ["systemctl", "restart", "nginx"])
    if rc != 0:
        raise RuntimeError(err or out or "nginx restart failed")
    return {"output": out, "message": "nginx restarted"}


# ── Config files ────────────────────────────────────────────────────────────

CONF_ROOTS = ("nginx.conf", "conf.d", "snippets", "modules-available", "modules-enabled")


def config_files():
    """List editable files as relative paths under NGINX_CONF_DIR."""
    files = []
    for root in CONF_ROOTS:
        base = Path(NGINX_CONF_DIR) / root
        if base.is_file():
            files.append(root)
        elif base.is_dir():
            for p in sorted(base.rglob("*.conf")):
                files.append(str(p.relative_to(NGINX_CONF_DIR)))
    if ENV_FILE_PATH.is_file():
        files.append(".env")
    return files


def _resolve(relative):
    if relative in (".env", "./.env"):
        return ENV_FILE_PATH
    base = Path(NGINX_CONF_DIR).resolve()
    target = (base / relative).resolve()
    if base != target and base not in target.parents:
        raise RuntimeError("Path escapes the nginx config directory")
    return target


def read_config(relative):
    path = _resolve(relative)
    if not path.exists():
        raise RuntimeError(f"{relative} does not exist")
    return {"name": relative, "path": str(path), "content": _read_file(path)}


def write_config(relative, content):
    path = _resolve(relative)
    _write_file(path, content)
    return {"name": relative, "path": str(path)}


# ── Sites (server blocks) ───────────────────────────────────────────────────

def _sites_available_dir():
    d = Path(NGINX_CONF_DIR) / "sites-available"
    if not d.exists():
        d.mkdir(parents=True)
    return d


def _sites_enabled_dir():
    d = Path(NGINX_CONF_DIR) / "sites-enabled"
    if not d.exists():
        d.mkdir(parents=True)
    return d


def _safe_site_name(name):
    """Names of EXISTING files: anything that stays inside the directory."""
    if not isinstance(name, str) or not name or name in (".", "..") or "/" in name \
            or "\\" in name or "\x00" in name:
        raise RuntimeError("Invalid site name")
    return name


# Names this app CREATES (new sites, renames, certificates): plain filename
# characters only, so they are harmless in paths, logs and HTML/JS.
_NEW_NAME_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9._-]{0,127}$")


def _new_name(name, what="site"):
    if not isinstance(name, str) or not _NEW_NAME_RE.match(name):
        raise RuntimeError(f"Invalid {what} name: use letters, digits, '.', '-' and '_' "
                           "(must not start with '.' or '-')")
    return name


def sites():
    available = _sites_available_dir()
    enabled = _sites_enabled_dir()
    out = []
    for p in sorted(available.glob("*")):
        if not p.is_file():
            continue
        link = enabled / p.name
        out.append({
            "name": p.name,
            "path": str(p),
            "enabled": link.exists(),
            "enabled_path": str(link),
        })
    return out


def _site_listen_ports(content):
    """Collect (port, ssl) pairs from all listen directives in a config."""
    out = []
    for m in re.finditer(r"listen\s+([^;]+);", content):
        directive = m.group(1).strip()
        ssl = bool(re.search(r"\bssl\b", directive))
        bare = directive.split()[0].replace("[::]:", "").replace("*:", "").strip()
        if bare.isdigit():
            out.append((int(bare), ssl))
    return out


def _site_fields(content):
    """Best-effort parse of the fields the wizard manages."""
    def _one(pat):
        m = re.search(pat, content)
        return m.group(1).strip() if m else ""
    names = _one(r"server_name\s+([^;]+);")
    ssl = bool(re.search(r"listen\s+\d+\s*ssl\b", content)) or \
        bool(re.search(r"^\s*ssl_certificate\b", content, re.M))
    ports = _site_listen_ports(content)
    ssl_ports = [p for p, is_ssl in ports if is_ssl]
    plain_ports = [p for p, is_ssl in ports if not is_ssl]
    listen = (ssl_ports or plain_ports or [None])[0]
    if plain_ports:
        http_listen = plain_ports[0]
    elif ssl_ports:
        http_listen = None
    else:
        http_listen = listen
    return {
        "server_name": names.split()[0] if names else "",
        "listen": listen,
        "http_listen": http_listen,
        "proxy_pass": _one(r"proxy_pass\s+([^\s;]+);"),
        "websocket": "upgrade" in content,
        "ssl": ssl,
        "ssl_certificate": _one(r"ssl_certificate\s+([^\s;]+);"),
        "ssl_certificate_key": _one(r"ssl_certificate_key\s+([^\s;]+);"),
        "redirect_http": bool(re.search(r"return\s+301\s+https://", content)),
        "client_max_body_size": _one(r"client_max_body_size\s+([^;]+);"),
        "proxy_read_timeout": _one(r"proxy_read_timeout\s+([^;]+);"),
    }


def read_site(name):
    name = _safe_site_name(name)
    path = _sites_available_dir() / name
    if not path.exists():
        raise RuntimeError(f"Site {name} not found")
    enabled = (_sites_enabled_dir() / name).exists()
    content = _read_file(path)
    return {"name": name, "content": content, "enabled": enabled, "path": str(path),
            "fields": _site_fields(content)}


def write_site(name, content):
    name = _safe_site_name(name)
    path = _sites_available_dir() / name
    _write_file(path, content)
    return {"name": name, "path": str(path)}


def update_site(name, content=None, domain=None, upstream=None, port=80, http_port=80, websocket=False,
                new_name=None, tls=None, cert=None, key=None, redirect_http=None,
                client_max_body_size=None, proxy_read_timeout=None):
    """Update a site from raw content or wizard fields; optionally rename the file."""
    name = _safe_site_name(name)
    new_name = _new_name(new_name) if new_name not in (None, "") else None
    if new_name and new_name != name:
        if (_sites_available_dir() / new_name).exists():
            raise RuntimeError(f"Site {new_name} already exists")
    if content is not None:
        result = write_site(name, content)
    else:
        path = _sites_available_dir() / name
        if not path.exists():
            raise RuntimeError(f"Site {name} not found")
        cur = read_site(name)
        fields = cur["fields"]
        new_domain = (domain if domain not in (None, "") else fields.get("server_name")) or ""
        new_upstream = (upstream if upstream not in (None, "") else fields.get("proxy_pass")) or "http://127.0.0.1:3000"
        new_port = int(port) if port not in (None, "") else (fields.get("listen") or 80)
        new_http_port = int(http_port) if http_port not in (None, "") else (fields.get("http_listen") or 80)
        if not new_domain:
            raise RuntimeError("Provide a domain to edit this site from the form")
        new_tls = bool(tls) if tls is not None else bool(fields.get("ssl"))
        new_cert = cert if cert is not None else (fields.get("ssl_certificate") if new_tls else None)
        new_key = key if key is not None else (fields.get("ssl_certificate_key") if new_tls else None)
        new_redirect = bool(redirect_http) if redirect_http is not None else bool(fields.get("redirect_http"))
        new_cmb = client_max_body_size if client_max_body_size is not None \
            else (fields.get("client_max_body_size") or None)
        new_timeout = proxy_read_timeout if proxy_read_timeout is not None \
            else (fields.get("proxy_read_timeout") or None)
        body = make_server_block(
            new_domain, new_upstream, port=new_port, http_port=new_http_port, websocket=bool(websocket),
            tls=new_tls, cert=new_cert, key=new_key, redirect_http=new_redirect,
            client_max_body_size=new_cmb, proxy_read_timeout=new_timeout,
        )
        _write_file(path, body)
        result = {"name": name, "path": str(path)}
    if new_name and new_name != name:
        _rename_site(name, new_name)
        result["name"] = new_name
        result["path"] = str(_sites_available_dir() / new_name)
    return result


def _rename_site(old, new):
    available = _sites_available_dir()
    enabled = _sites_enabled_dir()
    old_path, new_path = available / old, available / new
    try:
        old_path.rename(new_path)
    except PermissionError:
        _run(_sudo() + ["mv", "--", str(old_path), str(new_path)])
    old_link, new_link = enabled / old, enabled / new
    if old_link.exists() or old_link.is_symlink():
        _unlink(old_link)
        _link(new_path, new_link)


def delete_site(name):
    name = _safe_site_name(name)
    link = _sites_enabled_dir() / name
    path = _sites_available_dir() / name
    if link.exists():
        _unlink(link)
    if path.exists():
        _unlink(path)
    return {"name": name}


def toggle_site(name, enable=None):
    name = _safe_site_name(name)
    available = _sites_available_dir() / name
    enabled = _sites_enabled_dir() / name
    if not available.exists():
        raise RuntimeError(f"Site {name} not found in sites-available")
    want = (not enabled.exists()) if enable is None else bool(enable)
    if want and not enabled.exists():
        _link(available, enabled)
        return {"name": name, "enabled": True}
    if not want and enabled.exists():
        _unlink(enabled)
        return {"name": name, "enabled": False}
    return {"name": name, "enabled": enabled.exists()}


def _link(src, dst):
    try:
        os.symlink(src, dst)
    except PermissionError:
        _run(_sudo() + ["ln", "-s", "--", str(src), str(dst)])
    except FileExistsError:
        pass


def _unlink(path):
    try:
        os.unlink(path)
    except PermissionError:
        _run(_sudo() + ["rm", "-f", "--", str(path)])


# ── Server-block generation (reverse proxy wizard) ──────────────────────────

_PROXY_TEMPLATE = """# Auto-generated by nginx-webui — do not edit by hand.
server {{
    listen {port}{ssl};
    listen [::]:{port}{ssl};

    server_name {domain};
{body}

    location / {{
        proxy_pass {upstream};
        proxy_http_version 1.1;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
{timeout}{upgrade}
    }}
}}
"""

_REDIRECT_TEMPLATE = """
server {{
    listen {port};
    listen [::]:{port};

    server_name {domain};

    return 301 https://$host$request_uri;
}}
"""


# Form fields are pasted into nginx syntax, so each must be a single token
# with no ';', '{', '}', quotes or whitespace (those would end the directive
# and let a field add or break other directives).
_DOMAIN_RE = re.compile(r"^(\*\.)?[a-z0-9_]([a-z0-9_-]*[a-z0-9_])?(\.[a-z0-9_]([a-z0-9_-]*[a-z0-9_])?)*\.?$")
_UPSTREAM_RE = re.compile(r"^https?://[A-Za-z0-9._~:\[\]%-]+(/[A-Za-z0-9._~/%:@!$&()*+,=-]*)?$")
_PATH_RE = re.compile(r"^/[A-Za-z0-9._~/@+,=-]+$")
_SIZE_RE = re.compile(r"^\d+[kKmMgG]?$")
_TIME_RE = re.compile(r"^\d+(ms|s|m|h|d|w|M|y)?$")


def _port(value, what):
    try:
        p = int(value)
    except (TypeError, ValueError):
        raise RuntimeError(f"Invalid {what}: must be a number") from None
    if not 1 <= p <= 65535:
        raise RuntimeError(f"Invalid {what}: must be 1-65535")
    return p


def make_server_block(domain, upstream, port=80, http_port=80, websocket=False, tls=False,
                      cert=None, key=None, redirect_http=False,
                      client_max_body_size=None, proxy_read_timeout=None):
    domain = (domain or "").strip().lower()
    if not domain or len(domain) > 253 or not _DOMAIN_RE.match(domain):
        raise RuntimeError("Invalid domain (e.g. app.example.com or *.example.com)")
    upstream = (upstream or "http://127.0.0.1:3000").strip()
    if not _UPSTREAM_RE.match(upstream):
        raise RuntimeError("Invalid upstream: use http(s)://host:port[/path] with no spaces, ';', '{' or quotes")
    port = _port(port or 80, "port")
    http_port = _port(http_port or 80, "HTTP port")
    client_max_body_size = (str(client_max_body_size).strip() if client_max_body_size not in (None, "") else None)
    if client_max_body_size and not _SIZE_RE.match(client_max_body_size):
        raise RuntimeError("Invalid max upload size (e.g. 10m, 512k, 1g)")
    proxy_read_timeout = (str(proxy_read_timeout).strip() if proxy_read_timeout not in (None, "") else None)
    if proxy_read_timeout and not _TIME_RE.match(proxy_read_timeout):
        raise RuntimeError("Invalid upstream timeout (e.g. 60s, 5m)")
    tls = bool(tls)
    if tls:
        cert = (cert or "").strip()
        key = (key or "").strip()
        if not cert or not key:
            raise RuntimeError("Certificate and key paths are required for TLS")
        for label, value in (("certificate", cert), ("key", key)):
            if not _PATH_RE.match(value):
                raise RuntimeError(f"Invalid {label} path: must be an absolute path with no spaces, ';' or quotes")
    upgrade = ("        proxy_set_header Upgrade $http_upgrade;\n"
               "        proxy_set_header Connection 'upgrade';") if websocket else ""
    timeout = (f"        proxy_read_timeout {proxy_read_timeout};") if proxy_read_timeout else ""
    cmb = (f"    client_max_body_size {client_max_body_size};") if client_max_body_size else ""
    ssl_extra = (f"    ssl_certificate {cert};\n    ssl_certificate_key {key};") if tls else ""
    inline = "\n".join(x for x in (ssl_extra, cmb) if x)
    try:
        body = _PROXY_TEMPLATE.format(
            domain=domain, upstream=upstream,
            port=port, ssl=" ssl" if tls else "",
            body=inline, timeout=timeout, upgrade=upgrade,
        )
    except (ValueError, KeyError) as e:
        raise RuntimeError(f"Invalid server-block parameters: {e}") from e
    if tls and redirect_http:
        body = _REDIRECT_TEMPLATE.format(domain=domain, port=http_port) + "\n" + body
    return body


def create_site(name, domain, upstream, port=80, http_port=80, websocket=False, overwrite=False,
                tls=False, cert=None, key=None, redirect_http=False,
                client_max_body_size=None, proxy_read_timeout=None):
    name = _new_name(name or domain)
    path = _sites_available_dir() / name
    if path.exists() and not overwrite:
        raise RuntimeError(f"Site {name} already exists")
    body = make_server_block(domain, upstream, port=port, http_port=http_port, websocket=websocket,
                             tls=tls, cert=cert, key=key, redirect_http=redirect_http,
                             client_max_body_size=client_max_body_size,
                             proxy_read_timeout=proxy_read_timeout)
    _write_file(path, body)
    return {"name": name, "path": str(path), "enabled": False}


# ── Saved SSL certificates (named cert/key pairs) ────────────────────────────
# Sites reference these in the UI; only the paths matter to the generated
# config, so storing them here just avoids retyping long letsencrypt paths.
# An entry is either a pair of paths ("path" mode) or pasted PEM content
# ("content" mode) that is written to SSL_CERTS_DIR so both the host nginx
# master and this service (container-mounted /etc/nginx) can read it.

SSL_STORE_FILE = os.environ.get("SSL_STORE_FILE", f"{NGINX_CONF_DIR}/webui-ssl-store.json")
SSL_CERTS_DIR = os.environ.get("SSL_CERTS_DIR", f"{NGINX_CONF_DIR}/ssl")

_PEM_CERT_RE = re.compile(r"-----BEGIN [A-Z ]*CERTIFICATE-----")
_PEM_KEY_RE = re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----")


def _ssl_name_ok(name):
    return isinstance(name, str) and bool(_NEW_NAME_RE.match(name))


def _mkdir_p(path):
    try:
        Path(path).mkdir(parents=True, exist_ok=True)
    except PermissionError:
        _run(_sudo() + ["mkdir", "-p", "--", str(path)])


def _rmtree(path):
    try:
        import shutil
        shutil.rmtree(path)
    except FileNotFoundError:
        pass
    except PermissionError:
        _run(_sudo() + ["rm", "-rf", "--", str(path)])


def _load_ssl_store():
    try:
        data = json.loads(Path(SSL_STORE_FILE).read_text())
        if isinstance(data, dict):
            return {k: v for k, v in data.items() if isinstance(v, dict)}
        if isinstance(data, list):
            return {e["name"]: e for e in data
                    if isinstance(e, dict) and e.get("name") and isinstance(e.get("cert"), str)}
    except (OSError, ValueError):
        pass
    return {}


# Private keys never go into the store JSON and are never returned by the
# API: they live only in SSL_CERTS_DIR/<name>/privkey.pem, mode 600 (nginx's
# master process reads them as root).
_SECRET_FIELDS = ("key_content",)


def _strip_secrets(entry):
    return {k: v for k, v in entry.items() if k not in _SECRET_FIELDS}


def _save_ssl_store(entries):
    payload = json.dumps({n: _strip_secrets(e) for n, e in entries.items()}, indent=2)
    dirpath = Path(SSL_STORE_FILE).parent
    dirpath.mkdir(parents=True, exist_ok=True)
    if _IS_ROOT:
        tmp = dirpath / f".ssl.{os.getpid()}.tmp"
        _write_file(tmp, payload, mode=0o600)
        tmp.replace(SSL_STORE_FILE)
    else:
        _write_file(SSL_STORE_FILE, payload, mode=0o600)


def _ssl_from_content(name, cert_content, key_content, existing=None):
    """Write pasted PEM to SSL_CERTS_DIR/<name>/ and return the stored entry.

    When updating a pasted certificate, key_content may be empty: the key
    already on disk is kept (the browser never receives it, so it can't
    send it back)."""
    cert_content = (cert_content or "").strip()
    key_content = (key_content or "").strip()
    d = Path(SSL_CERTS_DIR) / name
    key_path = d / "privkey.pem"
    keep_key = (not key_content and existing and existing.get("mode") == "content"
                and Path(existing.get("key", "")).is_file())
    if not cert_content or not (key_content or keep_key):
        raise RuntimeError("Both certificate and key content are required")
    if not _PEM_CERT_RE.search(cert_content):
        raise RuntimeError("Certificate content does not look like a PEM certificate")
    if key_content and not _PEM_KEY_RE.search(key_content):
        raise RuntimeError("Key content does not look like a PEM private key")
    _mkdir_p(d)
    cert_path = d / "fullchain.pem"
    _write_file(str(cert_path), cert_content + "\n", mode=0o644)
    if key_content:
        _write_file(str(key_path), key_content + "\n", mode=0o600)
    elif Path(existing["key"]) != key_path:
        _write_file(str(key_path), _read_file(existing["key"]), mode=0o600)
    return {"cert": str(cert_path), "key": str(key_path), "mode": "content",
            "cert_content": cert_content}


def harden_ssl_store():
    """Fix stores written by older releases: drop stored private keys and make
    pasted key files owner-only. Safe to run repeatedly."""
    path = Path(SSL_STORE_FILE)
    if not path.is_file():
        return False
    try:
        raw = json.loads(path.read_text())
    except (OSError, ValueError):
        return False
    store = _load_ssl_store()
    leaked = isinstance(raw, dict) and any(
        isinstance(e, dict) and any(f in e for f in _SECRET_FIELDS) for e in raw.values())
    for entry in store.values():
        if entry.get("mode") == "content" and entry.get("key"):
            try:
                os.chmod(entry["key"], 0o600)
            except OSError:
                pass
    if leaked:
        _save_ssl_store(store)
    else:
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
    return leaked


def ssl_certs():
    return [{"name": name, **_strip_secrets(entry)} for name, entry in sorted(_load_ssl_store().items())]


def get_ssl(name):
    entry = _load_ssl_store().get(name)
    if not entry:
        raise RuntimeError(f"Certificate '{name}' not found")
    return {"name": name, **_strip_secrets(entry)}


def add_ssl(name, cert=None, key=None, cert_content=None, key_content=None):
    name = (name or "").strip()
    if not _ssl_name_ok(name):
        raise RuntimeError("Invalid certificate name: use letters, digits, '.', '-' and '_' "
                           "(must not start with '.' or '-')")
    use_content = bool((cert_content or "").strip() or (key_content or "").strip())
    if use_content:
        entry = _ssl_from_content(name, cert_content, key_content)
    else:
        cert = (cert or "").strip()
        key = (key or "").strip()
        if not cert or not key:
            raise RuntimeError("Provide certificate/key paths, or paste the PEM content")
        entry = {"cert": cert, "key": key}
    store = _load_ssl_store()
    if name in store:
        raise RuntimeError(f"Certificate '{name}' already exists")
    store[name] = entry
    _save_ssl_store(store)
    return {"name": name, **_strip_secrets(entry)}


def update_ssl(name, cert=None, key=None, cert_content=None, key_content=None):
    store = _load_ssl_store()
    if name not in store:
        raise RuntimeError(f"Certificate '{name}' not found")
    use_content = bool((cert_content or "").strip() or (key_content or "").strip())
    if use_content:
        entry = _ssl_from_content(name, cert_content, key_content, existing=store[name])
    else:
        cert = (cert or "").strip()
        key = (key or "").strip()
        if not cert or not key:
            raise RuntimeError("Certificate and key paths are required")
        entry = {"cert": cert, "key": key}
    store[name] = entry
    _save_ssl_store(store)
    return {"name": name, **_strip_secrets(entry)}


def delete_ssl(name):
    store = _load_ssl_store()
    if name not in store:
        raise RuntimeError(f"Certificate '{name}' not found")
    entry = store.pop(name)
    _save_ssl_store(store)
    if entry.get("mode") == "content":
        _rmtree(Path(SSL_CERTS_DIR) / name)
    return {"name": name}


# ── Logs ────────────────────────────────────────────────────────────────────

def get_logs(lines=100, query=""):
    out = ""
    try:
        n = str(max(1, min(int(lines), 10000)))
    except (TypeError, ValueError):
        n = "100"
    if LOG_FILE:
        candidates = [("LOG_FILE", ["tail", "-n", n, "--", LOG_FILE])]
    else:
        candidates = [
            ("error.log", ["tail", "-n", n, "--", "/var/log/nginx/error.log"]),
            ("access.log", ["tail", "-n", n, "--", "/var/log/nginx/access.log"]),
        ]
    for _name, cmd in candidates:
        o, _, _ = _run(cmd)
        if o:
            out = o
            break
    if query:
        out = "\n".join(ln for ln in out.splitlines() if query.lower() in ln.lower())
    if not out:
        out = "No nginx logs found. If running in a container, set LOG_FILE to a mounted log path."
    return out


# ── Backup / Restore ────────────────────────────────────────────────────────

def backup_data():
    buf = io.BytesIO()
    base = Path(NGINX_CONF_DIR).resolve()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for p in base.rglob("*"):
            if not p.is_file() or p.suffix in (".so", ".log") or p.stat().st_size > 2 * 1024 * 1024:
                continue
            rel = p.relative_to(base)
            data = p.read_bytes()
            info = tarfile.TarInfo(name=f"nginx-config/{rel}")
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def restore_backup(data, apply_check=True):
    """Apply a backup tarball; validate with nginx -t and roll back on failure."""
    base = Path(NGINX_CONF_DIR).resolve()
    originals = {}   # rel -> previous content, for files that existed
    created = []     # files the restore added (removed again on rollback)
    written = []

    try:
        tf = tarfile.open(fileobj=io.BytesIO(data), mode="r:gz")
    except tarfile.TarError as e:
        raise RuntimeError(f"Invalid backup archive: {e}") from e

    def _rollback():
        failed = []
        for rel, content in originals.items():
            try:
                _write_file((base / rel).resolve(), content)
            except Exception:
                failed.append(rel)
        for target in created:
            try:
                _unlink(target)
            except Exception:
                failed.append(str(target))
        return failed

    try:
        with tf:
            for member in tf.getmembers():
                if not member.isfile():
                    continue
                rel = member.name
                if rel.startswith("nginx-config/"):
                    rel = rel[len("nginx-config/"):]
                rel = rel.lstrip("/")
                if not rel or ".." in rel:
                    continue
                target = (base / rel).resolve()
                if base != target and base not in target.parents:
                    continue
                content = tf.extractfile(member).read().decode("utf-8", errors="replace")
                if rel in originals or target in created:
                    pass
                elif target.exists():
                    originals[rel] = _read_file(target)
                else:
                    created.append(target)
                    target.parent.mkdir(parents=True, exist_ok=True)
                # Private keys and the SSL store stay owner-only.
                secret = target.name.endswith(".key") or target.name.startswith("privkey") \
                    or str(target) == str(Path(SSL_STORE_FILE).resolve())
                _write_file(target, content, mode=0o600 if secret else None)
                written.append(rel)
    except Exception as e:
        failed = _rollback()
        raise RuntimeError(f"Restore failed while writing files ({e}); "
                           + ("rollback incomplete for: " + ", ".join(failed) if failed
                              else "previous config restored.")) from e

    if apply_check:
        check = check_config()
        if not check["valid"]:
            failed = _rollback()
            note = ("rollback incomplete for: " + ", ".join(failed) if failed
                    else "previous config restored and files added by the backup removed.")
            raise RuntimeError(f"Restore failed nginx -t; {note} {check['error'] or check['output']}")

    return {"files": len(written), "added": len(created),
            "check": "skipped" if not apply_check else "ok"}


_applied = []


def _write_restored(target, content):
    _write_file(target, content)
    _applied.append(str(target))


def _applied_count():
    n = len(_applied)
    _applied.clear()
    return n
