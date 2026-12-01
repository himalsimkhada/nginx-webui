#!/usr/bin/env python3
"""Host-side nginx control agent for nginx-webui.

nginx-webui running in a container edits the host's /etc/nginx (mounted), but
it cannot signal or restart the host nginx master itself. Run this agent ON
THE HOST and point nginx-webui at it via NGINX_CTL_URL — then status, `nginx -t`,
reload and restart all act on the *host* nginx.

Every request must carry the shared token in the X-Agent-Token header
(AGENT_TOKEN in the environment, NGINX_CTL_TOKEN on the nginx-webui side).
Without a token the agent only starts on a loopback address.

Run as root, or give the service account passwordless sudo for nginx and
systemctl (see README). Example:

  sudo AGENT_TOKEN=... python3 host_agent.py --bind 172.17.0.1 --port 9401

API (JSON):
  GET  /status    host nginx version / running / pid / workers / config
  POST /check     nginx -t
  POST /reload    nginx -s reload
  POST /restart   nginx -t, then systemctl restart nginx (refused if the test fails)
"""
import hmac
import ipaddress
import json
import os
import re
import subprocess
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

TIMEOUT = 30
NGINX_PIDFILE = "/run/nginx.pid"
TOKEN_HEADER = "X-Agent-Token"
AGENT_TOKEN = os.environ.get("AGENT_TOKEN", "").strip()


def _run(argv, timeout=TIMEOUT):
    """Run a fixed command (argument list, never a shell)."""
    try:
        r = subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
        return r.stdout.strip(), r.stderr.strip(), r.returncode
    except subprocess.TimeoutExpired:
        return "", "command timed out", 124
    except FileNotFoundError:
        return "", f"command not found: {argv[0]}", 127


def _sudo(argv):
    return argv if os.geteuid() == 0 else ["sudo", "-n"] + argv


def _status():
    out, err, _ = _run(["nginx", "-v"])
    version = (err or out).strip().replace("nginx version:", "").replace("nginx/", "", 1).strip()

    master_pid = ""
    if os.path.exists(NGINX_PIDFILE):
        try:
            master_pid = open(NGINX_PIDFILE).read().strip()
        except OSError:
            pass
    running = bool(master_pid and os.path.exists(f"/proc/{master_pid}"))

    workers = 0
    try:
        workers = int(_run(["pgrep", "-fc", "nginx: worker"])[0] or 0)
    except ValueError:
        workers = 0

    config = ""
    out, _, _ = _run(_sudo(["nginx", "-T"]))
    m = re.search(r"configuration file: (\S+)", out)
    if m:
        config = m.group(1)

    return {
        "version": version or "(unknown)",
        "running": running,
        "master_pid": master_pid,
        "workers": workers,
        "config_file": config or "/etc/nginx/nginx.conf",
        "conf_dir": "/etc/nginx",
        "status_source": "agent",
    }


def _check():
    return _run(_sudo(["nginx", "-t"]))


def _action(action):
    if action == "check":
        out, err, rc = _check()
    elif action == "reload":
        out, err, rc = _run(_sudo(["nginx", "-s", "reload"]))
    elif action == "restart":
        # A restart with a broken config stops nginx and leaves every site
        # down; a failed test keeps the running master (old config) alive.
        out, err, rc = _check()
        if rc != 0:
            return {"ok": False, "valid": False, "output": out,
                    "error": "nginx -t failed; not restarting (nginx keeps running with "
                             "the previous config):\n" + (err or out)}
        out, err, rc = _run(_sudo(["systemctl", "restart", "nginx"]))
    else:
        return None
    return {"ok": rc == 0, "output": out, "error": err, "valid": rc == 0}


def _authorized(headers):
    if not AGENT_TOKEN:
        return True  # only possible on a loopback bind (enforced in main)
    sent = headers.get(TOKEN_HEADER, "")
    return hmac.compare_digest(sent.encode(), AGENT_TOKEN.encode())


class Handler(BaseHTTPRequestHandler):
    def _json(self, obj, code=200):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _deny_unless_authorized(self):
        if _authorized(self.headers):
            return False
        self._json({"ok": False, "error": "unauthorized"}, 401)
        return True

    def do_GET(self):
        if self._deny_unless_authorized():
            return
        if urlparse(self.path).path == "/status":
            self._json(_status())
        else:
            self._json({"ok": False, "error": "not found"}, 404)

    def do_POST(self):
        if self._deny_unless_authorized():
            return
        action = urlparse(self.path).path.strip("/")
        result = _action(action)
        if result is None:
            self._json({"ok": False, "error": f"unknown action '{action}'"}, 404)
            return
        self._json(result)

    def log_message(self, fmt, *args):
        sys.stderr.write("%s - - [%s] %s\n" % (self.address_string(), self.log_date_time_string(), fmt % args))


def _is_loopback(host):
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return host == "localhost"


def main():
    bind, port = "127.0.0.1", 9401
    args = sys.argv[1:]
    if "--bind" in args:
        bind = args[args.index("--bind") + 1] or "127.0.0.1"
    if "--port" in args:
        port = int(args[args.index("--port") + 1])
    if not AGENT_TOKEN and not _is_loopback(bind):
        sys.stderr.write(
            f"Refusing to listen on {bind} without AGENT_TOKEN: anyone who can reach "
            "this port could restart nginx. Set AGENT_TOKEN (see README) or bind 127.0.0.1.\n")
        sys.exit(2)
    print(f"nginx host control agent on http://{bind}:{port} (pid {os.getpid()}, "
          f"token {'required' if AGENT_TOKEN else 'NOT set, loopback only'})", flush=True)
    ThreadingHTTPServer((bind, port), Handler).serve_forever()


if __name__ == "__main__":
    main()
