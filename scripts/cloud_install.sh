#!/usr/bin/env bash
# AutoReel cloud server: one-time setup (run it again later to update the code).
# Works on Ubuntu 24.04 (for example an Oracle Cloud "Always Free" server).
#
# On the server:
#   curl -fsSL https://raw.githubusercontent.com/<you>/autoreel-ai/main/scripts/cloud_install.sh -o cloud_install.sh
#   bash cloud_install.sh https://github.com/<you>/autoreel-ai.git
set -euo pipefail

REPO="${1:-https://github.com/elijaharasavilli/autoreel-ai.git}"
APP="$HOME/autoreel-ai"
DATA="$HOME/autoreel-relay"

echo "== 1/5 System packages"
sudo apt-get update -y
sudo apt-get install -y git python3 curl ca-certificates

if ! python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)'; then
  echo "Python 3.11 or newer is needed. Create the server with Ubuntu 24.04." >&2
  exit 1
fi

echo "== 2/5 cloudflared (gives Instagram a temporary link to each video)"
if ! command -v cloudflared >/dev/null 2>&1; then
  ARCH="$(dpkg --print-architecture)"   # arm64 (Ampere) or amd64
  curl -fsSL -o /tmp/cloudflared.deb \
    "https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-linux-${ARCH}.deb"
  sudo dpkg -i /tmp/cloudflared.deb
fi
cloudflared --version

echo "== 3/5 AutoReel code"
if [ -d "$APP/.git" ]; then
  git -C "$APP" pull --ff-only
else
  git clone --depth 1 "$REPO" "$APP"
fi
mkdir -p "$DATA"
chmod 700 "$DATA"

echo "== 4/5 Background service (starts by itself after every reboot)"
sudo tee /etc/systemd/system/autoreel-relay.service >/dev/null <<EOF
[Unit]
Description=AutoReel cloud posting server
After=network-online.target
Wants=network-online.target

[Service]
User=$USER
WorkingDirectory=$APP
ExecStart=/usr/bin/python3 -m autoreel.relay.server --dir $DATA
Restart=always
RestartSec=20

[Install]
WantedBy=multi-user.target
EOF
sudo systemctl daemon-reload
sudo systemctl enable autoreel-relay >/dev/null
sudo systemctl restart autoreel-relay

echo "== 5/5 Check"
sleep 3
if systemctl is-active --quiet autoreel-relay; then
  echo "AutoReel cloud server is running."
  echo "Now, on the laptop: python -m autoreel.cli relay-setup"
else
  echo "The service did not start. Details: journalctl -u autoreel-relay -n 30" >&2
  exit 1
fi
