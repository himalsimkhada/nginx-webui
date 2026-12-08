#!/usr/bin/env bash
#
# nginx-webui — interactive installer.
#
# Offers two deployment modes:
#   1. Docker + host control agent : API container managing nginx installed
#      on this machine (status/check/reload/restart via the host agent)
#   2. Manual (all on host)        : nginx and the API installed directly
#      on this machine (systemd + venv)
#
# Usage:  sudo ./install.sh   (or: ./install.sh --check | --help)
# One-liner:  curl -fsSL https://raw.githubusercontent.com/himalsimkhada/nginx-webui/main/install.sh | bash
# Headless:   NGINX_MODE=1 TARGET_DIR=~/nginx-webui curl -fsSL ... | bash
#             (API_TOKEN=... reuses a token you already have; default: generate one)

set -euo pipefail

REPO_URL="https://github.com/himalsimkhada/nginx-webui.git"
WEBUI_REPO_URL="https://github.com/himalsimkhada/webui.git"
WEBUI_PORT="${WEBUI_PORT:-8080}"

DIR="$(cd "$(dirname "$0")" && pwd)"
cd "$DIR"

# ── Output helpers ───────────────────────────────────────────────────────

if [ -t 1 ]; then
  C_RESET=$'\e[0m'; C_GREEN=$'\e[32m'; C_YELLOW=$'\e[33m'; C_RED=$'\e[31m'; C_BOLD=$'\e[1m'
else
  C_RESET=""; C_GREEN=""; C_YELLOW=""; C_RED=""; C_BOLD=""
fi

info()  { printf '%s\n' "${C_BOLD}==>${C_RESET} $*"; }
ok()    { printf '%s\n' "${C_GREEN}    $*${C_RESET}"; }
warn()  { printf '%s\n' "${C_YELLOW}!!  $*${C_RESET}"; }
die()   { printf '%s\n' "${C_RED}FATAL:$*${C_RESET}" >&2; exit 1; }

has_cmd() { command -v "$1" >/dev/null 2>&1; }

# ── Input helpers ────────────────────────────────────────────────────────
# Under `curl ... | bash` stdin is the script stream, and a nested run
# inherits that consumed stream, so bare `read` gets EOF instantly. Read from
# the controlling terminal when one exists; headless runs use env vars.

have_tty() { ( exec </dev/tty ) 2>/dev/null; }

read_input() {
  local var="$1" prompt="${2:-}"
  local envval=""
  case "$var" in
    target) envval="${TARGET_DIR:-}";;
    choice) envval="${NGINX_MODE:-}";;
    ans)    envval="${NGINX_YES:-}";;
  esac
  if [ -n "$envval" ]; then
    printf -v "$var" '%s' "$envval"
    return 0
  fi
  if have_tty; then
    # shellcheck disable=SC2229  # reads into the variable named by $var
    read -r -p "$prompt" "$var" < /dev/tty
  else
    die "No terminal available and \$$var was not set (${prompt%:}). Re-run from a terminal or set the env var."
  fi
}

# ── Self-bootstrap ────────────────────────────────────────────────────────
# Support one-liner installs (curl ... | bash): when the script is streamed
# there is no repo checkout in $DIR, so fetch the repository first and then
# re-run this installer from inside it (finishes with the user's chosen mode).

if [ ! -f "$DIR/app.py" ] || [ ! -f "$DIR/docker-compose.yml" ]; then
  echo "==> One-liner install: no repo checkout in \"$DIR\"."
  has_cmd git || die "git is required for the one-liner install (curl | bash)."
  has_cmd curl || has_cmd wget || warn "Neither curl nor wget found; check the URL you piped."

  default_target="$HOME/nginx-webui"
  target=""
  read_input target "Install the project into [$default_target]: " || true
  target="${target:-$default_target}"

  mkdir -p "$(dirname "$target")"
  if [ -d "$target" ] && [ -f "$target/app.py" ]; then
    info "Updating existing checkout at $target"
    (cd "$target" && git pull --ff-only) >/dev/null 2>&1 || true
  else
    info "Cloning $REPO_URL into $target"
    git clone --quiet --depth 1 "$REPO_URL" "$target"
  fi
  cd "$target"
  exec bash "$target/install.sh" "$@"
fi

# ── System detection ─────────────────────────────────────────────────────

OS_ID="unknown"
OS_NAME="unknown"
if [ -r /etc/os-release ]; then
  # shellcheck disable=SC1091
  . /etc/os-release
  OS_ID="${ID:-unknown}"
  OS_NAME="${NAME:-$OS_ID}"
fi

is_deb() { case "$OS_ID" in debian|ubuntu|linuxmint|pop|elementary|kali|raspbian) return 0;; *) return 1;; esac; }
is_rpm() { case "$OS_ID" in rhel|fedora|centos|almalinux|rocky|ol|amazon) return 0;; *) return 1;; esac; }
is_arch() { case "$OS_ID" in arch|manjaro|endeavouros) return 0;; *) return 1;; esac; }

pkg_install() {
  if is_deb; then
    sudo apt-get update -qq
    sudo apt-get install -y -qq "$@"
  elif is_rpm; then
    if command -v dnf >/dev/null 2>&1; then sudo dnf install -y "$@"
    else sudo yum install -y "$@"; fi
  elif is_arch; then
    sudo pacman -S --noconfirm --needed "$@"
  else
    die "Unsupported distro ($OS_NAME). Please install dependencies manually."
  fi
}

# ── Generic helpers ──────────────────────────────────────────────────────

random_secret() {
  if has_cmd openssl; then
    openssl rand -hex 32
  else
    od -An -N32 -tx1 /dev/urandom | tr -d ' \n'
  fi
}

env_value() {
  # Prints KEY's value from an env file (empty when missing or unreadable).
  local file="$1" key="$2"
  sudo test -f "$file" 2>/dev/null || return 0
  sudo sed -n "s/^${key}=//p" "$file" | tail -n1
}

ensure_api_token() {
  # The webui portal authenticates to this API with a bearer token. Keep the
  # token across re-runs so the portal keeps working; otherwise take
  # API_TOKEN from the environment, or generate one.
  local existing="$1"
  if [ -n "${API_TOKEN:-}" ]; then
    [ "${#API_TOKEN}" -ge 32 ] || die "API_TOKEN must be at least 32 characters (openssl rand -hex 32)."
    ok "Using API_TOKEN from the environment"
  elif [ -n "$existing" ] && [ "${#existing}" -ge 32 ]; then
    API_TOKEN="$existing"
    ok "Keeping the existing API token"
  else
    API_TOKEN="$(random_secret)"
    ok "Generated a new API token"
  fi
}

show_token() {
  local url="$1"
  echo ""
  info "Connect this API to the webui portal (Services page -> Add service):"
  echo "    Type : nginx"
  echo "    URL  : $url"
  echo "    Token: $API_TOKEN"
  echo ""
  warn "Keep the token secret: it gives full control of nginx on this machine."
}

write_env_file() {
  # Writes .env from an array of KEY=VALUE lines passed on stdin.
  local envpath="$DIR/.env"
  info "Writing $envpath"
  cat > "$envpath"
  chmod 600 "$envpath" 2>/dev/null || true
}

# ── webui admin facade (companion dashboard) ────────────────────────────

webui_detected() {
  # True when the webui admin facade is already answering on the expected port.
  if has_cmd curl && curl -fsS --max-time 3 "http://127.0.0.1:${WEBUI_PORT}/healthz" >/dev/null 2>&1; then
    return 0
  fi
  if has_cmd docker && docker ps --format '{{.Names}}' 2>/dev/null | grep -q '^webui-admin$'; then
    return 0
  fi
  return 1
}

offer_webui_portal() {
  # The dashboard UI lives in the companion webui facade. If it is not running,
  # offer to install it now.
  local tgt="$HOME/webui"
  if webui_detected; then
    ok "webui admin dashboard already running on http://127.0.0.1:${WEBUI_PORT}"
    return
  fi

  if [ -d "$tgt" ] && [ -f "$tgt/install.sh" ]; then
    warn "The webui admin dashboard is NOT running but a checkout exists at $tgt (port $WEBUI_PORT)."
  else
    warn "The webui admin dashboard (himalsimkhada/webui) was not detected on http://127.0.0.1:${WEBUI_PORT}."
  fi
  info "The nginx dashboard is hosted by the webui facade; without it you only get the API."
  read_input ans "    Install the webui admin dashboard now? [Y/n] "
  if [ "${ans:-y}" = "n" ] || [ "${ans:-y}" = "N" ]; then
    warn "Install it later with:  curl -fsSL https://raw.githubusercontent.com/himalsimkhada/webui/main/install.sh | bash"
    return
  fi

  has_cmd git || die "git is required to clone the webui dashboard."
  mkdir -p "$HOME"
  if [ ! -f "$tgt/install.sh" ]; then
    info "Cloning $WEBUI_REPO_URL into $tgt"
    git clone --quiet --depth 1 "$WEBUI_REPO_URL" "$tgt"
  fi
  info "Running the webui dashboard installer (choose Docker or Manual mode)"
  # Hand the token over so the portal is connected to this API from the start.
  PORTAL_TOKEN_NGINX="$API_TOKEN" bash "$tgt/install.sh"
  ok "webui admin dashboard installed. Open http://localhost:${WEBUI_PORT}"
}

# ── nginx + host control agent ───────────────────────────────────────────

nginx_packages() {
  if is_deb; then echo "nginx"
  elif is_rpm; then echo "nginx"
  elif is_arch; then echo "nginx"
  fi
}

ensure_host_nginx() {
  # The managed nginx must live on this machine (the docker container edits
  # the mounted /etc/nginx, and the agent signals its master).
  local ngconf="/etc/nginx/nginx.conf"
  if ! has_cmd nginx; then
    warn "nginx is not installed."
    read_input ans "    Install nginx now? [y/N] "
    if [ "${ans:-n}" != "y" ] && [ "${ans:-n}" != "Y" ]; then
      die "nginx is required. Re-run after installing nginx."
    fi
    # shellcheck disable=SC2046
    pkg_install $(nginx_packages)
  fi
  has_cmd nginx || die "nginx is required"
  if [ ! -f "$ngconf" ]; then
    die "Expected nginx config at $ngconf but it is missing."
  fi
  ok "nginx present ($ngconf)"
  ensure_sites_layout "$ngconf"
  if ! sudo test -f /run/nginx.pid; then
    info "Starting nginx"
    sudo systemctl enable --now nginx >/dev/null 2>&1 || warn "Could not start nginx; check: sudo systemctl status nginx"
  fi
}

ensure_sites_layout() {
  # nginx-webui keeps sites in sites-available/ and enables them by linking
  # into sites-enabled/ (the Debian layout). RHEL-family nginx only loads
  # conf.d/*.conf, so create the folders and include sites-enabled/.
  local ngconf="$1" d
  d="$(dirname "$ngconf")"
  sudo mkdir -p "$d/sites-available" "$d/sites-enabled"
  if sudo grep -Eq '^[^#]*include[[:space:]]+[^;]*sites-enabled' "$ngconf"; then
    ok "nginx.conf includes sites-enabled/"
    return
  fi
  warn "nginx.conf does not load $d/sites-enabled/, so sites created in the UI would be ignored."
  read_input ans "    Add 'include $d/sites-enabled/*;' to nginx.conf (a backup is kept)? [Y/n] "
  if [ "${ans:-y}" = "n" ] || [ "${ans:-y}" = "N" ]; then
    warn "Skipped. Add the include inside the http { } block yourself."
    return
  fi
  local bak
  bak="$ngconf.bak.$(date +%Y%m%d%H%M%S)"
  sudo cp -p "$ngconf" "$bak"
  # Put it right after the conf.d include (inside http {}); if there is none,
  # right after the line that opens the http block.
  if sudo grep -Eq '^[^#]*include[[:space:]]+[^;]*conf\.d/\*\.conf;' "$ngconf"; then
    sudo awk -v inc="    include $d/sites-enabled/*;" '
      { print }
      !done && /^[^#]*include[[:space:]]+[^;]*conf\.d\/\*\.conf;/ { print inc; done=1 }
    ' "$bak" | sudo tee "$ngconf" >/dev/null
  elif sudo grep -Eq '^[[:space:]]*http[[:space:]]*\{' "$ngconf"; then
    sudo awk -v inc="    include $d/sites-enabled/*;" '
      { print }
      !done && /^[[:space:]]*http[[:space:]]*\{/ { print inc; done=1 }
    ' "$bak" | sudo tee "$ngconf" >/dev/null
  else
    warn "Could not find the http { } block in $ngconf; add the include yourself."
    return
  fi
  if sudo nginx -t >/dev/null 2>&1; then
    ok "Added the sites-enabled include (backup: $bak)"
    sudo systemctl reload nginx >/dev/null 2>&1 || true
  else
    sudo cp -p "$bak" "$ngconf"
    warn "nginx -t failed after adding the include, so nginx.conf was put back. Add it yourself."
  fi
}

open_agent_firewall() {
  # firewalld (Rocky/RHEL/Fedora) can drop container -> host traffic to the
  # agent port. Docker puts its bridges in the "docker" zone.
  has_cmd firewall-cmd || return 0
  sudo firewall-cmd --state >/dev/null 2>&1 || return 0
  if sudo firewall-cmd --get-zones 2>/dev/null | grep -qw docker; then
    if ! sudo firewall-cmd --zone=docker --query-port=9401/tcp >/dev/null 2>&1; then
      sudo firewall-cmd --permanent --zone=docker --add-port=9401/tcp >/dev/null &&
        sudo firewall-cmd --reload >/dev/null &&
        ok "firewalld: opened 9401/tcp to containers (docker zone)"
    fi
  else
    warn "firewalld is active but has no 'docker' zone; if the container can't reach the agent, run:"
    warn "  sudo firewall-cmd --permanent --zone=trusted --add-interface=docker0 && sudo firewall-cmd --reload"
  fi
}

check_container_reaches_agent() {
  # Any HTTP answer (even 401) proves the network path is open.
  for _ in 1 2 3 4 5; do
    if docker exec nginx-webui python -c "import urllib.request,urllib.error
try: urllib.request.urlopen('http://host.docker.internal:9401/status', timeout=3)
except urllib.error.HTTPError: pass" >/dev/null 2>&1; then
      ok "Container reaches the host agent"
      return
    fi
    sleep 2
  done
  warn "The container can't reach the host agent on host.docker.internal:9401."
  warn "Check the firewall (firewalld/ufw) and: sudo systemctl status nginx-webui-host-agent"
}

AGENT_ENV=/etc/nginx-webui-agent.env

ensure_host_agent() {
  info "Installing the host control agent so the container can manage"
  info "the HOST nginx (PID namespaces block direct signals; see README)."
  # Shared token: required on every agent request. Keep an existing one so
  # re-running the installer doesn't break a running container.
  AGENT_TOKEN=""
  if sudo test -f "$AGENT_ENV"; then
    AGENT_TOKEN="$(sudo sed -n 's/^AGENT_TOKEN=//p' "$AGENT_ENV" | tail -n1)"
  fi
  [ -n "$AGENT_TOKEN" ] || AGENT_TOKEN="$(random_secret)"
  # Listen on the docker0 address: containers reach it as host.docker.internal,
  # the LAN does not. Fall back to all interfaces (the token still applies).
  AGENT_BIND="$(ip -4 -o addr show docker0 2>/dev/null | awk '{print $4}' | cut -d/ -f1 | head -n1)"
  [ -n "$AGENT_BIND" ] || { AGENT_BIND="0.0.0.0"; warn "docker0 not found; the agent will listen on all interfaces (token required)."; }
  printf 'AGENT_TOKEN=%s\nAGENT_BIND=%s\n' "$AGENT_TOKEN" "$AGENT_BIND" | sudo tee "$AGENT_ENV" >/dev/null
  sudo chmod 600 "$AGENT_ENV"

  sudo cp "$DIR/host_agent.py" /usr/local/bin/nginx-webui-host-agent.py
  sudo chmod 755 /usr/local/bin/nginx-webui-host-agent.py
  sudo cp "$DIR/nginx-webui-host-agent.service" /etc/systemd/system/
  sudo systemctl daemon-reload
  sudo systemctl enable nginx-webui-host-agent >/dev/null 2>&1
  sudo systemctl restart nginx-webui-host-agent >/dev/null 2>&1
  open_agent_firewall
  sleep 1
  if curl -fsS -H "X-Agent-Token: $AGENT_TOKEN" "http://$( [ "$AGENT_BIND" = 0.0.0.0 ] && echo 127.0.0.1 || echo "$AGENT_BIND"):9401/status" >/dev/null 2>&1; then
    ok "Host control agent active on $AGENT_BIND:9401 (token required)"
  else
    warn "Agent installed but not answering yet. Check: sudo systemctl status nginx-webui-host-agent"
  fi
}

ensure_docker() {
  if ! has_cmd docker || ! docker compose version >/dev/null 2>&1; then
    warn "Docker with the compose plugin is required but not installed."
    read_input ans "    Install Docker now? [y/N] "
    if [ "${ans:-n}" != "y" ] && [ "${ans:-n}" != "Y" ]; then
      die "Docker is required for this mode. Re-run after installing Docker."
    fi
    info "Installing Docker"
    if is_deb; then
      sudo apt-get update -qq
      sudo apt-get install -y -qq docker.io docker-compose-v2
    elif is_rpm; then
      sudo dnf install -y moby-engine docker-compose-plugin 2>/dev/null \
        || sudo dnf install -y moby-engine || \
        warn "Could not auto-install Docker. Install it manually and re-run."
    elif is_arch; then
      sudo pacman -S --noconfirm --needed docker docker-compose 2>/dev/null \
        || sudo pacman -S --noconfirm --needed docker
    else
      die "Unsupported distro for automatic Docker install. Install Docker manually."
    fi
  fi

  if ! docker compose version >/dev/null 2>&1; then
    die "Docker compose plugin is missing. Install docker-compose and re-run."
  fi
  if ! docker info >/dev/null 2>&1; then
    warn "Docker daemon is not reachable. Starting the docker service..."
    sudo systemctl enable --now docker >/dev/null 2>&1 || true
    sleep 2
  fi
  docker info >/dev/null 2>&1 \
    || die "Docker daemon is not reachable. Start it (sudo systemctl start docker) and re-run."
  ok "Docker + compose plugin available and the daemon is running"
}

ensure_python_tools() {
  if is_deb; then
    pkg_install python3 python3-venv
  elif is_rpm; then
    pkg_install python3 python3-pip
  elif is_arch; then
    pkg_install python python-virtualenv
  fi
  has_cmd python3 || die "python3 is required"
}

# ── Mode 1: Docker + host control agent ──────────────────────────────────

mode_docker() {
  info "Mode 1: Docker + host control agent (API container, host nginx)"
  ensure_docker
  ensure_host_nginx
  ensure_host_agent

  ensure_api_token "$(env_value "$DIR/.env" API_TOKEN)"
  write_env_file <<EOF
# Bearer token the webui portal sends; paste it into the portal's Services page.
API_TOKEN=$API_TOKEN
NGINX_WEBUI_PORT=8400
NGINX_CONF_DIR=/etc/nginx
SERVICE_NAME=nginx-webui
LOG_FILE=
# Status/control are provided by the host control agent (installed above).
NGINX_STATUS_URL=
NGINX_CTL_URL=http://host.docker.internal:9401
NGINX_CTL_TOKEN=$AGENT_TOKEN
EOF

  info "Starting the API container (pulls the image on first run)"
  docker compose up -d
  check_container_reaches_agent
  ok "Deployed: API on http://localhost:8400 (no web pages; open it through the webui dashboard)"
  ok "The dashboard manages the HOST nginx (/etc/nginx mounted, agent on :9401)."
  show_token "http://host.docker.internal:8400 (portal in Docker on this host) or http://<this-host>:8400"

  offer_webui_portal
}

# ── Mode 2: Manual (all on host) ─────────────────────────────────────────

mode_manual() {
  info "Mode 2: Manual install (nginx + API on this machine)"
  ensure_host_nginx
  ensure_python_tools

  info "Setting up Python venv"
  python3 -m venv "$DIR/venv"
  "$DIR/venv/bin/pip" install -q -r "$DIR/requirements.txt"
  ok "Dependencies installed"

  local envout="/etc/nginx-webui.env"
  ensure_api_token "$(env_value "$envout" API_TOKEN)"
  info "Writing the API token to $envout"
  sudo tee "$envout" >/dev/null <<EOF
API_TOKEN=$API_TOKEN
EOF
  sudo chmod 600 "$envout"

  info "Installing systemd service"
  {
    echo "[Unit]"
    echo "Description=nginx-webui backend (API-only)"
    echo "After=network-online.target nginx.service"
    echo "Wants=network-online.target"
    echo "Wants=nginx.service"
    echo ""
    echo "[Service]"
    echo "Type=simple"
    echo "User=root"
    echo "WorkingDirectory=$DIR"
    echo "ExecStart=$DIR/venv/bin/python app.py"
    echo "EnvironmentFile=-/etc/nginx-webui.env"
    echo "Restart=on-failure"
    echo "RestartSec=3"
    echo ""
    echo "[Install]"
    echo "WantedBy=multi-user.target"
  } | sudo tee /etc/systemd/system/nginx-webui.service >/dev/null

  sudo systemctl daemon-reload
  sudo systemctl enable nginx-webui
  sudo systemctl restart nginx-webui
  ok "Deployed: API on http://localhost:8400 (no web pages; open it through the webui dashboard)"
  ok "Manage with: sudo systemctl status nginx-webui"
  show_token "http://127.0.0.1:8400 (portal on this host) or http://<this-host>:8400"

  offer_webui_portal
}

# ── Main menu / flags ────────────────────────────────────────────────────

show_menu() {
  echo ""
  echo "Select how you want to run the nginx-webui API:"
  echo ""
  echo "  1) Docker + host agent   - API container managing nginx on THIS machine (recommended)"
  echo "  2) Manual                - nginx and the API both installed directly on THIS machine"
  echo ""
  choice=""
  while :; do
    read_input choice "Enter your choice [1-2]: "
    case "$choice" in
      1) mode_docker; return;;
      2) mode_manual; return;;
      *) warn "Please choose 1 or 2.";;
    esac
  done
}

do_check() {
  echo "── System check ─────────────────────────────"
  echo "Distro        : $OS_NAME ($OS_ID)"
  echo "Package tool  : $(is_deb && echo 'apt' || (is_rpm && echo 'rpm/dnf' || (is_arch && echo 'pacman' || echo 'unknown')))"
  echo "nginx conf    : /etc/nginx/nginx.conf"
  echo ""
  if has_cmd nginx; then
    echo "nginx         : installed ($(nginx -v 2>&1 | sed 's/^nginx version: //'))"
  else
    echo "nginx         : NOT installed"
  fi
  local tok="" bind=""
  if sudo test -f "$AGENT_ENV" 2>/dev/null; then
    tok="$(sudo sed -n 's/^AGENT_TOKEN=//p' "$AGENT_ENV" | tail -n1)"
    bind="$(sudo sed -n 's/^AGENT_BIND=//p' "$AGENT_ENV" | tail -n1)"
  fi
  { [ -z "$bind" ] || [ "$bind" = 0.0.0.0 ]; } && bind=127.0.0.1
  if curl -fsS -H "X-Agent-Token: $tok" "http://$bind:9401/status" >/dev/null 2>&1; then
    echo "host agent    : active on $bind:9401"
  elif has_cmd systemctl && systemctl is-active --quiet nginx-webui-host-agent 2>/dev/null; then
    echo "host agent    : service running but not answering on $bind:9401 (token/bind mismatch?)"
  else
    echo "host agent    : not running"
  fi
  if has_cmd getenforce; then
    echo "SELinux       : $(getenforce 2>/dev/null)"
  fi
  if grep -q 'sites-enabled' /etc/nginx/nginx.conf 2>/dev/null; then
    echo "sites-enabled : included by nginx.conf"
  else
    echo "sites-enabled : NOT included by nginx.conf (sites made in the UI won't load)"
  fi
  if has_cmd docker && docker compose version >/dev/null 2>&1; then
    echo "Docker+compose: available"
  else
    echo "Docker+compose: missing"
  fi
  if has_cmd python3; then
    echo "python3       : $(command -v python3)"
  else
    echo "python3       : missing"
  fi
  echo ""
}

case "${1:-}" in
  --check|-c) do_check; exit 0;;
  --help|-h)
    sed -n '1,12p' "$0" | sed 's/^# \{0,1\}//'; exit 0;;
  "")
    if [ "$(id -u)" -eq 0 ]; then
      warn "Running as root. Prefer running as a normal sudo user on some distros."
    fi
    show_menu
    echo ""
    echo "Done!"
    ;;
  *) echo "Unknown option: $1 (use --help)"; exit 1;;
esac