#!/usr/bin/env bash
# LitterWatch server: one-command install for Ubuntu 24.04 (Oracle Cloud's free tier, or any Ubuntu machine).
#
#   curl -fsSL https://raw.githubusercontent.com/blakeneyc-a11y/Literrobot/main/server/install.sh | sudo bash
#
# Safe to run again (that's how `sudo litterwatch-update` works): it updates the code and keeps your
# settings and passwords.
set -euo pipefail

REPO="${LW_REPO:-https://github.com/blakeneyc-a11y/Literrobot.git}"
APP=/opt/litterwatch
DATA=/var/lib/litterwatch
ENVFILE=/etc/litterwatch.env
PORT=8080
TEST_MODE="${LW_TEST:-0}"   # 1 = skip systemd, Caddy and the firewall (used to test this script in a container)

say()  { printf '\n\033[1m==> %s\033[0m\n' "$*"; }
warn() { printf '\033[33m%s\033[0m\n' "$*"; }
ask()  { local answer=""; if [ "$TEST_MODE" != 1 ] && (exec </dev/tty) 2>/dev/null; then read -r -p "$1" answer </dev/tty || true; fi; printf '%s' "$answer"; }
as_lw() { runuser -u litterwatch -- env HOME="$DATA" PYTHONPATH="$APP" "$@"; }

[ "$(id -u)" -eq 0 ] || { echo "Please run this with sudo."; exit 1; }
# shellcheck disable=SC1091
. /etc/os-release
[ "${ID:-}" = ubuntu ] || warn "This is written for Ubuntu 24.04; this machine runs ${PRETTY_NAME:-something else}. Carrying on."

say "Installing what LitterWatch needs (this takes a few minutes the first time)"
export DEBIAN_FRONTEND=noninteractive
apt-get update -qq
apt-get install -y -qq git python3 python3-venv curl ca-certificates >/dev/null
if ! python3 -c 'import sys; sys.exit(sys.version_info < (3, 11))'; then
  echo "LitterWatch needs Python 3.11 or newer; this machine has $(python3 -V). Create the server with Ubuntu 24.04."
  exit 1
fi

say "Getting LitterWatch"
id litterwatch >/dev/null 2>&1 || useradd --system --home-dir "$DATA" --shell /usr/sbin/nologin litterwatch
mkdir -p "$DATA" "$APP"
chown litterwatch:litterwatch "$DATA" "$APP"
chmod 700 "$DATA"
if [ -d "$APP/.git" ]; then
  as_lw git -C "$APP" pull --ff-only -q origin main
else
  as_lw git clone -q --depth 50 "$REPO" "$APP"
fi
[ -x "$APP/.venv/bin/python" ] || as_lw python3 -m venv "$APP/.venv"
as_lw "$APP/.venv/bin/pip" install -q --upgrade pip
as_lw "$APP/.venv/bin/pip" install -q -r "$APP/requirements-server.txt"

NEW_PASSWORD=""
if [ ! -f "$DATA/web-password" ]; then
  say "Making a password for your LitterWatch page"
  NEW_PASSWORD=$(python3 -c 'import secrets; a="abcdefghjkmnpqrstuvwxyz23456789"; w="".join(secrets.choice(a) for _ in range(16)); print("-".join(w[i:i+4] for i in range(0, 16, 4)))')
  printf '%s\n' "$NEW_PASSWORD" | as_lw "$APP/.venv/bin/python" -m litterwatch.server --data "$DATA" set-password --stdin >/dev/null
fi

touch "$ENVFILE"
if ! grep -q '^HEALTHCHECK_URL=' "$ENVFILE"; then
  echo
  echo "Optional: a free healthchecks.io check emails you if this server stops (Oracle can stop idle free servers)."
  HC=$(ask "Paste its ping URL, or press Return to skip: ")
  echo "HEALTHCHECK_URL=${HC}" >> "$ENVFILE"
fi
chown root:litterwatch "$ENVFILE"
chmod 640 "$ENVFILE"

cat > /usr/local/bin/litterwatch-password <<EOF
#!/bin/sh
# Change the LitterWatch page password (signs out every phone and browser).
set -e
runuser -u litterwatch -- env HOME=$DATA PYTHONPATH=$APP $APP/.venv/bin/python -m litterwatch.server --data $DATA set-password "\$@"
systemctl restart litterwatch 2>/dev/null || true
EOF
cat > /usr/local/bin/litterwatch-update <<EOF
#!/bin/sh
# Update LitterWatch to the latest version.
exec bash $APP/server/install.sh
EOF
chmod 755 /usr/local/bin/litterwatch-password /usr/local/bin/litterwatch-update

if [ "$TEST_MODE" = 1 ]; then
  say "Test mode: skipping the service, Caddy and the firewall"
  exit 0
fi

say "Setting LitterWatch to run all the time"
cat > /etc/systemd/system/litterwatch.service <<EOF
[Unit]
Description=LitterWatch (Litter-Robot watchdog)
After=network-online.target
Wants=network-online.target

[Service]
User=litterwatch
Environment=HOME=$DATA PYTHONPATH=$APP LITTERWATCH_DATA=$DATA
EnvironmentFile=-$ENVFILE
WorkingDirectory=$APP
ExecStart=$APP/.venv/bin/python -m litterwatch.server --data $DATA serve --host 127.0.0.1 --port $PORT
Restart=always
RestartSec=5
NoNewPrivileges=true
ProtectSystem=strict
ProtectHome=true
PrivateTmp=true
ReadWritePaths=$DATA $APP

[Install]
WantedBy=multi-user.target
EOF
systemctl daemon-reload
systemctl enable -q litterwatch
systemctl restart litterwatch

say "Opening the web ports on this machine"
# Oracle's Ubuntu images block everything except SSH in iptables, as well as in Oracle's own security list.
if command -v iptables >/dev/null; then
  for p in 80 443; do
    iptables -C INPUT -p tcp --dport "$p" -m state --state NEW -j ACCEPT 2>/dev/null \
      || iptables -I INPUT -p tcp --dport "$p" -m state --state NEW -j ACCEPT
  done
fi
command -v netfilter-persistent >/dev/null && netfilter-persistent save >/dev/null 2>&1 || true
command -v ufw >/dev/null && ufw status 2>/dev/null | grep -q "Status: active" && ufw allow 80,443/tcp >/dev/null || true

say "Setting up HTTPS"
DOMAIN="${LW_DOMAIN:-}"
if [ -z "$DOMAIN" ] && [ -f /etc/caddy/Caddyfile ] && grep -q 'reverse_proxy 127.0.0.1:'"$PORT" /etc/caddy/Caddyfile; then
  DOMAIN=$(head -n1 /etc/caddy/Caddyfile | awk '{print $1}')
fi
if [ -z "$DOMAIN" ]; then
  IP=$(curl -fsS --max-time 10 https://api.ipify.org || true)
  if ! printf '%s' "$IP" | grep -Eq '^[0-9]+(\.[0-9]+){3}$'; then
    IP=$(ask "This server's public IP address (from the Oracle console): ")
  fi
  DOMAIN="${IP//./-}.sslip.io"   # sslip.io names point at the IP they contain, so HTTPS works without buying a domain
fi
# Caddy fetches and renews the HTTPS certificate by itself. Ubuntu's own package is enough.
command -v caddy >/dev/null || apt-get install -y -qq caddy >/dev/null
cat > /etc/caddy/Caddyfile <<EOF
$DOMAIN {
	encode gzip
	reverse_proxy 127.0.0.1:$PORT
}
EOF
systemctl enable -q caddy
systemctl restart caddy

say "Checking it works from the internet (up to 2 minutes)"
OK=0
for _ in $(seq 1 24); do
  if curl -fsS --max-time 5 "https://$DOMAIN/api/health" >/dev/null 2>&1; then OK=1; break; fi
  sleep 5
done

echo
if [ "$OK" = 1 ]; then
  printf '\033[1;32mLitterWatch is running.\033[0m\n\n'
else
  warn "LitterWatch is running, but https://$DOMAIN doesn't answer from the internet yet."
  warn "Usually that means Oracle's security list doesn't allow ports 80 and 443 (step 5 in the guide)."
  warn "Fix that, then run: sudo litterwatch-update"
  echo
fi
echo "  Your page:      https://$DOMAIN"
if [ -n "$NEW_PASSWORD" ]; then
  echo "  Page password:  $NEW_PASSWORD"
  echo
  echo "  Save that password now (for example in the iPhone Passwords app). It isn't shown again;"
  echo "  to change it later run: sudo litterwatch-password"
fi
echo
echo "  Next: open the page on your iPhone, sign in to Whisker, and in Settings add your ntfy topic."
echo "  Update later with:  sudo litterwatch-update"
