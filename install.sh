#!/usr/bin/env bash
# Install Takebooth on this Linux laptop and run it as a background service.
set -euo pipefail

APP="$HOME/takebooth-app"
VENV="$HOME/takebooth-venv"
CONF="$HOME/.config/takebooth/config.toml"
HERE="$(cd "$(dirname "$0")" && pwd)"

echo "== System packages (ffmpeg, python venv)"
if command -v apt-get >/dev/null; then
  sudo apt-get update -qq
  sudo apt-get install -y ffmpeg python3-venv
else
  echo "Install ffmpeg and python3-venv with your package manager, then re-run."; command -v ffmpeg >/dev/null || exit 1
fi

echo "== App files -> $APP"
mkdir -p "$APP"
cp -r "$HERE/takebooth.py" "$HERE/tb" "$HERE/requirements.txt" "$APP/"

echo "== Python environment -> $VENV"
python3 -m venv "$VENV"
"$VENV/bin/pip" install -q --upgrade pip
"$VENV/bin/pip" install -q -r "$APP/requirements.txt"

if [ ! -f "$CONF" ]; then
  mkdir -p "$(dirname "$CONF")"
  cp "$HERE/config.example.toml" "$CONF"
  echo "== Wrote $CONF"
fi
mkdir -p "$HOME/takebooth/inbox"
[ -f "$HOME/takebooth/songs.txt" ] || printf "# One song title per line\nAutumn Leaves\nBlue Monk\n" > "$HOME/takebooth/songs.txt"

echo "== Background service"
mkdir -p "$HOME/.config/systemd/user"
cat > "$HOME/.config/systemd/user/takebooth.service" <<EOF
[Unit]
Description=Takebooth review page and release scheduler
After=network-online.target

[Service]
ExecStart=$VENV/bin/python $APP/takebooth.py serve
WorkingDirectory=$APP
Restart=on-failure
RestartSec=5

[Install]
WantedBy=default.target
EOF
systemctl --user daemon-reload
systemctl --user enable --now takebooth.service
loginctl enable-linger "$USER" 2>/dev/null || true   # keep running when logged out

IP=$(hostname -I 2>/dev/null | awk '{print $1}')
echo
echo "Done. Open http://${IP:-this-laptop}:8765 on a phone on your Wi-Fi."
echo "Drop each recording session into its own folder in ~/takebooth/inbox/"
echo "Logs: journalctl --user -u takebooth -f"
