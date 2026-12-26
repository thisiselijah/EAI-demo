#!/usr/bin/env bash
# demo.sh：總入口，一次開 / 關三個地方的服務：Jetson（老師）、樹莓派（模型）、這台電腦（網頁）
#
#   ./demo.sh start                             # 三個都開，好了就打開瀏覽器；已經在跑的不會重開
#   ./demo.sh start --weights nas-p12_l10_128   # 其他參數照傳給樹莓派的 server.py
#   ./demo.sh start --port 9000 --no-open       # 換網頁的埠、不打開瀏覽器
#   ./demo.sh stop                              # 三個都關
#   ./demo.sh restart [和 start 相同的參數]
#   ./demo.sh status
#
# 只想開關其中一個：./jetson.sh、./pi.sh、./client.sh。位址也在前兩支設定（address）。
# Jetson 開不起來時仍會繼續，只是新物件要自己取名；樹莓派開不起來就停在那裡，不開網頁。

set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
CLIENT_LOG="$HERE/.client.log"
CLIENT_MATCH="^[^ ]*[Pp]ython[0-9.]* $HERE/client/serve\.py"  # 不管是這支還是 client.sh 開的都認得

usage() { sed -n '2,12p' "$0" | sed 's/^# \{0,1\}//'; exit "${1:-0}"; }

# 執行指令，每行輸出前面加上是哪一台；結束碼照原本的
tagged() {
  local tag="$1" line; shift
  "$@" 2>&1 | while IFS= read -r line || [ -n "$line" ]; do printf '[%s] %s\n' "$tag" "$line"; done
}

client_pid() { pgrep -f "$CLIENT_MATCH" | head -1 || true; }

start_client() {
  local pid url
  pid="$(client_pid)"
  if [ -n "$pid" ]; then
    echo "網頁已經開著（pid ${pid}）"
    return
  fi
  nohup "$HERE/client.sh" "$@" > "$CLIENT_LOG" 2>&1 < /dev/null &
  pid=$!
  for _ in $(seq 1 20); do
    sleep 0.5
    if ! kill -0 "$pid" 2>/dev/null; then
      cat "$CLIENT_LOG"
      return 1
    fi
    url="$(sed -n 's/^client 網頁：//p' "$CLIENT_LOG")"
    if [ -n "$url" ] && curl -fs -m 2 -o /dev/null "$url"; then  # 真的有回應才算開好
      echo "$url"
      return
    fi
  done
  echo "網頁沒有開起來，看 ${CLIENT_LOG}"
  return 1
}

stop_client() {
  local pids
  pids="$(pgrep -f "$CLIENT_MATCH" || true)"
  if [ -z "$pids" ]; then echo "網頁沒有開"; return; fi
  kill $pids
  echo "已關閉"
}

cmd_start() {
  local pi_args=() client_args=() jetson=0 pi=0 jp pp
  while [ $# -gt 0 ]; do
    case "$1" in
      --port) [ $# -ge 2 ] || { echo "--port 後面要給埠"; exit 1; }
              client_args+=(--port "$2"); shift 2 ;;
      --no-open) client_args+=(--no-open); shift ;;
      *) pi_args+=("$1"); shift ;;
    esac
  done
  # 兩台同時開；樹莓派會定期找 Jetson，不用等它
  # ${a[@]+"${a[@]}"}：macOS 的 bash 3.2 在 set -u 下展開空陣列會出錯
  tagged Jetson "$HERE/jetson.sh" start & jp=$!
  tagged 樹莓派 "$HERE/pi.sh" start ${pi_args[@]+"${pi_args[@]}"} & pp=$!
  wait "$jp" || jetson=$?
  wait "$pp" || pi=$?
  if [ "$pi" != 0 ]; then
    echo "樹莓派的服務沒有開起來，網頁先不開。Jetson 如果開了會繼續跑，要關用 ./demo.sh stop"
    exit 1
  fi
  tagged 網頁 start_client ${client_args[@]+"${client_args[@]}"} || exit 1
  if [ "$jetson" != 0 ]; then
    echo "注意：Jetson 沒有開起來，其他功能照常，新物件要自己取名。修好後跑 ./jetson.sh start，會自動接上"
    return
  fi
  echo "三個服務都開了，結束時用 ./demo.sh stop"
}

cmd_stop() {
  local jp pp bad=0
  tagged 網頁 stop_client || bad=1
  tagged 樹莓派 "$HERE/pi.sh" stop & pp=$!
  tagged Jetson "$HERE/jetson.sh" stop & jp=$!
  wait "$pp" || { bad=1; echo "注意：樹莓派的服務可能還開著"; }
  wait "$jp" || { bad=1; echo "注意：Jetson 的服務可能還開著"; }
  return "$bad"
}

cmd_status() {
  local pid
  tagged Jetson "$HERE/jetson.sh" status || true
  tagged 樹莓派 "$HERE/pi.sh" status || true
  pid="$(client_pid)"
  if [ -n "$pid" ]; then
    echo "[網頁] 開著：pid ${pid}"
  else
    echo "[網頁] 沒有開"
  fi
}

case "${1:-}" in
  start)   shift; cmd_start "$@" ;;
  stop)    cmd_stop ;;
  restart) shift; cmd_stop; cmd_start "$@" ;;
  status)  cmd_status ;;
  -h|--help|help) usage ;;
  *) usage 1 ;;
esac
