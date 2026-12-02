#!/usr/bin/env bash
# Optional helper: put the SignalPilot dashboard behind nginx + HTTPS (not run by install_server.sh).
set -euo pipefail

APP_DIR="${SIGNALPILOT_APP_DIR:-/opt/signalpilot}"
GUI_PORT="${SIGNALPILOT_GUI_PORT:-8765}"

NGINX_SITE="/etc/nginx/sites-available/signalpilot"
NGINX_ENABLED="/etc/nginx/sites-enabled/signalpilot"
DROP_IN="/etc/systemd/system/signalpilot.service.d/zz-nginx-proxy.conf"
LE_WEBROOT="/var/www/letsencrypt"
SELF_SSL_DIR="/etc/ssl/signalpilot"
CERTBOT_HOOK="/etc/letsencrypt/renewal-hooks/deploy/signalpilot-nginx-reload.sh"

DOMAIN=""
EMAIL=""
SELF_SIGNED=0
ASSUME_YES=0
UNINSTALL=0
CLI_PORT=""

usage() {
  cat <<'EOF'
Usage: sudo bash scripts/setup-nginx-ssl.sh [OPTIONS]

Put the SignalPilot GUI behind nginx with HTTPS. Opt-in; not part of install_server.sh.

Options:
  --domain NAME   Public DNS name (Let's Encrypt). Omit for self-signed (server IP).
  --email ADDR    Email for Let's Encrypt (required for domain certs).
  --self-signed   Use a self-signed certificate (skip Let's Encrypt).
  --port N        Backend GUI port (default: SIGNALPILOT_GUI_PORT or 8765).
  --yes           Non-interactive; assume yes to prompts and auto-fallbacks.
  --uninstall     Remove nginx site and systemd drop-in; leave certificates in place.
  -h, --help      Show this help.

Examples:
  sudo bash scripts/setup-nginx-ssl.sh --domain dashboard.example.com --email you@example.com
  sudo bash scripts/setup-nginx-ssl.sh --self-signed --yes
  sudo bash scripts/setup-nginx-ssl.sh --uninstall
EOF
}

log() {
  printf '%s\n' "$*"
}

die() {
  printf 'Error: %s\n' "$*" >&2
  exit 1
}

backup_file() {
  local f=$1
  if [[ -f $f ]]; then
    local bak="${f}.bak-$(date +%Y%m%d-%H%M%S)"
    cp -a "$f" "$bak"
    log "Backed up $f to $bak" >&2
    printf '%s' "$bak"
  fi
}

is_private_ip() {
  local ip=$1
  [[ $ip =~ ^127\. ]] && return 0
  [[ $ip =~ ^10\. ]] && return 0
  [[ $ip =~ ^192\.168\. ]] && return 0
  [[ $ip =~ ^169\.254\. ]] && return 0
  if [[ $ip =~ ^172\.([0-9]+)\. ]]; then
    local o="${BASH_REMATCH[1]}"
    if (( o >= 16 && o <= 31 )); then
      return 0
    fi
  fi
  return 1
}

server_ips() {
  local -a ips=()
  local ip
  while read -r ip; do
    [[ -n $ip ]] && ips+=("$ip")
  done < <(hostname -I 2>/dev/null | tr ' ' '\n' | grep -v '^$' || true)
  if ((${#ips[@]} == 0)); then
    while read -r ip; do
      [[ -n $ip ]] && ips+=("$ip")
    done < <(ip -4 -o addr show scope global 2>/dev/null | awk '{print $4}' | cut -d/ -f1 || true)
  fi
  printf '%s\n' "${ips[@]}"
}

detect_public_ip() {
  local ip
  while IFS= read -r ip; do
    if [[ -n $ip ]] && ! is_private_ip "$ip"; then
      printf '%s' "$ip"
      return 0
    fi
  done < <(server_ips)
  return 1
}

prompt() {
  local msg=$1
  local default=${2:-}
  if [[ ! -t 0 ]]; then
    if [[ -n $default ]]; then
      printf '%s' "$default"
    else
      die "Missing required input (stdin is not a TTY): $msg"
    fi
    return
  fi
  if [[ -n $default ]]; then
    read -r -p "$msg [$default]: " ans || true
    printf '%s' "${ans:-$default}"
  else
    read -r -p "$msg: " ans || true
    printf '%s' "$ans"
  fi
}

confirm() {
  local msg=$1
  if (( ASSUME_YES )); then
    return 0
  fi
  if [[ ! -t 0 ]]; then
    die "Confirmation required but stdin is not a TTY (use --yes)."
  fi
  local ans
  read -r -p "$msg [y/N]: " ans || true
  [[ "${ans,,}" == y || "${ans,,}" == yes ]]
}

pkg_installed() {
  dpkg -s "$1" >/dev/null 2>&1
}

ensure_apt_pkg() {
  local pkg=$1
  if ! pkg_installed "$pkg"; then
    log "Installing $pkg..."
    apt-get update -y
    apt-get install -y --no-install-recommends "$pkg"
  fi
}

write_file_if_changed() {
  local path=$1
  local tmp
  tmp=$(mktemp)
  cat >"$tmp"
  if [[ -f $path ]] && cmp -s "$tmp" "$path"; then
    rm -f "$tmp"
    return 1
  fi
  if [[ -f $path ]]; then
    backup_file "$path" >/dev/null
  fi
  install -m 644 "$tmp" "$path"
  rm -f "$tmp"
  return 0
}

nginx_test_or_restore() {
  local restore_path=${1:-}
  if nginx -t 2>/dev/null; then
    return 0
  fi
  log "nginx configuration test failed."
  if [[ -n $restore_path && -f $restore_path ]]; then
    log "Restoring previous configuration from $restore_path"
    cp -a "$restore_path" "$NGINX_SITE"
    nginx -t >/dev/null 2>&1 || true
  fi
  exit 1
}

nginx_reload() {
  nginx -t
  systemctl reload nginx
}

is_stock_default_site() {
  local def="/etc/nginx/sites-available/default"
  [[ -f $def ]] || return 1
  grep -q "Welcome to nginx" "$def" 2>/dev/null
}

proxy_block() {
  local backend_port=$1
  cat <<EOF
    location / {
        proxy_pass http://127.0.0.1:${backend_port};
        proxy_http_version 1.1;
        proxy_set_header Host \$host;
        proxy_set_header X-Real-IP \$remote_addr;
        proxy_set_header X-Forwarded-For \$remote_addr;
        proxy_set_header X-Forwarded-Proto https;
        proxy_set_header Upgrade \$http_upgrade;
        proxy_set_header Connection \$connection_upgrade;
        client_max_body_size 2m;
        proxy_read_timeout 120s;
    }
EOF
}

# map for websocket Connection header (idempotent snippet)
NGINX_MAP_SNIPPET='/etc/nginx/conf.d/signalpilot-upgrade-map.conf'

ensure_upgrade_map() {
  local content='map $http_upgrade $connection_upgrade {
    default upgrade;
    '"'"''"'"'      close;
}'
  local tmp
  tmp=$(mktemp)
  printf '%s\n' "$content" >"$tmp"
  if [[ -f $NGINX_MAP_SNIPPET ]] && cmp -s "$tmp" "$NGINX_MAP_SNIPPET"; then
    rm -f "$tmp"
    return
  fi
  if [[ -f $NGINX_MAP_SNIPPET ]]; then
    backup_file "$NGINX_MAP_SNIPPET" >/dev/null
  fi
  install -m 644 "$tmp" "$NGINX_MAP_SNIPPET"
  rm -f "$tmp"
}

write_nginx_http_only() {
  local server_name=$1
  cat <<EOF
server {
    listen 80;
    listen [::]:80;
    server_name ${server_name};

    location /.well-known/acme-challenge/ {
        root ${LE_WEBROOT};
        default_type "text/plain";
    }

    location / {
        return 503;
    }
}
EOF
}

write_nginx_full_https() {
  local server_name=$1
  local backend_port=$2
  local cert=$3
  local key=$4
  local hsts=$5
  local hsts_line=""
  if [[ $hsts == 1 ]]; then
    hsts_line='    add_header Strict-Transport-Security "max-age=31536000; includeSubDomains" always;'
  fi
  cat <<EOF
server {
    listen 80;
    listen [::]:80;
    server_name ${server_name};

    location /.well-known/acme-challenge/ {
        root ${LE_WEBROOT};
        default_type "text/plain";
    }

    location / {
        return 301 https://\$host\$request_uri;
    }
}

server {
    listen 443 ssl http2;
    listen [::]:443 ssl http2;
    server_name ${server_name};

    ssl_certificate ${cert};
    ssl_certificate_key ${key};
    ssl_session_timeout 1d;
    ssl_session_cache shared:SSL:10m;
    ssl_protocols TLSv1.2 TLSv1.3;
${hsts_line}

$(proxy_block "$backend_port")
}
EOF
}

cert_needs_renew_self_signed() {
  local cert=$1
  local want_cn=$2
  local mode=$3
  [[ -f $cert ]] || return 0
  local end
  end=$(openssl x509 -in "$cert" -noout -enddate 2>/dev/null | sed 's/notAfter=//') || return 0
  local end_epoch now_epoch
  end_epoch=$(date -d "$end" +%s 2>/dev/null || echo 0)
  now_epoch=$(date +%s)
  if (( end_epoch > 0 && end_epoch - now_epoch < 30 * 86400 )); then
    return 0
  fi
  if [[ $mode == ip ]]; then
    openssl x509 -in "$cert" -noout -text 2>/dev/null | grep -q "IP Address:${want_cn}" || return 0
  else
    openssl x509 -in "$cert" -noout -subject 2>/dev/null | grep -q "CN *= *${want_cn}" || return 0
  fi
  return 1
}

ensure_self_signed_cert() {
  local name=$1
  local use_ip=$2
  mkdir -p "$SELF_SSL_DIR"
  local cert="${SELF_SSL_DIR}/cert.pem"
  local key="${SELF_SSL_DIR}/key.pem"
  if ! cert_needs_renew_self_signed "$cert" "$name" "$([[ $use_ip -eq 1 ]] && echo ip || echo dns)"; then
    log "Using existing self-signed certificate in $SELF_SSL_DIR"
    return
  fi
  log "Generating self-signed certificate (RSA 2048, 825 days)..."
  [[ -f $cert ]] && backup_file "$cert" >/dev/null
  [[ -f $key ]] && backup_file "$key" >/dev/null
  local san ext
  if (( use_ip )); then
    san="IP:${name}"
    ext="subjectAltName=${san}"
  else
    san="DNS:${name}"
    ext="subjectAltName=${san}"
  fi
  openssl req -x509 -newkey rsa:2048 -sha256 -days 825 -nodes \
    -keyout "$key" -out "$cert" \
    -subj "/CN=${name}" \
    -addext "$ext"
  chmod 600 "$key"
  chmod 644 "$cert"
}

domain_resolves_here() {
  local domain=$1
  local -a resolved=()
  local ip
  while read -r ip; do
    [[ -n $ip ]] && resolved+=("$ip")
  done < <(getent ahosts "$domain" 2>/dev/null | awk '{print $1}' | sort -u || true)
  if ((${#resolved[@]} == 0)); then
    return 1
  fi
  local sip
  while IFS= read -r sip; do
    for ip in "${resolved[@]}"; do
      if [[ $ip == "$sip" ]]; then
        return 0
      fi
    done
  done < <(server_ips)
  return 1
}

install_certbot_hook() {
  local hook_content='#!/usr/bin/env bash
set -euo pipefail
systemctl reload nginx
'
  local tmp
  tmp=$(mktemp)
  printf '%s' "$hook_content" >"$tmp"
  if [[ -f $CERTBOT_HOOK ]] && cmp -s "$tmp" "$CERTBOT_HOOK"; then
    rm -f "$tmp"
  else
    if [[ -f $CERTBOT_HOOK ]]; then
      backup_file "$CERTBOT_HOOK" >/dev/null
    fi
    install -m 755 "$tmp" "$CERTBOT_HOOK"
    rm -f "$tmp"
  fi
  if systemctl list-unit-files certbot.timer >/dev/null 2>&1; then
    systemctl enable --now certbot.timer >/dev/null 2>&1 || true
  fi
}

write_drop_in() {
  local port=$1
  local gui_bin="${APP_DIR}/.venv/bin/signalpilot"
  [[ -x $gui_bin ]] || die "GUI binary not found: $gui_bin (set SIGNALPILOT_APP_DIR?)"
  local content
  content=$(cat <<EOF
[Service]
Environment=SIGNALPILOT_GUI_HOST=127.0.0.1
Environment=SIGNALPILOT_GUI_HTTPS=1
Environment=SIGNALPILOT_GUI_TRUSTED_PROXIES=127.0.0.1
ExecStart=
ExecStart=${gui_bin} gui --host 127.0.0.1 --port ${port} --no-open-browser
EOF
)
  mkdir -p "$(dirname "$DROP_IN")"
  local tmp
  tmp=$(mktemp)
  printf '%s\n' "$content" >"$tmp"
  if [[ -f $DROP_IN ]] && cmp -s "$tmp" "$DROP_IN"; then
    rm -f "$tmp"
    log "Systemd drop-in unchanged."
    return 1
  fi
  if [[ -f $DROP_IN ]]; then
    backup_file "$DROP_IN" >/dev/null
  fi
  install -m 644 "$tmp" "$DROP_IN"
  rm -f "$tmp"
  return 0
}

remove_drop_in() {
  if [[ -f $DROP_IN ]]; then
    backup_file "$DROP_IN" >/dev/null
    rm -f "$DROP_IN"
    log "Removed $DROP_IN"
  fi
}

rollback_drop_in_and_restart() {
  remove_drop_in
  systemctl daemon-reload
  systemctl restart signalpilot.service
}

ufw_hint() {
  if command -v ufw >/dev/null 2>&1 && ufw status 2>/dev/null | grep -qi '^Status: active'; then
    ufw allow 80/tcp >/dev/null 2>&1 || true
    ufw allow 443/tcp >/dev/null 2>&1 || true
    log "UFW: allowed TCP 80 and 443."
    log "Hint: once HTTPS works, consider blocking public access to port ${GUI_PORT} (not changed automatically)."
  fi
}

health_check() {
  local host_header=$1
  local i
  for ((i = 1; i <= 20; i++)); do
    if curl -sk "https://127.0.0.1/login" -H "Host: ${host_header}" -o /dev/null -w '%{http_code}' | grep -q '^200$'; then
      return 0
    fi
    sleep 1
  done
  return 1
}

do_uninstall() {
  if [[ "$(id -u)" -ne 0 ]]; then
    die "Run as root: sudo bash $0 --uninstall"
  fi
  log "Uninstalling nginx proxy setup for SignalPilot..."
  if [[ -L $NGINX_ENABLED || -f $NGINX_ENABLED ]]; then
    rm -f "$NGINX_ENABLED"
    log "Removed $NGINX_ENABLED"
  fi
  if [[ -f $NGINX_SITE ]]; then
    backup_file "$NGINX_SITE" >/dev/null
    rm -f "$NGINX_SITE"
    log "Removed $NGINX_SITE"
  fi
  if [[ -f $NGINX_MAP_SNIPPET ]]; then
    rm -f "$NGINX_MAP_SNIPPET"
  fi
  remove_drop_in
  if pkg_installed nginx; then
    nginx -t
    systemctl reload nginx
  fi
  systemctl daemon-reload
  systemctl restart signalpilot.service
  log "Uninstall complete. Let's Encrypt certificates (if any) were left in place."
}

while [[ $# -gt 0 ]]; do
  case $1 in
    --domain)
      DOMAIN=${2:-}
      shift 2
      ;;
    --email)
      EMAIL=${2:-}
      shift 2
      ;;
    --self-signed)
      SELF_SIGNED=1
      shift
      ;;
    --yes)
      ASSUME_YES=1
      shift
      ;;
    --port)
      CLI_PORT=${2:-}
      shift 2
      ;;
    --uninstall)
      UNINSTALL=1
      shift
      ;;
    -h | --help)
      usage
      exit 0
      ;;
    *)
      die "Unknown option: $1 (use --help)"
      ;;
  esac
done

if (( UNINSTALL )); then
  do_uninstall
  exit 0
fi

if [[ "$(id -u)" -ne 0 ]]; then
  die "Run as root on Debian/Ubuntu: sudo bash $0"
fi

if [[ -n $CLI_PORT ]]; then
  GUI_PORT=$CLI_PORT
fi

export DEBIAN_FRONTEND=noninteractive

USE_LE=0
USE_IP_NAME=0
SERVER_NAME=""

if (( SELF_SIGNED )); then
  USE_LE=0
  if [[ -n $DOMAIN ]]; then
    SERVER_NAME=$DOMAIN
    if [[ $DOMAIN =~ ^[0-9.]+$ ]]; then
      USE_IP_NAME=1
    else
      USE_IP_NAME=0
    fi
  elif pub=$(detect_public_ip); then
    SERVER_NAME=$pub
    USE_IP_NAME=1
  elif [[ -t 0 ]]; then
    SERVER_NAME=$(prompt "No domain given. Enter server public IP for self-signed cert" "")
    [[ -n $SERVER_NAME ]] || die "A public IP or domain is required."
    USE_IP_NAME=1
  else
    die "Could not detect public IP; set --domain or use --self-signed with a TTY."
  fi
elif [[ -z $DOMAIN ]]; then
  USE_LE=0
  USE_IP_NAME=1
  if pub=$(detect_public_ip); then
    SERVER_NAME=$pub
  elif [[ -t 0 ]]; then
    SERVER_NAME=$(prompt "No domain given. Enter server public IP for self-signed cert" "")
    [[ -n $SERVER_NAME ]] || die "A public IP or domain is required."
    USE_IP_NAME=1
  else
    die "Could not detect public IP; set --domain or use --self-signed with a TTY."
  fi
else
  SERVER_NAME=$DOMAIN
  USE_LE=1
fi

if (( USE_LE )); then
  if [[ -z $EMAIL ]]; then
    EMAIL=$(prompt "Email for Let's Encrypt account" "")
  fi
  [[ -n $EMAIL ]] || die "Email is required for Let's Encrypt (--email)."
  if ! domain_resolves_here "$DOMAIN"; then
    log "The domain $DOMAIN does not resolve to an IP address on this server."
    log "Create a DNS A record pointing $DOMAIN to one of:"
    server_ips | sed 's/^/  /'
    if (( ASSUME_YES )); then
      log "Falling back to self-signed certificate (--yes)."
      USE_LE=0
      if [[ -z $DOMAIN ]]; then
        USE_IP_NAME=1
        SERVER_NAME=$(detect_public_ip || echo "localhost")
      else
        USE_IP_NAME=0
        SERVER_NAME=$DOMAIN
        SELF_SIGNED=1
      fi
    elif confirm "Continue with a self-signed certificate instead?"; then
      USE_LE=0
      USE_IP_NAME=0
      SELF_SIGNED=1
    else
      die "Aborted. Fix DNS and re-run, or use --self-signed."
    fi
  fi
fi

if (( ! USE_LE )) && [[ -z $SERVER_NAME ]]; then
  if (( USE_IP_NAME )); then
    SERVER_NAME=$(detect_public_ip) || SERVER_NAME=$(prompt "Server public IP for certificate" "")
  else
    SERVER_NAME=$(prompt "Host name for certificate (domain or IP)" "$DOMAIN")
  fi
  [[ -n $SERVER_NAME ]] || die "Server name is required."
  if [[ $SERVER_NAME =~ ^[0-9.]+$ ]]; then
    USE_IP_NAME=1
  fi
fi

CERT_TYPE="Let's Encrypt"
if (( USE_LE )); then
  CERT_TYPE="Let's Encrypt"
else
  CERT_TYPE="self-signed"
fi

log ""
log "Summary"
log "  App directory:     $APP_DIR"
log "  Backend GUI port:  $GUI_PORT"
log "  Public name:       $SERVER_NAME"
log "  Certificate:       $CERT_TYPE"
if (( USE_LE )); then
  log "  Let's Encrypt email: $EMAIL"
fi
log "  Nginx site:        $NGINX_SITE"
log ""

if ! confirm "Apply these changes?"; then
  log "Aborted."
  exit 0
fi

ensure_apt_pkg nginx
mkdir -p "$LE_WEBROOT"
ensure_upgrade_map

if (( USE_LE )); then
  ensure_apt_pkg certbot
  ensure_apt_pkg python3-certbot-nginx
fi

PREV_NGINX_BAK=""
if [[ -f $NGINX_SITE ]]; then
  PREV_NGINX_BAK=$(backup_file "$NGINX_SITE")
fi

SSL_CERT=""
SSL_KEY=""
HSTS=0

if (( USE_LE )); then
  SSL_CERT="/etc/letsencrypt/live/${SERVER_NAME}/fullchain.pem"
  SSL_KEY="/etc/letsencrypt/live/${SERVER_NAME}/privkey.pem"
  if [[ ! -f $SSL_CERT ]]; then
    TEMP_CFG=$(write_nginx_http_only "$SERVER_NAME")
    write_file_if_changed "$NGINX_SITE" <<<"$TEMP_CFG" || true
    ln -sf "$NGINX_SITE" "$NGINX_ENABLED"
    if [[ -L /etc/nginx/sites-enabled/default ]] && is_stock_default_site; then
      rm -f /etc/nginx/sites-enabled/default
      log "Disabled stock default nginx site."
    fi
    nginx_test_or_restore "$PREV_NGINX_BAK"
    systemctl enable nginx >/dev/null 2>&1 || true
    systemctl start nginx >/dev/null 2>&1 || true
    nginx_reload

    log "Requesting certificate from Let's Encrypt..."
    certbot certonly --webroot -w "$LE_WEBROOT" -d "$SERVER_NAME" \
      --email "$EMAIL" --agree-tos --non-interactive --keep-until-expiring
  else
    log "Using existing Let's Encrypt certificate for ${SERVER_NAME}."
  fi
  HSTS=1
  install_certbot_hook
else
  ensure_self_signed_cert "$SERVER_NAME" "$USE_IP_NAME"
  SSL_CERT="${SELF_SSL_DIR}/cert.pem"
  SSL_KEY="${SELF_SSL_DIR}/key.pem"
  HSTS=0
fi

FULL_CFG=$(write_nginx_full_https "$SERVER_NAME" "$GUI_PORT" "$SSL_CERT" "$SSL_KEY" "$HSTS")
NGINX_CHANGED=0
if write_file_if_changed "$NGINX_SITE" <<<"$FULL_CFG"; then
  NGINX_CHANGED=1
else
  log "Nginx HTTPS site configuration unchanged."
fi
ln -sf "$NGINX_SITE" "$NGINX_ENABLED"
if [[ -L /etc/nginx/sites-enabled/default ]] && is_stock_default_site; then
  rm -f /etc/nginx/sites-enabled/default
fi
if (( NGINX_CHANGED )); then
  nginx_test_or_restore "$PREV_NGINX_BAK"
  systemctl enable nginx >/dev/null 2>&1 || true
  systemctl start nginx >/dev/null 2>&1 || true
  nginx_reload
fi

DROP_CHANGED=0
if write_drop_in "$GUI_PORT"; then
  DROP_CHANGED=1
fi

if (( DROP_CHANGED )); then
  systemctl daemon-reload
  systemctl restart signalpilot.service
elif (( NGINX_CHANGED )); then
  :
else
  log "No configuration changes; leaving services as they are."
fi

ufw_hint

if health_check "$SERVER_NAME"; then
  if (( USE_LE )); then
    log ""
    log "HTTPS is ready: https://${SERVER_NAME}/"
    log "Certificate renewal is handled by certbot.timer."
  else
    log ""
    log "HTTPS is ready: https://${SERVER_NAME}/"
    log "Browsers will warn about the self-signed certificate; that is expected."
  fi
else
  log "Health check failed: https://${SERVER_NAME}/login did not return HTTP 200."
  log "Rolling back systemd drop-in and restarting signalpilot.service..."
  rollback_drop_in_and_restart
  die "Setup failed; previous GUI access should be restored."
fi