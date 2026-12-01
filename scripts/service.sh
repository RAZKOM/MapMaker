#!/usr/bin/env sh
# Keep MapMaker running in the background and start it at login.
#
#   scripts/service.sh install     set up .venv, then install and start the services
#   scripts/service.sh restart     after editing .env or pulling new code
#   scripts/service.sh status
#   scripts/service.sh logs
#   scripts/service.sh uninstall
#
# macOS uses launchd agents (~/Library/LaunchAgents), Linux uses systemd user units.
# The web server is always installed. The Telegram bot is installed only when
# TELEGRAM_BOT_TOKEN is set in .env; run "install" again after adding it.
set -e
ROOT=$(cd "$(dirname "$0")/.." && pwd)
cd "$ROOT"
OS=$(uname -s)
PY="$ROOT/.venv/bin/python"

has_bot() { grep -Eq '^TELEGRAM_BOT_TOKEN=.+' .env 2>/dev/null; }

# ---------------------------------------------------------------- macOS
AGENTS="$HOME/Library/LaunchAgents"
LOGS="$HOME/Library/Logs/MapMaker"
DOMAIN="gui/$(id -u)"

mac_plist() {  # name, then the arguments after the python executable
  name=$1; shift
  {
    printf '%s\n' '<?xml version="1.0" encoding="UTF-8"?>' \
      '<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">' \
      '<plist version="1.0"><dict>' \
      "  <key>Label</key><string>com.mapmaker.$name</string>" \
      "  <key>WorkingDirectory</key><string>$ROOT</string>" \
      '  <key>ProgramArguments</key><array>' "    <string>$PY</string>"
    for a in "$@"; do printf '    <string>%s</string>\n' "$a"; done
    printf '%s\n' '  </array>' \
      '  <key>EnvironmentVariables</key><dict><key>PYTHONUNBUFFERED</key><string>1</string></dict>' \
      '  <key>RunAtLoad</key><true/>' '  <key>KeepAlive</key><true/>' '  <key>ThrottleInterval</key><integer>20</integer>' \
      "  <key>StandardOutPath</key><string>$LOGS/$name.log</string>" \
      "  <key>StandardErrorPath</key><string>$LOGS/$name.log</string>" \
      '</dict></plist>'
  } > "$AGENTS/com.mapmaker.$name.plist"
}

mac_stop() { launchctl bootout "$DOMAIN/com.mapmaker.$1" 2>/dev/null || true; }
mac_start() {
  launchctl bootstrap "$DOMAIN" "$AGENTS/com.mapmaker.$1.plist" 2>/dev/null ||
    launchctl load -w "$AGENTS/com.mapmaker.$1.plist"
}

mac_install() {
  mkdir -p "$AGENTS" "$LOGS"
  mac_stop server; mac_stop bot
  mac_plist server run.py
  mac_start server
  if has_bot; then mac_plist bot -m bots.telegram_bot; mac_start bot; else rm -f "$AGENTS/com.mapmaker.bot.plist"; fi
}

mac_uninstall() {
  mac_stop server; mac_stop bot
  rm -f "$AGENTS/com.mapmaker.server.plist" "$AGENTS/com.mapmaker.bot.plist"
}

mac_status() {
  for n in server bot; do
    if launchctl print "$DOMAIN/com.mapmaker.$n" >/dev/null 2>&1; then
      echo "$n: $(launchctl print "$DOMAIN/com.mapmaker.$n" | awk '/^[[:space:]]*state =/ {print $3; exit}')"
    else
      echo "$n: not installed"
    fi
  done
}

# ---------------------------------------------------------------- Linux
UNITS="$HOME/.config/systemd/user"

linux_unit() {  # name, description, then the arguments after the python executable
  name=$1; desc=$2; shift 2
  cat > "$UNITS/mapmaker-$name.service" <<EOF
[Unit]
Description=$desc
After=network-online.target

[Service]
WorkingDirectory=$ROOT
ExecStart=$PY $*
Environment=PYTHONUNBUFFERED=1
Restart=always
RestartSec=10

[Install]
WantedBy=default.target
EOF
}

linux_install() {
  mkdir -p "$UNITS"
  linux_unit server "MapMaker web server" run.py
  systemctl --user daemon-reload
  systemctl --user enable --now mapmaker-server.service
  if has_bot; then
    linux_unit bot "MapMaker Telegram bot" -m bots.telegram_bot
    systemctl --user daemon-reload
    systemctl --user enable --now mapmaker-bot.service
  else
    systemctl --user disable --now mapmaker-bot.service 2>/dev/null || true
    rm -f "$UNITS/mapmaker-bot.service"
  fi
  echo "To keep it running while you are logged out: sudo loginctl enable-linger $(id -un)"
}

linux_uninstall() {
  systemctl --user disable --now mapmaker-server.service mapmaker-bot.service 2>/dev/null || true
  rm -f "$UNITS/mapmaker-server.service" "$UNITS/mapmaker-bot.service"
  systemctl --user daemon-reload
}

# ---------------------------------------------------------------- commands
port() { sed -n 's/^MAPMAKER_PORT=//p' .env 2>/dev/null | tail -1 | grep . || echo 8642; }

case "${1:-}" in
  install)
    ./run.sh --setup
    if [ "$OS" = Darwin ]; then mac_install; else linux_install; fi
    echo "MapMaker is running at http://localhost:$(port)"
    has_bot && echo "Telegram bot is running." || echo "Telegram bot not installed (no TELEGRAM_BOT_TOKEN in .env)."
    ;;
  restart)
    if [ "$OS" = Darwin ]; then mac_install; else systemctl --user restart mapmaker-server.service; has_bot && systemctl --user restart mapmaker-bot.service; fi
    echo "Restarted."
    ;;
  status)
    if [ "$OS" = Darwin ]; then mac_status; else systemctl --user --no-pager status mapmaker-server.service mapmaker-bot.service 2>&1 | grep -E '●|Active:' || true; fi
    ;;
  logs)
    if [ "$OS" = Darwin ]; then tail -n 40 "$LOGS"/*.log 2>/dev/null || echo "No logs yet."; else journalctl --user -u 'mapmaker-*' -n 60 --no-pager; fi
    ;;
  uninstall)
    if [ "$OS" = Darwin ]; then mac_uninstall; else linux_uninstall; fi
    echo "Services removed. The MapMaker folder itself is untouched."
    ;;
  *)
    sed -n '2,12p' "$0" | sed 's/^# \{0,1\}//'
    exit 1
    ;;
esac
