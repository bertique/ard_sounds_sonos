#!/usr/bin/env bash
# Install or update ARD Sounds for Sonos inside a Debian/Ubuntu LXC (or VM).
# Run as root from the copied project folder:  bash deploy/install.sh
set -euo pipefail

APP_DIR=/opt/ard_sounds_sonos
ENV_FILE=/etc/ard-sounds-sonos.env
SRC_DIR="$(cd "$(dirname "$0")/.." && pwd)"

[ "$(id -u)" -eq 0 ] || { echo "Please run as root." >&2; exit 1; }

echo "==> Installing Python"
export DEBIAN_FRONTEND=noninteractive
apt-get update -qq
apt-get install -y -qq python3 python3-venv >/dev/null

echo "==> Copying the app to $APP_DIR"
id ardsonos >/dev/null 2>&1 || useradd --system --home-dir "$APP_DIR" --shell /usr/sbin/nologin ardsonos
mkdir -p "$APP_DIR"
if [ "$SRC_DIR" != "$APP_DIR" ]; then
  rm -rf "$APP_DIR/app" "$APP_DIR/static"
  cp -r "$SRC_DIR/app" "$SRC_DIR/static" "$SRC_DIR/requirements.txt" "$APP_DIR/"
fi

echo "==> Creating the Python environment"
[ -x "$APP_DIR/venv/bin/python" ] || python3 -m venv "$APP_DIR/venv"
"$APP_DIR/venv/bin/pip" install -q --upgrade pip
"$APP_DIR/venv/bin/pip" install -q -r "$APP_DIR/requirements.txt"
chown -R root:root "$APP_DIR"

if [ ! -f "$ENV_FILE" ]; then
  echo "==> Generating a secret path token in $ENV_FILE"
  token="$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')"
  printf 'SMAPI_PATH_TOKEN=%s\nPORT=8099\nLOG_LEVEL=info\n' "$token" > "$ENV_FILE"
  chmod 600 "$ENV_FILE"
fi

echo "==> Installing the systemd service"
install -m 644 "$SRC_DIR/deploy/ard-sounds-sonos.service" /etc/systemd/system/ard-sounds-sonos.service
systemctl daemon-reload
systemctl enable ard-sounds-sonos >/dev/null 2>&1
systemctl restart ard-sounds-sonos

# shellcheck disable=SC1090
. "$ENV_FILE"
for _ in $(seq 1 20); do
  if python3 -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:${PORT}/health', timeout=2)" 2>/dev/null; then
    echo
    echo "ARD Sounds for Sonos is running on port ${PORT}."
    echo "SMAPI path:  /smapi/${SMAPI_PATH_TOKEN}"
    echo "Public URL:  https://<your-hostname>/smapi/${SMAPI_PATH_TOKEN}"
    echo "Logs:        journalctl -u ard-sounds-sonos -f"
    exit 0
  fi
  sleep 1
done
echo "The service did not come up. Check: journalctl -u ard-sounds-sonos -n 50" >&2
exit 1
