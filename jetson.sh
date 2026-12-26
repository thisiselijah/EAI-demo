#!/usr/bin/env bash
# jetson.sh：在自己的電腦上，透過 ssh 開啟 / 關閉 Jetson 上的老師服務（jetson/teacher_server.py）
#
#   ./jetson.sh start                 # 啟動，等到可以用才回來；後面的參數照傳給 teacher_server.py
#   ./jetson.sh stop
#   ./jetson.sh restart
#   ./jetson.sh status                # 有沒有在跑、位址、還剩多少記憶體
#   ./jetson.sh log                   # 持續看輸出（Ctrl+C 離開，服務不受影響）
#   ./jetson.sh sync                  # 把 teacher_server.py、bench.sh 複製過去（不動 Jetson 上的 models/）
#   ./jetson.sh address               # 目前連哪一台 Jetson
#   ./jetson.sh address 172.20.10.3   # 改連這台（存在 .jetson-address，pi.sh 也用）；可以寫 user@host
#
# 環境變數：
#   JETSON        ssh 目標，會蓋過 .jetson-address；都沒有時是 cadlab@172.20.10.3
#   JETSON_DIR    Jetson 上的位置，預設 ~/eai-teacher
#   JETSON_MODEL  用哪個模型，預設 models/pe-core-s16
#
# 服務用 setsid nohup 在背景跑，ssh 斷線也不會停；輸出寫到 Jetson 的 ~/eai-teacher/server.log。
# 第一次要先準備模型，見 jetson/README.md。

set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
CONF="$HERE/.jetson-address"
DEFAULT_JETSON="cadlab@172.20.10.3"
if [ -n "${JETSON:-}" ]; then
  JETSON_FROM="環境變數 JETSON"
elif [ -s "$CONF" ]; then
  JETSON="$(head -1 "$CONF")"; JETSON_FROM=".jetson-address"
else
  JETSON="$DEFAULT_JETSON"; JETSON_FROM="預設"
fi
JETSON_DIR="${JETSON_DIR:-~/eai-teacher}"
JETSON_MODEL="${JETSON_MODEL:-models/pe-core-s16}"
PORT=8770
# 只比對 python 本身（命令列開頭是 python 的路徑），不會比對到執行這段指令的 shell
MATCH='^[^ ]*python[0-9.]* teacher_server\.py'

remote() { ssh -o ConnectTimeout=8 "$JETSON" "$@"; }

usage() { sed -n '2,20p' "$0" | sed 's/^# \{0,1\}//'; exit "${1:-0}"; }

cmd_status() {
  remote "MATCH='$MATCH' bash -s" <<'EOF' || return $?
pid=$(pgrep -f "$MATCH" | head -1 || true)
if [ -z "$pid" ]; then
  echo "服務沒有在跑"
  exit 3
fi
echo "服務在跑：pid ${pid}，$(tr '\0' ' ' < /proc/$pid/cmdline)"
awk '/VmRSS/{printf "服務用了 %d MiB", $2/1024}' /proc/$pid/status
awk '/MemAvailable/{printf "，還有 %d MiB 可用\n", $2/1024}' /proc/meminfo
EOF
  if curl -fsS -m 5 "http://${JETSON#*@}:${PORT}/health" 2>/dev/null; then
    echo "  ← http://${JETSON#*@}:${PORT}"
  else
    echo "注意：從這台電腦連不上 http://${JETSON#*@}:${PORT}（正在載入，或正在算上一段畫面）"
  fi
}

cmd_start() {
  local args a
  args="--model $(printf '%q' "$JETSON_MODEL")"
  for a in "$@"; do args+=" $(printf '%q' "$a")"; done
  remote "MATCH='$MATCH' DIR=$JETSON_DIR ARGS='$args' bash -s" <<'EOF'
set -e
if pid=$(pgrep -f "$MATCH" | head -1) && [ -n "$pid" ]; then
  echo "服務已經在跑（pid ${pid}），要換設定請用 restart"
  exit 0
fi
cd "$DIR"
# 沒有 PYTHONIOENCODING 的話，Python 3.6 在 ssh 裡印中文會出錯
eval "PYTHONIOENCODING=utf-8 setsid nohup python3 teacher_server.py $ARGS > server.log 2>&1 < /dev/null &"
echo "啟動中（載入模型）…"
for i in $(seq 1 120); do
  sleep 1
  if grep -aq "就緒" server.log; then
    grep -a "就緒" server.log | tail -1
    exit 0
  fi
  if ! pgrep -f "$MATCH" > /dev/null; then
    echo "服務結束了，最後的輸出："
    tail -15 server.log
    exit 1
  fi
done
echo "2 分鐘還沒就緒，看 ./jetson.sh log"
exit 1
EOF
}

cmd_stop() {
  remote "MATCH='$MATCH' bash -s" <<'EOF'
pids=$(pgrep -f "$MATCH" || true)
if [ -z "$pids" ]; then
  echo "服務沒有在跑"
  exit 0
fi
kill -TERM $pids
for i in $(seq 1 20); do
  sleep 0.5
  pgrep -f "$MATCH" > /dev/null || { echo "已關閉"; exit 0; }
done
echo "10 秒內沒有結束，強制關閉"
pkill -KILL -f "$MATCH" || true
EOF
}

cmd_log() { remote "tail -n 40 -f $JETSON_DIR/server.log"; }

cmd_sync() {
  local dest="${JETSON_DIR#\~/}"  # rsync 的遠端路徑本來就從 home 算起
  # 只複製這兩個檔案，不加 --delete：models/ 裡的 engine 要在 Jetson 上重建 15 分鐘
  rsync -a "$HERE/jetson/teacher_server.py" "$HERE/jetson/bench.sh" "${JETSON}:${dest}/"
  echo "已同步到 ${JETSON}:${JETSON_DIR}（正在跑的服務要 restart 才會用到新的程式）"
}

cmd_address() {
  if [ $# -eq 0 ]; then
    echo "${JETSON}（${JETSON_FROM}）"
    return
  fi
  local addr="$1"
  if ! [[ "$addr" =~ ^([A-Za-z0-9._-]+@)?[A-Za-z0-9._-]+$ ]]; then
    echo "位址要像 172.20.10.3 或 cadlab@172.20.10.3（不要加 http:// 和埠）"
    exit 1
  fi
  [[ "$addr" == *@* ]] || addr="${JETSON%%@*}@${addr}"  # 只給 IP 或主機名稱時，沿用目前的使用者名稱
  echo "$addr" > "$CONF"
  echo "已設定：${addr}（存在 .jetson-address）"
  if ssh -o ConnectTimeout=5 -o BatchMode=yes "$addr" true 2>/dev/null; then
    echo "ssh 連得上"
  else
    echo "注意：ssh 現在連不上 ${addr}（Jetson 沒開、不在同一個網路，或還沒設定 ssh 金鑰）"
  fi
  if [ "$JETSON_FROM" = "環境變數 JETSON" ]; then
    echo "注意：環境變數 JETSON=${JETSON} 還在，會蓋過這個設定"
  fi
}

case "${1:-}" in
  start)   shift; cmd_start "$@" ;;
  stop)    cmd_stop ;;
  restart) shift; cmd_stop; cmd_start "$@" ;;
  status)  cmd_status ;;
  log)     cmd_log ;;
  sync)    cmd_sync ;;
  address) shift; cmd_address "$@" ;;
  -h|--help|help) usage ;;
  *) usage 1 ;;
esac
