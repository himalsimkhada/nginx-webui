<div align="center">

```
                     /$$                                                    /$$                 /$$
                    |__/                                                   | $$                |__/
 /$$$$$$$   /$$$$$$  /$$ /$$$$$$$  /$$   /$$        /$$  /$$  /$$  /$$$$$$ | $$$$$$$  /$$   /$$ /$$
| $$__  $$ /$$__  $$| $$| $$__  $$|  $$ /$$//$$$$$$| $$ | $$ | $$ /$$__  $$| $$__  $$| $$  | $$| $$
| $$  \ $$| $$  \ $$| $$| $$  \ $$ \  $$$$/|______/| $$ | $$ | $$| $$$$$$$$| $$  \ $$| $$  | $$| $$
| $$  | $$| $$  | $$| $$| $$  | $$  >$$  $$        | $$ | $$ | $$| $$_____/| $$  | $$| $$  | $$| $$
| $$  | $$|  $$$$$$$| $$| $$  | $$ /$$/\  $$       |  $$$$$/$$$$/|  $$$$$$$| $$$$$$$/|  $$$$$$/| $$
|__/  |__/ \____  $$|__/|__/  |__/|__/  \__/        \_____/\___/  \_______/|_______/  \______/ |__/
           /$$  \ $$                                                                               
          |  $$$$$$/                                                                               
           \______/                                                                                
```

### The API backend that powers your nginx management dashboard

**A lightweight API service (Flask + the waitress server, nothing else)** for nginx reverse-proxy management — sites, TLS, redirects, config editing, `nginx -t`, reload/restart, logs and backup, exactly like you do from the shell. Zero rebuilding, no database, ~40 MB RAM.

<!-- badges (static, no network lookups) -->
![Python](https://img.shields.io/badge/Python-3.10+-blue?logo=python&logoColor=white)
![nginx](https://img.shields.io/badge/nginx-1.17+-009639?logo=nginx&logoColor=white)
![Stack](https://img.shields.io/badge/Flask-Docker-Vanilla%20JS-green)
![Docker](https://img.shields.io/badge/Docker-24273D?logo=docker&logoColor=white)
![API](https://img.shields.io/badge/API-only-yellow)
![License](https://img.shields.io/badge/license-MIT-orange)
![maintained](https://img.shields.io/badge/maintained-yes-2ea44f)
![PRs](https://img.shields.io/badge/PRs-welcome-2ea44f)

This repo is the **API backend**; it has no web pages of its own. The user
interface lives in the companion facade
[himalsimkhada/webui](https://github.com/himalsimkhada/webui), which logs in to
this service and shows its dashboard in the browser. Point the facade at
`nginx=http://…:8400` and you get the full nginx admin UI.

It manages nginx on the same machine, either directly (bare metal) or from a
Docker container through a tiny host-side control agent.

</div>

---

## Install — one line

Copy-paste this. The installer clones the repo into `~/nginx-webui` (needs
`git`), then asks which deployment you want:

```bash
curl -fsSL https://raw.githubusercontent.com/himalsimkhada/nginx-webui/main/install.sh | bash
```

> Not ready yet? `./install.sh --check` does a safe dry run and reports what the
> installer would detect on your machine without changing anything.

---

> **Upgrading from 1.x:** the shared `WEBUI_PASSWORD` login is gone. This API
> now accepts only its own token (`API_TOKEN`). Re-run `./install.sh`: it
> generates the token and prints it. Then paste the token into this service on
> the webui portal's *Services* page (webui 2.0 or later). The image moved to
> `ghcr.io/himalsimkhada/nginx-webui` (tag `:2`); the new `docker-compose.yml`
> already uses it.

---

## Table of Contents

- [Why nginx-webui?](#why-nginx-webui)
- [Features](#features)
- [Install & quick start](#quick-start)
- [Requirements](#requirements)
- [Deployment options](#deployment-options)
  - [1. Docker + host control agent](#option-1--docker--host-control-agent)
  - [2. Manual (bare-metal)](#option-2--manual-bare-metal)
- [Configuration](#configuration)
- [The `.env` in the UI](#the-env-in-the-ui)
- [Security notes](#security-notes)
- [API reference](#api-reference)
- [Development](#development)
- [Project structure](#project-structure)
- [How it works](#how-it-works)
- [License](#license)

---

## Why nginx-webui?

Managing nginx normally means SSH-ing in, hand-writing `server` blocks that are
easy to get wrong, running `nginx -t`, remembering `nginx -s reload`, and
tailing logs by hand. This project turns those chores into a **clean HTTP API**
(shown as a dashboard by the webui facade) — while **touching nothing** about
how nginx runs underneath.

It deals only with the same config files and the same commands real admins use
(`nginx -t`, `nginx -s reload`, `systemctl restart nginx`). Your nginx stays
yours; the dashboard just makes it pleasant.

---

## Features

The features below are what the API provides; you use them through the
[webui](https://github.com/himalsimkhada/webui) dashboard.

| | |
|---|---|
| **Server status** | Version, running/master PID, workers, config file, plus check / reload / restart. Reports which transport answered (**host agent / http probe / local `/proc`**). |
| **Reverse-proxy wizard** | Create a site in one flat form: application name, domain (`server_name`), upstream (`proxy_pass`), HTTP **and** HTTPS ports, websocket upgrade, max upload size, upstream timeout. |
| **TLS made simple** | Enable TLS and the HTTPS port appears right in the TLS section; pick a saved certificate or type paths manually. Auto-defaults to 443, changeable. Optional `Redirect HTTP → HTTPS`. |
| **Saved SSL store** | Named certificate entries reused across sites — stored as **file paths** or as **pasted PEM content** (written where both host nginx and the container can read them). |
| **Sites** | List, create, read, edit (form **or** raw config), delete, enable/disable (`sites-available` ↔ `sites-enabled`). |
| **Config editor** | Browse/edit any file under `/etc/nginx` (path-traversal safe); the nginx-webui `.env` is editable too. |
| **Validation & control** | `nginx -t`, reload (`nginx -s reload`), restart (`systemctl restart nginx`, refused if `nginx -t` fails) — on the **host** nginx even when the API runs in a container. |
| **Backup & restore** | One-click config tarball; restore validates with `nginx -t` and rolls back on failure. |
| **Log viewer** | Tail nginx error/access logs with line-count control and text filtering. |
| **Access protection** | A per-service API token (`API_TOKEN`) that only the webui portal holds and sends as `Authorization: Bearer`. No human login here: people log in to the portal, which sends the acting user in `X-Webui-User` so this service logs who made each change. |
| **Feather-light** | Flask, served by waitress. No build step, no Node.js, no database — ~40 MB RAM. |

---

## Quick start

Install in one command — when streamed, the installer clones the repo into
`~/nginx-webui` (needs `git`) and runs from there:

```bash
curl -fsSL https://raw.githubusercontent.com/himalsimkhada/nginx-webui/main/install.sh | bash
```

Or clone and run directly:

```bash
git clone https://github.com/himalsimkhada/nginx-webui.git
cd nginx-webui
./install.sh
```

You'll be asked which deployment you want:

```
  1) Docker + host agent   - API container managing nginx on THIS machine (recommended)
  2) Manual                - nginx and the API both installed directly on THIS machine
```

The API ends up on **port 8400**. To get the dashboard, point the
[webui facade](https://github.com/himalsimkhada/webui) at
`nginx=http://<this-host>:8400` and open the facade (default `http://localhost:8080`).

> **Dry run first:** `./install.sh --check` reports what the installer detects
> on your machine (distro, nginx, host agent, Docker, python3) without changing
> a thing.
>
> **Dashboard included:** the installer detects when the companion webui admin
> facade ([himalsimkhada/webui](https://github.com/himalsimkhada/webui)) is not
> running and offers to install it for you — the portal hosts the dashboard UI,
> while this service stays API-only.

---

## Requirements

- Linux with nginx installed (`apt install nginx` / `dnf install nginx`; the
  installer offers to install it), `nginx -t`-clean config
- `python3` on the host: 3.10+ for manual mode; any Python 3 for the host
  agent in Docker mode (standard library only, nothing from pip)
- `sudo` access (for config files and `nginx` control)
- `git` for the one-line install
- Docker is **optional** — needed only for the containerized deployment

Supported distros: Debian/Ubuntu (apt), RHEL/Fedora (dnf), Arch (pacman).

---

## Deployment options

| Option | What runs where | When to pick it |
|---|---|---|
| **1. Docker + host agent** | API in a container, nginx on the host | You keep your existing nginx, the API stays containerized |
| **2. Manual** | Everything on this machine, systemd service | Minimal footprint, single server |

### Option 1 — Docker + host control agent

The API container mounts `/etc/nginx` and `/var/log/nginx` from the host —
config editing, site management and `nginx -t` work straight from it. But a
container lives in another PID namespace and has no `systemctl`, so it **cannot
signal or restart the host nginx master**. For that, a tiny host-side
control agent (`host_agent.py`, standard library only) runs as a systemd
service on the host:

```bash
# ON THE NGINX HOST — one time
sudo cp host_agent.py /usr/local/bin/nginx-webui-host-agent.py
sudo chmod 755 /usr/local/bin/nginx-webui-host-agent.py
sudo cp nginx-webui-host-agent.service /etc/systemd/system/
# token + bind address (docker0, so containers reach it and the LAN doesn't)
printf 'AGENT_TOKEN=%s\nAGENT_BIND=%s\n' "$(openssl rand -hex 32)" \
  "$(ip -4 -o addr show docker0 | awk '{print $4}' | cut -d/ -f1)" | sudo tee /etc/nginx-webui-agent.env
sudo chmod 600 /etc/nginx-webui-agent.env
sudo systemctl daemon-reload
sudo systemctl enable --now nginx-webui-host-agent
```

Every request must send the token in `X-Agent-Token`; put the same value in
`.env` as `NGINX_CTL_TOKEN`. The agent refuses to start on a non-loopback
address without a token, and `restart` runs `nginx -t` first (a broken config
is never restarted into). API (JSON): `GET /status`, `POST /check`,
`POST /reload`, `POST /restart`.

**Easiest:** `./install.sh` and choose 1. It does all of the above (keeping an
existing token on re-runs), writes `.env` for you and starts the container.
Don't copy `.env.example` over the `.env` it wrote.

**By hand**, after setting up the agent:

```bash
cp .env.example .env
# edit .env: set API_TOKEN (openssl rand -hex 32; paste the same value into the
# portal's Services page), NGINX_CTL_URL=http://host.docker.internal:9401 and
# NGINX_CTL_TOKEN=<the AGENT_TOKEN from /etc/nginx-webui-agent.env>
chmod 600 .env
docker compose up -d
```

`NGINX_CTL_URL` makes status, check, reload and restart act on the **host**
nginx. The compose file adds
`extra_hosts: host.docker.internal → host-gateway`; if your Docker lacks
`host-gateway`, put the host's LAN IP in `NGINX_CTL_URL` instead.

#### Rocky / RHEL / Fedora

The installer handles these; if you set things up by hand:

- **Sites folder:** sites live in `sites-available/` and are enabled by a link
  in `sites-enabled/`. RHEL-family nginx only loads `conf.d/*.conf`, so create
  both folders and add `include /etc/nginx/sites-enabled/*;` inside `http { }`
  (the installer adds it after the `conf.d` include, keeps a backup, and puts
  the file back if `nginx -t` fails).
- **SELinux:** the compose file sets `security_opt: label=disable` so the
  container can use the host's `/etc/nginx`. Don't add `:z` to the volume
  instead: it relabels `/etc/nginx` and can lock the host nginx out of it.
- **firewalld:** open the agent port to containers:
  `sudo firewall-cmd --permanent --zone=docker --add-port=9401/tcp && sudo firewall-cmd --reload`.

`./install.sh --check` reports the agent (using its token), SELinux mode and
whether `nginx.conf` loads `sites-enabled/`.

### Option 2 — Manual (bare-metal)

Everything on this one machine, managed as a systemd service. The API listens
on `http://localhost:8400`.

```bash
./install.sh     # choose 2) Manual
```

By hand:

```bash
python3 -m venv venv
./venv/bin/pip install -r requirements.txt
API_TOKEN="$(openssl rand -hex 32)" ./venv/bin/python app.py   # note the token for the portal
```

As a boot-starting service (running as root, no sudo rules needed):

```bash
sudo cp nginx-webui.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now nginx-webui
```

If you prefer to run the service as an unprivileged user, add passwordless rules:

```bash
echo 'youruser ALL=(ALL) NOPASSWD: /usr/sbin/nginx, /usr/bin/systemctl restart nginx' | sudo tee /etc/sudoers.d/nginx-webui
```

---

## Configuration

All container settings live in `.env` (see `.env.example`); bare-metal uses
environment variables or the systemd `EnvironmentFile`:

| Variable | Default | Purpose |
|----------|---------|---------|
| `NGINX_CONF_DIR` | `/etc/nginx` | nginx config directory (files, sites, SSL store) |
| `NGINX_WEBUI_PORT` | `8400` | API listen port |
| `LISTEN_HOST` | `0.0.0.0` | Address the server listens on (`127.0.0.1` = this machine only) |
| `THREADS` | `8` | Worker threads of the waitress server (one process; requests run in parallel) |
| `NGINX_STATUS_URL` | *(empty)* | HTTP probe of a reachable nginx `stub_status` for status-only checks |
| `NGINX_CTL_URL` | *(empty)* | Host control agent URL for status/check/reload/restart of the **host** nginx (containers) |
| `NGINX_CTL_TOKEN` | *(empty)* | Shared token for the host agent (`AGENT_TOKEN` in `/etc/nginx-webui-agent.env`) |
| `NGINX_WEBUI_BIND` | `0.0.0.0` | Address docker-compose publishes the API on: `172.17.0.1` (docker0) if the portal runs in Docker here, `127.0.0.1` if it runs on the host |
| `NGINX_WEBUI_ENV_FILE` | `/etc/nginx-webui.env` | Where the `.env` shown in the UI lives |
| `SSL_STORE_FILE` | `$NGINX_CONF_DIR/webui-ssl-store.json` | Saved certificate store |
| `SSL_CERTS_DIR` | `$NGINX_CONF_DIR/ssl` | Where pasted PEM content is written |
| `LOG_FILE` | *(auto)* | Log file to tail when journalctl isn't available (containers) |
| `NGINX_TIMEOUT` | `10` | Command timeout (s) for nginx operations |
| `API_TOKEN` | *(empty = API refuses requests)* | Bearer token the webui portal sends; at least 32 characters |
| `ALLOW_NO_AUTH` | `false` | Set to `true` to run without a token on purpose (trusted networks only) |
| `MAX_UPLOAD_MB` | `32` | Maximum request size (backups) |

**Status source priority:** `NGINX_CTL_URL` (host agent) → `NGINX_STATUS_URL`
(HTTP probe) → local `/proc` + direct commands (bare-metal).

> **Access protection:** every request except `/healthz` and `/readyz` must
> carry `Authorization: Bearer <API_TOKEN>`. The installer generates the token
> (and keeps it on re-runs) and prints it; paste it into this service's entry on
> the webui portal's Services page. If `API_TOKEN` is empty or shorter than 32
> characters, the API returns 503 for everything until you fix it (or set
> `ALLOW_NO_AUTH=true` on purpose, with no token).

---

## The `.env` in the UI

The file holding `NGINX_STATUS_URL` / `NGINX_CTL_URL` / etc. shows up as
**`.env`** in the dashboard's Config Files editor (in webui), so you can see and change it
without SSH. Bare metal: `/etc/nginx-webui.env` (the systemd `EnvironmentFile`).
Docker: `./.env` next to `docker-compose.yml` is mounted there. Edits apply
after restarting the service or `docker compose up -d`.

---

## Security notes

- **Firewall the API port.** By default port 8400 is published on every
  interface. Allow only the machine running the webui facade, or set
  `NGINX_WEBUI_BIND` to `127.0.0.1` / `172.17.0.1` when the facade runs on this
  host. Anyone who gets in can rewrite every nginx site.
- Authentication is a per-service bearer token (`API_TOKEN`, 32+ characters, compared in constant time). Only the webui portal holds it; there is no password login, no session and no user database here. A leaked token unlocks only this service: rotate it by changing `API_TOKEN` and the portal's entry.
- The token travels in a header over plain HTTP. When the portal is on another machine, put TLS in front of port 8400 or keep the traffic on a private network.
- No command runs through a shell. New site and certificate names are limited to letters, digits, `.`, `-` and `_`; form fields that become nginx directives (domain, upstream, cert/key paths, upload size, timeout) are validated so they can't add or break directives.
- Pasted private keys are written only to `ssl/<name>/privkey.pem` with mode 600, are never stored in the certificate store JSON (mode 600 too), and are never returned by the API. Stores from older releases are cleaned up at startup.
- Config file access is path-traversal safe and confined to `NGINX_CONF_DIR` (the `.env` being the single deliberate exception).
- The host control agent requires a shared token on every request, listens on the docker0 address by default, and exposes an intentionally tiny API. `restart` (agent or local) runs `nginx -t` first and refuses if it fails.
- In the webui dashboard, `nginx.conf` opens read-only and needs an explicit Edit click to change.
- Restore writes go through the same validation gate nginx itself uses (`nginx -t`); on failure, overwritten files are put back and files the backup added are removed.
- Served by **waitress** (a production WSGI server), not Flask's development server. Changes run one at a time (a second save waits for the first, up to 60 s) so two edits can't overwrite each other; reads run in parallel.
- No build step, no runtime downloads, no telemetry, no analytics.

---

## API reference

Every endpoint except `/healthz` and `/readyz` requires `Authorization: Bearer <API_TOKEN>`:

```bash
curl -H "Authorization: Bearer $API_TOKEN" http://127.0.0.1:8400/api/v1/status
```

The API is versioned: the endpoints below are served under `/api/v1/...`
(for example `/api/v1/status`). The unversioned `/api/...` paths are an alias
of v1, kept for existing scripts. `GET /api/v1/info` reports the service's
version, API version and capabilities.

| Method | Endpoint | Description |
|--------|----------|-------------|
| GET | `/api/system` | Service identity |
| GET | `/api/info` | Service type, version, API version and capabilities (the portal checks it; also verifies the token) |
| GET | `/api/status` | Version, pid, workers, config file |
| GET · POST | `/api/check` | `nginx -t` validation |
| GET · POST | `/api/control/check` | Alias of `/api/check` (same pattern as reload/restart) |
| POST | `/api/control/reload` | `nginx -s reload` (host agent or local) |
| POST | `/api/control/restart` | `systemctl restart nginx` (host agent or local) |
| GET | `/api/config/files` | Editable files |
| GET · PUT | `/api/config/file/<path>` | Read / write a config file |
| GET | `/api/sites` | Site list (enabled + available) |
| GET · PUT · DELETE | `/api/site/<name>` | Site CRUD |
| POST | `/api/site` | Create reverse-proxy site |
| POST | `/api/site/<name>/toggle` | Enable / disable site |
| GET | `/api/ssl` | List saved certificates |
| POST | `/api/ssl` | Add a certificate (paths or PEM) |
| PUT · DELETE | `/api/ssl/<name>` | Update / delete a certificate |
| GET | `/api/logs?lines=&query=` | Error/Access log tail |
| GET | `/api/backup` | Config tarball (base64) |
| POST | `/api/restore` | Apply + `nginx -t` + rollback |
| GET | `/healthz` `/readyz` | Probes (open) |
| GET | `/metrics` | Prometheus metrics (auth-gated) |
| GET | `/api/metrics/portal` | Gauges as JSON |

---

## Development

```bash
python3 -m venv venv && source venv/bin/activate
pip install -r requirements-dev.txt   # app dependencies + pytest + ruff

pytest                      # full suite, no nginx required (binary faked)
ruff check .                # lint (CI fails on findings)
shellcheck -S warning install.sh tests/integration/*.sh
tests/integration/run.sh  # build the image, run it with real nginx, drive the API (needs Docker)
```

The suite covers status + status-source priority, config editing (`nginx.conf`,
sites, `.env`), reverse-proxy site create/edit with separate HTTP/HTTPS ports,
SSL store with both file-path and pasted-PEM modes, backup/restore, the control
agent path, token auth, and the API.

**CI** (GitHub Actions, every push and PR) runs ruff and shellcheck, the test
suite on Python 3.10, 3.12 and 3.13, and the integration test.

**Dependencies** are pinned in `requirements.txt`, generated from
`requirements.in` (`uv pip compile --python-version 3.10 requirements.in -o requirements.txt`).
Dependabot opens weekly update PRs for Python packages, GitHub Actions and the
Docker base image.

### Releasing

1. Set `VERSION` in `app.py` (e.g. `2.1.0`) and commit.
2. Tag and push: `git tag -a v2.1.0 -m v2.1.0 && git push origin v2.1.0`.

The *Release* workflow checks that the tag matches `VERSION`, runs CI, builds
the image for `linux/amd64` and `linux/arm64`, pushes it to
`ghcr.io/himalsimkhada/nginx-webui` as `2.1.0`, `2.1`, `2` and `latest`, and
creates the GitHub release with generated notes. A tag like `v2.1.0-rc.1`
publishes only that tag and marks the release as a pre-release.
---

## Project structure

```
nginx-webui/
├── app.py                  # Flask backend — JSON API only
├── nginx_manager.py        # status, control, sites, SSL store, config, backup
├── host_agent.py           # host-side nginx control agent (stdlib only)
├── metrics.py              # /metrics, /healthz, /readyz (prometheus text)
├── tests/                  # pytest suite
├── requirements.txt        # flask
├── Dockerfile              # Container image
├── docker-compose.yml      # API container + host mounts + host.docker.internal
├── install.sh              # bootstrapping one-shot installer (--check safe)
├── nginx-webui.service     # Systemd unit (bare-metal)
├── nginx-webui-host-agent.service  # Systemd unit for the host control agent
└── .env.example            # Container configuration template
```

> The web frontend lives in the companion repo
> [himalsimkhada/webui](https://github.com/himalsimkhada/webui) — the admin
> facade that talks to nginx-webui (and BIND) over HTTP.

---

## How it works

The backend drives nginx through the exact same tools an admin does:

- **Control** — `nginx -t`, `nginx -s reload`, `systemctl restart nginx`;
  delegated to the **host control agent** when running in a container
  (PID namespaces block direct signals).
- **Status** — host agent `/status`, an HTTP `stub_status` probe, or local
  `/proc` + `nginx -v` / `nginx -T` on bare metal; the dashboard shows which.
- **Config files** — reads/writes `nginx.conf`, `conf.d/`, `snippets/`,
  `sites-available/` under `/etc/nginx` (or your `NGINX_CONF_DIR`).
- **Sites** — generated server blocks include TLS (`server_name`, `listen 443 ssl`,
  cert/key), optional HTTP→HTTPS redirect, websocket `Upgrade` headers, and
  `client_max_body_size` / `proxy_read_timeout`.
- **Validation** — saving a file does not run `nginx -t` on its own. Run
  *Check* before *Reload*: reload keeps the old config if the new one is
  broken, and restart refuses to run when `nginx -t` fails. Restore always
  validates and rolls back.
- **Logs** — mounted log files (containers) or journalctl (bare metal).

Transport is chosen from the environment: as a systemd service it acts directly
on the host nginx; inside a container it talks to the host through
`NGINX_CTL_URL`. No database. No magic.

---

<div align="center">

**Poke around, file an issue, open a PR — feedback welcome.**

</div>

## License

MIT