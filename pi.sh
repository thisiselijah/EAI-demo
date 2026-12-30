#!/usr/bin/env bash
# pi.sh：在自己的電腦上，透過 ssh 開啟 / 關閉樹莓派上的 demo 服務（raspberry/server.py）
#
#   ./pi.sh start                                  # 用預設權重（nas-p2_l11_128）啟動，等到可以用才回來
#   ./pi.sh start --weights nas-p12_l10_128 --reset  # start 後面的參數照傳給 server.py
#   ./pi.sh stop                                   # 關閉（server 會先叫 worker 收尾）
#   ./pi.sh restart [server 參數...]
#   ./pi.sh status                                 # 有沒有在跑、用哪個權重、WebSocket 位址
#   ./pi.sh log                                    # 持續看 server 的輸出（Ctrl+C 離開，服務不受影響）
#   ./pi.sh sync                                   # 把這個 repo 複製到樹莓派（不含 .git 和學過的狀態）
#   ./pi.sh model                                  # 樹莓派上有哪些模型、各自學過哪些物件、正在用哪一個
#   ./pi.sh model nas-p12_l10_128 [server 參數...]   # 換成這個模型（重啟服務）
#   ./pi.sh address                                # 目前連哪一台樹莓派
#   ./pi.sh address 192.168.0.42                   # 改連這台（存在 .pi-address，client.sh 也用）；可以寫 user@host
#   ./pi.sh teacher                                # 自動標記用哪一台 Jetson
#   ./pi.sh teacher 172.20.10.3                    # 用這台（存在 .jetson-address，jetson.sh 也用），下次 start 生效
#   ./pi.sh teacher off                            # 不用 Jetson（關掉自動標記）
#
# 環境變數：
#   PI          ssh 目標，會蓋過 .pi-address；都沒有時是 caatlab@172.20.10.2
#   PI_DEMO     樹莓派上 EAI-demo 的位置，預設 ~/EAI-demo
#   PI_PROJECT  樹莓派上 EAI-project 的位置，預設 ~/EAI-project
#
# server 用 setsid nohup 在背景跑，ssh 斷線也不會停；輸出寫到樹莓派的 ~/eai-demo-server.log。

set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
CONF="$HERE/.pi-address"
JETSON_CONF="$HERE/.jetson-address"
TEACHER_PORT=8770
DEFAULT_PI="caatlab@172.20.10.2"
if [ -n "${PI:-}" ]; then
  PI_FROM="環境變數 PI"
elif [ -s "$CONF" ]; then
  PI="$(head -1 "$CONF")"; PI_FROM=".pi-address"
else
  PI="$DEFAULT_PI"; PI_FROM="預設"
fi
PI_DEMO="${PI_DEMO:-~/EAI-demo}"
PI_PROJECT="${PI_PROJECT:-~/EAI-project}"
LOG='~/eai-demo-server.log'
# 只比對 python 本身（命令列開頭是 python 的路徑），不會比對到 uv 或執行這段指令的 shell
MATCH='^[^ ]*python[0-9.]* raspberry/server\.py'

remote() { ssh -o ConnectTimeout=8 "$PI" "$@"; }

usage() { sed -n '2,24p' "$0" | sed 's/^# \{0,1\}//'; exit "${1:-0}"; }

# .jetson-address 裡的 Jetson 服務位址；沒有設定就是空的
teacher_url() {
  local j
  [ -s "$JETSON_CONF" ] || return 0
  j="$(head -1 "$JETSON_CONF")"
  echo "http://${j#*@}:${TEACHER_PORT}"
}

cmd_status() {
  remote "MATCH='$MATCH' LOG=$LOG bash -s" <<'EOF'
pid=$(pgrep -f "$MATCH" | head -1 || true)
if [ -z "$pid" ]; then
  echo "服務沒有在跑"
  exit 3
fi
args=$(tr '\0' ' ' < /proc/$pid/cmdline | sed -e 's/^[^ ]* raspberry\/server.py *//' -e 's/ *$//')
echo "服務在跑：pid ${pid}，啟動參數：${args:-（預設）}"
grep -a "WebSocket：" "$LOG" | tail -1 | sed 's/^.*WebSocket：/WebSocket：/'
grep -av '^\[W' "$LOG" | grep -a "狀態\|就緒\|學完\|OOM\|失敗" | tail -3
EOF
}

cmd_start() {
  local args="" a url given=0
  for a in "$@"; do
    args+=" $(printf '%q' "$a")"
    case "$a" in --teacher|--teacher=*) given=1 ;; esac
  done
  url="$(teacher_url)"
  if [ -n "$url" ] && [ "$given" = 0 ]; then args+=" --teacher $(printf '%q' "$url")"; fi
  remote "MATCH='$MATCH' LOG=$LOG DEMO=$PI_DEMO PROJECT=$PI_PROJECT ARGS='$args' bash -s" <<'EOF'
set -e
export PATH="$HOME/.local/bin:$PATH"
if pid=$(pgrep -f "$MATCH" | head -1) && [ -n "$pid" ]; then
  echo "服務已經在跑（pid ${pid}），要換設定請用 restart"
  exit 0
fi
cd "$DEMO"
# 一定要 --extra remat，否則 uv 會把 Rockmate 從 EAI-project 的環境移掉
eval "setsid nohup uv run -q --project \"$PROJECT\" --extra remat --with 'websockets>=14' \
  python raspberry/server.py $ARGS > $LOG 2>&1 < /dev/null &"
echo "啟動中（第一次用某個權重要先建 Rockmate 排程，可能要幾分鐘）…"
for i in $(seq 1 900); do
  sleep 1
  if grep -aq "worker 就緒" $LOG; then
    grep -av '^\[W' $LOG | grep -a "worker 就緒" | tail -1
    grep -a "WebSocket：" $LOG | tail -1 | sed 's/^.*WebSocket：/WebSocket：/'
    exit 0
  fi
  if ! pgrep -f "$MATCH" > /dev/null && [ "$i" -gt 5 ]; then
    echo "server 結束了，最後的輸出："
    grep -av '^\[W' $LOG | tail -15
    exit 1
  fi
  if grep -aq "狀態 error" $LOG; then
    grep -av '^\[W' $LOG | tail -10
    exit 1
  fi
done
echo "15 分鐘還沒就緒，看 ./pi.sh log"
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
# server 會叫 worker 收尾；worker 正在學習時最多等 5 秒才強制結束
for i in $(seq 1 30); do
  sleep 0.5
  pgrep -f "$MATCH" > /dev/null || { echo "已關閉"; break; }
done
if pgrep -f "$MATCH" > /dev/null; then
  echo "15 秒內沒有結束，強制關閉"
  pkill -KILL -f "$MATCH" || true
fi
# 萬一 worker 留下來（server 被強制關閉時）
if w=$(pgrep -f "raspberry/worker\.py" || true) && [ -n "$w" ]; then
  kill -TERM $w 2>/dev/null || true
fi
EOF
}

cmd_log() { remote "tail -n 40 -f $LOG" | grep --line-buffered -av '^\[W'; }

cmd_sync() {
  local dest="${PI_DEMO#\~/}"  # rsync 的遠端路徑本來就從 home 算起
  rsync -a --exclude .git --exclude __pycache__ --exclude .DS_Store --exclude 'raspberry/state' \
    --exclude 'jetson/models' \
    "$HERE/" "${PI}:${dest}/"
  echo "已同步到 ${PI}:${PI_DEMO}（正在跑的服務要 restart 才會用到新的程式）"
}

cmd_model() {
  if [ $# -gt 0 ]; then
    local name="$1"; shift
    cmd_stop
    cmd_start --weights "$name" "$@"
    return
  fi
  remote "MATCH='$MATCH' DEMO=$PI_DEMO PROJECT=$PI_PROJECT bash -s" <<'EOF'
running=""
if pid=$(pgrep -f "$MATCH" | head -1) && [ -n "$pid" ]; then
  running=$(tr '\0' '\n' < /proc/$pid/cmdline \
    | awk 'w {print; exit} /^--weights$/ {w=1} /^--weights=/ {sub(/^--weights=/, ""); print; exit}')
  running=${running:-nas-p2_l11_128}  # server.py 的預設
fi
"$PROJECT/.venv/bin/python" - "$PROJECT/weights" "$DEMO/raspberry/state" "$running" <<'PY'
import sys, time
from pathlib import Path
import torch

weights, state_dir = Path(sys.argv[1]), Path(sys.argv[2])
sys.path.insert(0, str(state_dir.parent))
from objects import Registry
running = Path(sys.argv[3]).name.removesuffix(".pth") if sys.argv[3] else ""
cats = ["插頭轉接器", "手機", "剪刀", "燈泡", "罐子", "眼鏡", "球", "麥克筆", "杯子", "遙控器"]
pths = sorted(weights.glob("*.pth"))
if not pths:
    sys.exit(f"{weights} 裡沒有 .pth")
for p in pths:
    mark = "▶" if p.stem == running else " "
    print(f"{mark} {p.stem}（{p.stat().st_size / 2**20:.0f} MB）")
    st = state_dir / f"{p.stem}.pt"
    if not st.exists():
        print("    學過的狀態：沒有（從原本的 .pth 開始）")
        continue
    d = torch.load(st, map_location="cpu", weights_only=False, mmap=True)
    learned = d.get("learned", [])
    when = time.strftime("%m-%d %H:%M", time.localtime(st.stat().st_mtime))
    print(f"    學過的狀態：{when} 更新，{len(learned)} 個物件，buffer {d['buffer']['size']} 筆")
    if learned:
        try:  # 自動標記取的、使用者改的名稱
            names = Registry(state_dir / f"{p.stem}.objects.npz").names
        except Exception:  # noqa: BLE001  檔案壞了就用預設名稱
            names = {}
        print("    " + "、".join(names.get(l) or f"o{l + 1} {cats[l // 5]} #{l % 5 + 1}" for l in learned))
print("▶ 正在用" if running else "（服務沒有在跑）")
PY
EOF
}

cmd_address() {
  if [ $# -eq 0 ]; then
    echo "${PI}（${PI_FROM}）"
    return
  fi
  local addr="$1"
  [[ "$addr" == *@* ]] || addr="${PI%%@*}@${addr}"  # 只給 IP 或主機名稱時，沿用目前的使用者名稱
  echo "$addr" > "$CONF"
  echo "已設定：${addr}（存在 .pi-address）"
  if ssh -o ConnectTimeout=5 -o BatchMode=yes "$addr" true 2>/dev/null; then
    echo "ssh 連得上"
  else
    echo "注意：ssh 現在連不上 ${addr}（樹莓派沒開、不在同一個網路，或還沒設定 ssh 金鑰）"
  fi
  if [ "$PI_FROM" = "環境變數 PI" ]; then
    echo "注意：環境變數 PI=${PI} 還在，會蓋過這個設定"
  fi
}

cmd_teacher() {
  local url
  if [ $# -gt 0 ]; then
    if [ "$1" = off ]; then
      rm -f "$JETSON_CONF"
      echo "已關掉自動標記（restart 後生效）"
      return
    fi
    "$HERE/jetson.sh" address "$1"
    echo "樹莓派的服務要 restart 才會用到"
  fi
  url="$(teacher_url)"
  if [ -z "$url" ]; then
    echo "沒有設定 Jetson，自動標記是關的（./pi.sh teacher <Jetson 的 IP> 打開）"
    return
  fi
  echo "老師服務：${url}"
  if curl -fsS -m 5 "${url}/health" 2>/dev/null; then
    echo "  ← 連得上"
  else
    echo "注意：現在連不上（用 ./jetson.sh status 看）；樹莓派會定期重試"
  fi
}

case "${1:-}" in
  start)   shift; cmd_start "$@" ;;
  stop)    cmd_stop ;;
  restart) shift; cmd_stop; cmd_start "$@" ;;
  status)  cmd_status ;;
  log)     cmd_log ;;
  sync)    cmd_sync ;;
  model)   shift; cmd_model "$@" ;;
  address) shift; cmd_address "$@" ;;
  teacher) shift; cmd_teacher "$@" ;;
  -h|--help|help) usage ;;
  *) usage 1 ;;
esac
