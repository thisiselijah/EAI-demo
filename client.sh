#!/usr/bin/env bash
# client.sh：在自己的電腦上開網頁 client，連到樹莓派（位址用 ./pi.sh address 設定）
#
#   ./client.sh               # 開 http://localhost:8000 並打開瀏覽器，Ctrl+C 結束
#   ./client.sh --port 9000   # 換網頁的埠
#   ./client.sh --no-open     # 不自動打開瀏覽器
#
# 網頁在 localhost 開，攝影機才能用。樹莓派端的服務用 ./pi.sh start 開。

set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
CONF="$HERE/.pi-address"
PI="${PI:-$( [ -s "$CONF" ] && head -1 "$CONF" || echo caatlab@172.20.10.3 )}"
HOST="${PI#*@}"
WS_PORT=8765
PORT=8000
OPEN=1

while [ $# -gt 0 ]; do
  case "$1" in
    --port) PORT="$2"; shift 2 ;;
    --no-open) OPEN=0; shift ;;
    -h|--help) sed -n '2,8p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) echo "不認得的參數：$1（看 ./client.sh --help）"; exit 1 ;;
  esac
done

PY="$(command -v python3 || command -v python || true)"
[ -n "$PY" ] || { echo "需要 python3"; exit 1; }

if "$PY" -c "import socket,sys; s=socket.socket(); sys.exit(s.connect_ex(('127.0.0.1', $PORT)) != 0)"; then
  echo "埠 $PORT 已經有人在用（可能 client 已經開著），換一個：./client.sh --port 9000"
  exit 1
fi
if ! "$PY" -c "import socket,sys; s=socket.socket(); s.settimeout(2); sys.exit(s.connect_ex(('$HOST', $WS_PORT)) != 0)"; then
  echo "注意：連不上 ws://$HOST:${WS_PORT}（樹莓派的服務沒開？用 ./pi.sh status 看）；網頁還是會開，服務開了會自動連上"
fi

URL="http://localhost:$PORT/?ws=ws://$HOST:$WS_PORT"
echo "client 網頁：$URL"
if [ "$OPEN" = 1 ]; then
  ( sleep 1
    if command -v open > /dev/null; then open "$URL"
    elif command -v xdg-open > /dev/null; then xdg-open "$URL" > /dev/null 2>&1
    fi ) &
fi
exec "$PY" "$HERE/client/serve.py" --port "$PORT"
