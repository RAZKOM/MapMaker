#!/bin/sh
# Advertise this computer as <name>.local on the local network (mDNS / Bonjour).
#
#   scripts/mdns_alias.sh map 8642     ->  http://map.local:8642
#
# Normally started for you by scripts/service.sh when MAPMAKER_LOCAL_NAME is set in .env.
# Re-registers by itself if the computer's address changes. macOS uses the built-in dns-sd;
# Linux needs avahi-utils (avahi-publish).
NAME=${1:?usage: mdns_alias.sh <name> [port]}
PORT=${2:-8642}
CHILD=""
trap '[ -n "$CHILD" ] && kill "$CHILD" 2>/dev/null; exit 0' INT TERM

current_ip() {
  if [ "$(uname -s)" = Darwin ]; then
    ipconfig getifaddr "$(route -n get default 2>/dev/null | awk '/interface:/ {print $2}')" 2>/dev/null
  else
    ip route get 1.1.1.1 2>/dev/null | awk '{for (i = 1; i <= NF; i++) if ($i == "src") print $(i + 1)}'
  fi
}

while :; do
  IP=$(current_ip)
  if [ -n "$IP" ]; then
    echo "advertising $NAME.local -> $IP (port $PORT)"
    if [ "$(uname -s)" = Darwin ]; then
      dns-sd -P "MapMaker" _http._tcp local "$PORT" "$NAME.local" "$IP" >/dev/null 2>&1 &
    else
      avahi-publish -a -R "$NAME.local" "$IP" >/dev/null 2>&1 &
    fi
    CHILD=$!
    while kill -0 "$CHILD" 2>/dev/null && [ "$(current_ip)" = "$IP" ]; do sleep 30; done
    kill "$CHILD" 2>/dev/null
    CHILD=""
  fi
  sleep 5
done
