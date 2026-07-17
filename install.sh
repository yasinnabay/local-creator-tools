#!/bin/bash
# local-creator-tools installer
# Usage:
#   ./install.sh downloader|edit-assistant|radar [--autostart]
#   ./install.sh whisper      # create the transcription venv (faster-whisper, ~3 GB model on first run)
set -e
REPO="$(cd "$(dirname "$0")" && pwd)"
BASE="$HOME/.creator-tools"
TOOL="$1"

case "$TOOL" in
  whisper)
    mkdir -p "$BASE/downloader"
    python3 -m venv "$BASE/downloader/venv"
    "$BASE/downloader/venv/bin/pip" install -q --upgrade pip faster-whisper
    echo "Whisper venv ready at $BASE/downloader/venv (model downloads on first transcription)."
    exit 0 ;;
  downloader)  PORT=8765 ;;
  edit-assistant) PORT=8766 ;;
  radar) PORT=8767 ;;
  *)
    echo "Usage: ./install.sh downloader|edit-assistant|radar [--autostart]  |  ./install.sh whisper"
    exit 1 ;;
esac

mkdir -p "$BASE/$TOOL"
# copy example configs on first install (never overwrites)
for ex in "$REPO/$TOOL"/*.example.json "$REPO/$TOOL"/config.json.example; do
  [ -f "$ex" ] || continue
  hedef="$BASE/$TOOL/$(basename "${ex%.example.json}").json"
  [ "$(basename "$ex")" = "config.json.example" ] && hedef="$BASE/$TOOL/config.json"
  [ -f "$hedef" ] || cp "$ex" "$hedef"
done

if [ "$2" = "--autostart" ]; then
  PLIST="$HOME/Library/LaunchAgents/com.creatortools.$TOOL.plist"
  cat > "$PLIST" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>com.creatortools.$TOOL</string>
  <key>ProgramArguments</key><array>
    <string>/usr/bin/python3</string>
    <string>$REPO/$TOOL/server.py</string>
  </array>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>StandardOutPath</key><string>$BASE/$TOOL/server.log</string>
  <key>StandardErrorPath</key><string>$BASE/$TOOL/server.log</string>
  <key>EnvironmentVariables</key><dict>
    <key>PATH</key><string>$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin</string>
  </dict>
</dict></plist>
EOF
  launchctl bootout "gui/$(id -u)/com.creatortools.$TOOL" 2>/dev/null || true
  launchctl bootstrap "gui/$(id -u)" "$PLIST"
  echo "$TOOL installed with autostart -> http://127.0.0.1:$PORT (log: $BASE/$TOOL/server.log)"
else
  echo "$TOOL configured. Run: python3 $REPO/$TOOL/server.py  -> http://127.0.0.1:$PORT"
fi
