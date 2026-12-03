#!/usr/bin/env bash
# Installs Outpost as a systemd service running from this clone.
# Run as the user that runs Moonraker, not as root.
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
DATA_DIR="${OUTPOST_PRINTER_DATA:-$HOME/printer_data}"
SOCKET="$DATA_DIR/comms/moonraker.sock"
SERVICE=outpost
UNIT="/etc/systemd/system/$SERVICE.service"

if [ "$(id -u)" -eq 0 ]; then
  echo "Run this as the Moonraker user; it asks for sudo only to install the service." >&2
  exit 1
fi

if ! python3 -c 'import sys; sys.exit(sys.version_info < (3, 9))'; then
  echo "Outpost needs Python 3.9 or newer." >&2
  exit 1
fi

if ! command -v v4l2-ctl >/dev/null 2>&1; then
  echo "v4l2-ctl is missing. Install it with: sudo apt install v4l-utils" >&2
  exit 1
fi

if [ ! -d "$DATA_DIR" ]; then
  echo "No printer data directory at $DATA_DIR. Set OUTPOST_PRINTER_DATA to its location." >&2
  exit 1
fi

PYTHON="$(command -v python3)"

unit="$(cat <<EOF
[Unit]
Description=Outpost, a Moonraker agent for host hardware
After=moonraker.service
Wants=moonraker.service

[Service]
Type=simple
User=$USER
WorkingDirectory=$REPO_DIR
ExecStart=$PYTHON -m outpost --socket $SOCKET
SupplementaryGroups=video
Restart=always
RestartSec=5
NoNewPrivileges=yes
PrivateTmp=yes
ProtectSystem=full

[Install]
WantedBy=multi-user.target
EOF
)"

echo "Installing $UNIT"
echo "$unit" | sudo tee "$UNIT" >/dev/null
sudo systemctl daemon-reload
sudo systemctl enable "$SERVICE"
sudo systemctl restart "$SERVICE"

ASVC="$DATA_DIR/moonraker.asvc"
if [ -f "$ASVC" ] && ! grep -qx "$SERVICE" "$ASVC"; then
  echo "$SERVICE" >>"$ASVC"
  echo "Added $SERVICE to $ASVC; restart Moonraker once so it may manage the service."
fi

cat <<EOF

Outpost is running. To let Moonraker's update manager keep it current, add
this to moonraker.conf:

[update_manager outpost]
type: git_repo
path: $REPO_DIR
origin: https://github.com/MountainVue/Outpost.git
primary_branch: main
managed_services: outpost
EOF
