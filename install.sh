#!/usr/bin/env bash
set -Eeuo pipefail

root="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
env_file="$root/freqdeck/.env"

die() { printf '%s\n' "$*" >&2; exit 1; }
docker_apt_source_exists() {
  local source
  for source in /etc/apt/sources.list /etc/apt/sources.list.d/*.list; do
    [[ -r "$source" ]] || continue
    if awk '
      { sub(/#.*/, "") }
      /^[[:space:]]*deb[[:space:]].*https?:\/\/download\.docker\.com\/linux\/ubuntu\/?[[:space:]]/ { found=1 }
      END { exit !found }
    ' "$source"; then
      return 0
    fi
  done
  for source in /etc/apt/sources.list.d/*.sources; do
    [[ -r "$source" ]] || continue
    if awk -v RS='' '
      !/(^|\n)Enabled:[[:space:]]*no([[:space:]]|$)/ &&
      /(^|\n)URIs:[^\n]*https?:\/\/download\.docker\.com\/linux\/ubuntu\/?([[:space:]]|$)/ { found=1 }
      END { exit !found }
    ' "$source"; then
      return 0
    fi
  done
  return 1
}
usage() {
  printf '%s\n' 'Usage: ./install.sh [--domain bot.example.com | --local | --public-http [--host VPS_IP]]' \
    '                    [--port 8080] [--backtest-port 8082]' \
    'With a domain, HTTPS uses ports 80, 443, and 8443; point DNS at the VPS first.' \
    'Default: bind HTTP to loopback for SSH tunneling. --public-http exposes unencrypted HTTP.'
}

[[ -f /etc/os-release ]] || die "The installer requires Ubuntu."
# shellcheck source=/dev/null
. /etc/os-release
[[ "$ID" == ubuntu ]] || die "The installer requires Ubuntu."

DECK_DOMAIN=
DECK_HOST=
DECK_PORT=8080
BACKTEST_PORT=8082
if [[ -f "$env_file" ]]; then
  # shellcheck source=/dev/null
  . "$env_file"
fi
public_http=false
explicit_host=false

while (($#)); do
  case "$1" in
    --domain) (($# > 1)) || die "Missing domain."; DECK_DOMAIN="$2"; public_http=false; shift ;;
    --host) (($# > 1)) || die "Missing host."; DECK_HOST="$2"; explicit_host=true; shift ;;
    --local) DECK_DOMAIN=; public_http=false ;;
    --public-http) DECK_DOMAIN=; public_http=true ;;
    --port) (($# > 1)) || die "Missing port."; DECK_PORT="$2"; shift ;;
    --backtest-port) (($# > 1)) || die "Missing backtest port."; BACKTEST_PORT="$2"; shift ;;
    --help|-h) usage; exit 0 ;;
    *) usage >&2; die "Unknown option: $1" ;;
  esac
  shift
done
if $explicit_host && ! $public_http; then
  die "--host requires --public-http. Use --domain for public HTTPS."
fi

for port in "$DECK_PORT" "$BACKTEST_PORT"; do
  if ! [[ "$port" =~ ^[1-9][0-9]{0,4}$ ]] || ((port > 65535)); then
    die "Invalid port: $port"
  fi
done
[[ "$DECK_PORT" != "$BACKTEST_PORT" ]] || die "Use different trade and backtest ports."
if [[ -n "$DECK_DOMAIN" ]]; then
  [[ "$DECK_DOMAIN" =~ ^([a-zA-Z0-9]([a-zA-Z0-9-]*[a-zA-Z0-9])?\.)+[a-zA-Z]{2,63}$ ]] || die "Enter a DNS name without a scheme or port."
  DECK_TLS=true
  DECK_BIND=0.0.0.0
  mode=https
  dashboard_url="https://$DECK_DOMAIN"
  BACKTEST_URL="https://$DECK_DOMAIN:8443"
else
  if $public_http; then
    DECK_BIND=0.0.0.0
    if ! $explicit_host; then
      DECK_HOST="$(hostname -I | awk '{print $1}')"
    fi
    printf '%s\n' 'WARNING: Public HTTP exposes passwords and session cookies. Use --domain or an SSH tunnel for real credentials.' >&2
  else
    DECK_BIND=127.0.0.1
    DECK_HOST=127.0.0.1
  fi
  [[ "$DECK_HOST" =~ ^[a-zA-Z0-9][a-zA-Z0-9.-]*$ ]] || die "Use --host to specify the VPS DNS name or IPv4 address."
  DECK_TLS=false
  mode=http
  dashboard_url="http://$DECK_HOST:$DECK_PORT"
  BACKTEST_URL="http://$DECK_HOST:$BACKTEST_PORT"
fi

as_root=()
if ((EUID != 0)); then
  as_root=(sudo)
fi
if ! command -v docker >/dev/null || ! docker compose version >/dev/null 2>&1; then
  "${as_root[@]}" apt-get update
  if ! docker_apt_source_exists; then
    "${as_root[@]}" apt-get install -y ca-certificates curl
    "${as_root[@]}" install -m 0755 -d /etc/apt/keyrings
    curl --fail --silent --show-error --location https://download.docker.com/linux/ubuntu/gpg |
      "${as_root[@]}" tee /etc/apt/keyrings/docker.asc >/dev/null
    "${as_root[@]}" chmod a+r /etc/apt/keyrings/docker.asc
    printf 'deb [arch=%s signed-by=/etc/apt/keyrings/docker.asc] https://download.docker.com/linux/ubuntu %s stable\n' \
      "$(dpkg --print-architecture)" "${UBUNTU_CODENAME:-$VERSION_CODENAME}" |
      "${as_root[@]}" tee /etc/apt/sources.list.d/freqdeck-docker.list >/dev/null
    "${as_root[@]}" apt-get update
  fi
  "${as_root[@]}" apt-get install -y docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin
  "${as_root[@]}" systemctl enable --now docker
fi
docker=(docker)
if ! docker info >/dev/null 2>&1; then
  docker=("${as_root[@]}" docker)
  "${docker[@]}" info >/dev/null
  if (("${#as_root[@]}")) && [[ -n "${FREQTRADE_IMAGE+x}" ]]; then
    docker=("${as_root[@]}" env "FREQTRADE_IMAGE=$FREQTRADE_IMAGE" docker)
  fi
fi

python3 - "$env_file" "$DECK_DOMAIN" "$DECK_HOST" "$DECK_BIND" "$DECK_PORT" "$BACKTEST_PORT" "$DECK_TLS" "$BACKTEST_URL" <<'PY'
import base64
import os
import secrets
import sys
import tempfile
from pathlib import Path

path = Path(sys.argv[1])
keys = ("DECK_DOMAIN", "DECK_HOST", "DECK_BIND", "DECK_PORT", "BACKTEST_PORT", "DECK_TLS", "BACKTEST_URL")
values = dict(line.split("=", 1) for line in path.read_text().splitlines() if "=" in line) if path.exists() else {}
values.update(zip(keys, sys.argv[2:]))
for key in ("DECK_ENCRYPTION_KEY", "BT_ENCRYPTION_KEY"):
    values.setdefault(key, base64.urlsafe_b64encode(secrets.token_bytes(32)).decode())
for key in ("DECK_ADMIN_PASSWORD", "DECK_SESSION_KEY", "FT_API_PASSWORD", "FT_API_JWT", "FT_WS_TOKEN", "BT_API_JWT", "BT_WS_TOKEN"):
    values.setdefault(key, secrets.token_urlsafe(32))
with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as file:
    file.writelines(f"{key}={value}\n" for key, value in values.items())
os.replace(file.name, path)
PY

if [[ "$DECK_BIND" != 127.0.0.1 ]]; then
  if command -v ufw >/dev/null && "${as_root[@]}" env LC_ALL=C ufw status | awk 'NR==1 && $0=="Status: active"{active=1} END{exit !active}'; then
    if [[ "$mode" == https ]]; then
      for port in 80 443 8443; do "${as_root[@]}" ufw allow "$port/tcp"; done
    else
      for port in "$DECK_PORT" "$BACKTEST_PORT"; do "${as_root[@]}" ufw allow "$port/tcp"; done
    fi
  fi
  printf '%s\n' 'Check your VPS cloud firewall: Docker published ports are not restricted by UFW alone.'
fi

"${docker[@]}" compose --env-file "$env_file" -f "$root/freqdeck/compose.yaml" \
  -f "$root/freqdeck/compose.$mode.yaml" up -d --build

# shellcheck source=/dev/null
. "$env_file"
printf '\nSetup: %s/setup/\nDashboard: %s/\nBacktest: %s/\n' "$dashboard_url" "$dashboard_url" "$BACKTEST_URL"
printf 'Admin password: %s\nFreqUI username: freqdeck\nFreqUI password: %s\n' "$DECK_ADMIN_PASSWORD" "$FT_API_PASSWORD"
if [[ "$DECK_BIND" == 127.0.0.1 ]]; then
  printf '\nFrom your computer, open an SSH tunnel:\n  ssh -N -L %s:127.0.0.1:%s -L %s:127.0.0.1:%s %s@VPS_IP\n' \
    "$DECK_PORT" "$DECK_PORT" "$BACKTEST_PORT" "$BACKTEST_PORT" "${SUDO_USER:-${USER:-ubuntu}}"
fi
