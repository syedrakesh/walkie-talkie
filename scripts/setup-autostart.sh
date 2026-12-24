#!/usr/bin/env bash
set -euo pipefail

PROJECT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PYTHON_BIN="$(command -v python3)"
UNIT_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
UNIT_FILE="$UNIT_DIR/walkie-talkie.service"

mkdir -p "$UNIT_DIR"

cat > "$UNIT_FILE" <<EOF
[Unit]
Description=Personal Home Walkie-Talkie Server
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
WorkingDirectory=$PROJECT_DIR
ExecStart=$PYTHON_BIN $PROJECT_DIR/run.py
Restart=on-failure
RestartSec=3
Environment=PYTHONUNBUFFERED=1

[Install]
WantedBy=default.target
EOF

systemctl --user daemon-reload
systemctl --user enable walkie-talkie.service

echo ""
echo "Installed and enabled systemd user service:"
echo "  $UNIT_FILE"
echo ""
echo "Next steps:"
echo "  1. If 'python3 run.py' is currently running in a terminal, stop it with Ctrl+C."
echo "  2. Start the background service:"
echo "       systemctl --user start walkie-talkie"
echo "  3. Check status & logs:"
echo "       systemctl --user status walkie-talkie"
echo "       journalctl --user -u walkie-talkie -f"
echo "  4. (Optional) Start at boot even before desktop login:"
echo "       sudo loginctl enable-linger $USER"
