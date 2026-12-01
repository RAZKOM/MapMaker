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
# The web server is always installed. Two extras follow .env; run "install" again after changing it:
#   TELEGRAM_BOT_TOKEN=...     also runs the Telegram bot
#   MAPMAKER_LOCAL_NAME=map    also advertises this computer as map.local on the network
set -e
ROOT=$(cd "$(dirname "$0")/.." && pwd)
cd "$ROOT"
OS=$(uname -s)
PY="$ROOT/.venv/bin/python"

setting() { sed -n "s/^$1=//p" .env 2>/dev/null | tail -1 | tr -d ' \r'; }
has_bot() { [ -n "$(setting TELEGRAM_BOT_TOKEN)" ]; }
local_name() { setting MAPMAKER_LOCAL_NAME | sed 's/\.local$//'; }
port() { p=$(setting MAPMAKER_PORT); echo "${p:-8642}"; }

# ---------------------------------------------------------------- macOS
AGENTS="$HOME/Library/LaunchAgents"
LOGS="$HOME/Library/Logs/MapMaker"
DOMAIN="gui/$(id -u)"

mac_plist() {  # name, then the full command line
  name=$1; shift
  {
    printf '%s\n' '<?xml version="1.0" encoding="UTF-8"?>' \
      '<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">' \
      '<plist version="1.0"><dict>' \
      "  <key>Label</key><string>com.mapmaker.$name</string>" \
      "  <key>WorkingDirectory</key><string>$ROOT</string>" \
      '  <key>ProgramArguments</key><array>'
    for a in "$@"; do printf '    <string>%s</string>\n' "$a"; done
    printf '%s\n' '  </array>' \
      '  <key>EnvironmentVariables</key><dict><key>PYTHONUNBUFFERED</key><string>1</string></dict>' \
      '  <key>RunAtLoad</key><true/>' '  <key>KeepAlive</key><true/>' '  <key>ThrottleInterval</key><integer>20</integer>' \
      "  <key>StandardOutPath</key><string>$LOGS/$name.log</string>" \
      "  <key>StandardErrorPath</key><string>$LOGS/$name.log</string>" \
      '</dict></plist>'
  } > "$AGENTS/com.mapmaker.$name.plist"
}

mac_stop() {
  launchctl bootout "$DOMAIN/com.mapmaker.$1" 2>/dev/null || return 0
  # bootout returns before the process has gone; starting again too early fails
  i=0
  while launchctl print "$DOMAIN/com.mapmaker.$1" >/dev/null 2>&1 && [ $i -lt 30 ]; do sleep 0.5; i=$((i + 1)); done
}
mac_start() {
  launchctl bootstrap "$DOMAIN" "$AGENTS/com.mapmaker.$1.plist" 2>/dev/null ||
    launchctl load -w "$AGENTS/com.mapmaker.$1.plist"
}
mac_optional() {  # name, wanted (yes/no), then the full command line
  name=$1; wanted=$2; shift 2
  if [ "$wanted" = yes ]; then mac_plist "$name" "$@"; mac_start "$name"; else rm -f "$AGENTS/com.mapmaker.$name.plist"; fi
}

mac_install() {
  mkdir -p "$AGENTS" "$LOGS"
  for n in server bot mdns; do mac_stop $n; done
  mac_plist server "$PY" run.py
  mac_start server
  mac_optional bot "$(has_bot && echo yes || echo no)" "$PY" -m bots.telegram_bot
  mac_optional mdns "$([ -n "$(local_name)" ] && echo yes || echo no)" /bin/sh "$ROOT/scripts/mdns_alias.sh" "$(local_name)" "$(port)"
}

mac_uninstall() {
  for n in server bot mdns; do mac_stop $n; rm -f "$AGENTS/com.mapmaker.$n.plist"; done
}

mac_status() {
  for n in server bot mdns; do
    if launchctl print "$DOMAIN/com.mapmaker.$n" >/dev/null 2>&1; then
      echo "$n: $(launchctl print "$DOMAIN/com.mapmaker.$n" | awk '/^[[:space:]]*state =/ {print $3; exit}')"
    else
      echo "$n: not installed"
    fi
  done
}

# ---------------------------------------------------------------- Linux
UNITS="$HOME/.config/systemd/user"

linux_unit() {  # name, description, then the full command line
  name=$1; desc=$2; shift 2
  cat > "$UNITS/mapmaker-$name.service" <<EOF
[Unit]
Description=$desc
After=network-online.target

[Service]
WorkingDirectory=$ROOT
ExecStart=$*
Environment=PYTHONUNBUFFERED=1
Restart=always
RestartSec=10

[Install]
WantedBy=default.target
EOF
}
linux_optional() {  # name, wanted (yes/no), description, then the full command line
  name=$1; wanted=$2; shift 2
  if [ "$wanted" = yes ]; then
    linux_unit "$name" "$@"
    systemctl --user daemon-reload
    systemctl --user enable mapmaker-$name.service
    systemctl --user restart mapmaker-$name.service
  else
    systemctl --user disable --now mapmaker-$name.service 2>/dev/null || true
    rm -f "$UNITS/mapmaker-$name.service"
  fi
}

linux_install() {
  mkdir -p "$UNITS"
  linux_optional server yes "MapMaker web server" "$PY" run.py
  linux_optional bot "$(has_bot && echo yes || echo no)" "MapMaker Telegram bot" "$PY" -m bots.telegram_bot
  want_mdns=no
  if [ -n "$(local_name)" ]; then
    if command -v avahi-publish >/dev/null 2>&1; then want_mdns=yes; else echo "MAPMAKER_LOCAL_NAME needs avahi-utils (avahi-publish); skipped."; fi
  fi
  linux_optional mdns $want_mdns "MapMaker .local name" /bin/sh "$ROOT/scripts/mdns_alias.sh" "$(local_name)" "$(port)"
  echo "To keep it running while you are logged out: sudo loginctl enable-linger $(id -un)"
}

linux_uninstall() {
  for n in server bot mdns; do
    systemctl --user disable --now mapmaker-$n.service 2>/dev/null || true
    rm -f "$UNITS/mapmaker-$n.service"
  done
  systemctl --user daemon-reload
}

# ---------------------------------------------------------------- commands
case "${1:-}" in
  install|restart)
    [ "$1" = install ] && ./run.sh --setup
    if [ "$OS" = Darwin ]; then mac_install; else linux_install; fi
    echo "MapMaker is running at http://localhost:$(port)"
    [ -n "$(local_name)" ] && echo "On your network: http://$(local_name).local:$(port)"
    if has_bot; then echo "Telegram bot is running."; else echo "Telegram bot not installed (no TELEGRAM_BOT_TOKEN in .env)."; fi
    ;;
  status)
    if [ "$OS" = Darwin ]; then mac_status; else systemctl --user --no-pager status 'mapmaker-*' 2>&1 | grep -E '●|Active:' || echo "not installed"; fi
    ;;
  logs)
    if [ "$OS" = Darwin ]; then tail -n 40 "$LOGS"/*.log 2>/dev/null || echo "No logs yet."; else journalctl --user -u 'mapmaker-*' -n 60 --no-pager; fi
    ;;
  uninstall)
    if [ "$OS" = Darwin ]; then mac_uninstall; else linux_uninstall; fi
    echo "Services removed. The MapMaker folder itself is untouched."
    ;;
  *)
    sed -n '2,13p' "$0" | sed 's/^# \{0,1\}//'
    exit 1
    ;;
esac
