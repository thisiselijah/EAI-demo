#!/usr/bin/env python3
"""
server.py：樹莓派端的 WebSocket server，訊息格式照 ../PROTOCOL.md。

  server（這個 process，不限記憶體）  收發 WebSocket、解碼影像、量記憶體 / 溫度 / 時脈
  worker（raspberry/worker.py）       模型：辨識和 Learn mode，用
                                       systemd-run --user --scope -p MemoryMax=1G -p MemorySwapMax=0 啟動
兩邊用 pipe 傳 JSON。worker 被 OOM kill 時 server 還活著：送 learn_failed（reason "oom"），
重啟 worker（status loading），worker 從上一次學完存的狀態恢復。

量測：
  mem_mib       worker 所在 cgroup 的 memory.current，每 0.1 s 取樣，送出這 0.25 s 的最大值
                （--no-cgroup 時用 worker 的 VmRSS）
  mem_peak_mib  cgroup 的 memory.peak（或 VmHWM），worker 啟動以來
  temp_c        /sys/class/thermal/thermal_zone0/temp
  arm_mhz、throttled  vcgencmd，每秒一次
  cpu_pct       /proc/stat，四核加總

啟動（樹莓派上，~/EAI-project 和 ~/EAI-demo 並排；借用 EAI-project 的環境，要帶 --extra remat，
否則 uv 會把 Rockmate 移掉）：
  cd ~/EAI-demo
  uv run --project ~/EAI-project --extra remat --with "websockets>=14" python raspberry/server.py \\
      --weights nas-p2_l11_128
這裡只提供 WebSocket；網頁在自己的電腦上開（../client.sh）。

自動標記（選用）：加 --teacher http://<Jetson>:8770，把畫面交給 Jetson（../jetson/teacher_server.py）
拿名稱建議和特徵，再和 objects.py 記的已學物件比，判斷是新的還是學過的。Jetson 連不上時其他功能照常。
辨識時也會定期把最新的一張交給 Jetson，prediction 附上 gate（沒看過、背景…，見 PROTOCOL.md「沒看過和背景」）。

第一次用某個權重時會先建 Rockmate 排程（在 cgroup 外，存進 EAI-project 的 outputs/remat_cache），
之後直接載入。
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import http.client
import io
import json
import os
import re
import shutil
import signal
import socket
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

try:
    import numpy as np
    from PIL import Image
    from websockets.asyncio.server import broadcast, serve
    from websockets.exceptions import ConnectionClosed
except ImportError as err:  # pragma: no cover
    sys.exit(f"缺少套件（{err.name}）：用 uv run --project ~/EAI-project --extra remat --with \"websockets>=14\" 啟動")

from objects import BACKGROUND, NAME_MAX, Novelty, Registry, Window, clean_name

HERE = Path(__file__).resolve().parent

PROTOCOL = 1
NUM_CLASSES = 50
INPUT = 128
SAMPLE_S = 0.1  # 記憶體取樣間隔
SEND_EVERY = 3  # 每幾次取樣送一則 telemetry（≈ 0.3 s）
MAX_FRAMES = 300  # learn、identify 一次最多幾張（client 的上限也是 300）
MAX_SIDE = 4096  # 解碼前先擋掉太大的影像

# 自動標記
TEACHER_FRAMES = 8  # 一段畫面平均取幾張給 Jetson（每張約 0.33 s）
TEACHER_POLL_S = 5.0  # 多久檢查一次 Jetson 在不在
TEACHER_HEALTH_TIMEOUT_S = 4.0
TEACHER_LABEL_TIMEOUT_S = 10.0
TEACHER_RETRY_S = 60.0  # 補算特徵失敗後隔多久再試
PROPOSAL_EXPIRES_S = 120.0
# 名稱可以直接用的條件：第 1、2 名的相似度差，和單張投票同意第 1 名的比例。
# CORe50 的 150 段裡有 66% 符合，其中 97% 名稱是對的（門檻也是看這 150 段選的）
TRUST_MARGIN = 0.02
TRUST_AGREE = 0.5
UNNAMED = "未命名"

# 即時把關（平均幾張、換畫面和背景的門檻在 objects.py）
GATE_EVERY_S = 0.6  # 多久問一次 Jetson，一次一張（約 0.35 s）
GATE_MIN_FRAMES = 3  # 至少平均幾張才說「沒看過」。CORe50 舊物件換背景被誤說沒看過：1 張 45%、3 張 19%、5 張 10%
GATE_VALID_S = 5.0  # 結果超過多久就不附在 prediction 裡
GATE_GAP_S = 2.0  # client 停這麼久沒送畫面，就重新累積
GATE_TIMEOUT_S = 2.0  # 比 identify 短，Jetson 卡住時才不會讓 identify 等太久
GATE_RETRY_S = 3.0  # 失敗後隔多久再試

CATEGORIES = ["插頭轉接器", "手機", "剪刀", "燈泡", "罐子", "眼鏡", "球", "麥克筆", "杯子", "遙控器"]


def label_name(label: int) -> str:
    return f"{CATEGORIES[label // 5]} #{label % 5 + 1}"


def log(text: str):
    print(f"{time.strftime('%H:%M:%S')}  {text}", flush=True)


def read_text(path) -> str | None:
    try:
        with open(path) as f:
            return f.read().strip()
    except OSError:
        return None


def read_int(path) -> int | None:
    s = read_text(path)
    return int(s) if s and s.isdigit() else None


def proc_status(pid: int, field: str) -> int | None:
    """/proc/<pid>/status 的欄位（kB → bytes）"""
    try:
        with open(f"/proc/{pid}/status") as f:
            for line in f:
                if line.startswith(field):
                    return int(line.split()[1]) * 1024
    except OSError:
        pass
    return None


def device_name() -> str:
    model = (read_text("/proc/device-tree/model") or "").rstrip("\x00") or os.uname().nodename
    mem = read_text("/proc/meminfo") or ""
    m = re.search(r"MemTotal:\s+(\d+)", mem)
    if m:
        gb = round(int(m.group(1)) / 2**20)
        model += f"（{gb} GB）"
    return model


def lan_ip() -> str | None:
    """這台樹莓派在區網的 IP（不會真的送封包）"""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("10.255.255.255", 1))
            return s.getsockname()[0]
    except OSError:
        return None


def decode_image(b64) -> np.ndarray | None:
    """base64 PNG／JPEG → uint8 (128, 128, 3)；不是影像就回傳 None"""
    if not isinstance(b64, str) or not b64:
        return None
    try:
        data = base64.b64decode(b64, validate=True)
        with Image.open(io.BytesIO(data)) as im:
            if max(im.size) > MAX_SIDE:
                return None
            im = im.convert("RGB")
            if im.size != (INPUT, INPUT):
                im = im.resize((INPUT, INPUT), Image.BILINEAR)
            return np.asarray(im, dtype=np.uint8)
    except Exception:  # noqa: BLE001  壞掉的檔案 PIL 會丟各種例外（SyntaxError、struct.error…）
        return None


def is_label(v) -> bool:
    return type(v) is int and 0 <= v < NUM_CLASSES  # bool 也是 int，所以不用 isinstance


def is_run(v) -> bool:
    """run 會原樣送給所有 client：只收數字或短的正常文字"""
    return v is None or type(v) is int or (isinstance(v, str) and len(v) <= 64 and v.isprintable())


def frames_error(frames) -> str | None:
    if not isinstance(frames, list) or not frames:
        return "沒有畫面"
    if len(frames) > MAX_FRAMES:
        return f"一次最多 {MAX_FRAMES} 張，收到 {len(frames)} 張"
    return None


async def decode_frames(frames: list) -> tuple[list, str | None]:
    """→ (影像, 錯誤訊息)"""
    images = await asyncio.to_thread(lambda: [decode_image(f) for f in frames])
    bad = next((i for i, im in enumerate(images) if im is None), None)
    return images, None if bad is None else f"第 {bad + 1} 張不是 base64 的 PNG／JPEG"


def pick_clip(images: list) -> np.ndarray:
    """平均取幾張給老師看"""
    idx = np.unique(np.linspace(0, len(images) - 1, TEACHER_FRAMES).round().astype(int))
    return np.ascontiguousarray(np.stack([images[i] for i in idx]))


def pack(images: list) -> dict:
    x = np.ascontiguousarray(np.stack(images))
    return {"shape": list(x.shape), "data": base64.b64encode(x.tobytes()).decode()}


class Telemetry:
    """溫度、時脈、降頻、CPU（和 worker 無關的部分）"""

    def __init__(self):
        self.vcgencmd = shutil.which("vcgencmd")
        self.arm_mhz = None
        self.throttled = None
        self._cpu = self._cpu_times()

    @staticmethod
    def temp_c():
        v = read_int("/sys/class/thermal/thermal_zone0/temp")
        return round(v / 1000, 1) if v is not None else None

    @staticmethod
    def _cpu_times():
        s = read_text("/proc/stat")
        if not s:
            return None
        vals = [int(v) for v in s.splitlines()[0].split()[1:]]
        idle = vals[3] + (vals[4] if len(vals) > 4 else 0)
        return sum(vals), idle

    def cpu_pct(self):
        now = self._cpu_times()
        prev, self._cpu = self._cpu, now
        if not now or not prev or now[0] == prev[0]:
            return None
        busy = 1 - (now[1] - prev[1]) / (now[0] - prev[0])
        return round(busy * 100 * (os.cpu_count() or 1), 1)

    async def _sh(self, *args) -> str | None:
        try:
            p = await asyncio.create_subprocess_exec(*args, stdout=asyncio.subprocess.PIPE,
                                                     stderr=asyncio.subprocess.DEVNULL)
            out, _ = await asyncio.wait_for(p.communicate(), 2)
            return out.decode().strip()
        except (OSError, asyncio.TimeoutError):
            return None

    async def poll_vcgencmd(self):
        """每秒讀一次 ARM 實際時脈和降頻旗標"""
        while True:
            if self.vcgencmd:
                clock = await self._sh(self.vcgencmd, "measure_clock", "arm")  # frequency(48)=1800404352
                thr = await self._sh(self.vcgencmd, "get_throttled")  # throttled=0x0
                if clock and "=" in clock:
                    self.arm_mhz = round(int(clock.split("=")[1]) / 1e6)
                if thr and "=" in thr:
                    self.throttled = thr.split("=")[1]
            else:
                cur = read_int("/sys/devices/system/cpu/cpu0/cpufreq/scaling_cur_freq")
                self.arm_mhz = round(cur / 1000) if cur else None
            await asyncio.sleep(1.0)


class TeacherError(Exception):
    pass


class Teacher:
    """Jetson 上的老師服務。HTTP 用 urllib 在 thread 裡做，不會卡住 WebSocket"""

    def __init__(self, url: str):
        self.url = url.rstrip("/")
        self.online = False
        self.model: str | None = None
        self.lock = asyncio.Lock()  # Jetson 一次只能做一件事；問到一半不要又去檢查，會誤判成離線
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))  # 區網，不走 proxy

    def info(self) -> dict:
        return {"online": self.online, "model": self.model}

    def _json(self, path, timeout, data=None, headers=None) -> dict:
        req = urllib.request.Request(self.url + path, data, headers or {})
        with self._opener.open(req, timeout=timeout) as f:
            msg = json.loads(f.read(2**20))
        if not isinstance(msg, dict):
            raise ValueError("回覆不是 JSON 物件")
        return msg

    def _health(self, timeout=TEACHER_HEALTH_TIMEOUT_S) -> str:
        model = self._json("/health", timeout)["model"]
        if not isinstance(model, str) or not model.isprintable():
            raise ValueError("model 不是文字")
        return model

    def _label(self, clip: np.ndarray, health_s=TEACHER_HEALTH_TIMEOUT_S, label_s=TEACHER_LABEL_TIMEOUT_S) -> dict:
        model = self._health(health_s)  # 先確認還在，也確認特徵是哪個模型算的
        r = self._json("/label", label_s, clip.tobytes(),
                       {"X-Shape": ",".join(map(str, clip.shape[:3])), "Content-Type": "application/octet-stream"})
        e = np.asarray(r["embedding"], np.float32)
        if e.ndim != 1 or not e.size or not np.isfinite(e).all() or not e.any():
            raise ValueError("特徵不對")
        names = [{"en": str(n["en"]), "zh": str(n["zh"]), "score": float(n["score"])} for n in r["names"][:5]]
        margin, agree = float(r["margin"]), float(r["agree"])
        if not names or any(clean_name(n["zh"]) is None for n in names) \
                or not np.isfinite([margin, agree, *(n["score"] for n in names)]).all():
            raise ValueError("名稱或分數不對")
        return {"model": model, "embedding": e, "names": names, "margin": margin, "agree": agree}

    async def _call(self, fn, *args):
        async with self.lock:
            try:
                out = await asyncio.wait_for(asyncio.to_thread(fn, *args),
                                             TEACHER_HEALTH_TIMEOUT_S + TEACHER_LABEL_TIMEOUT_S + 2)
            except urllib.error.HTTPError as err:  # 連得到，只是這次失敗
                self.online = fn == self._label
                raise TeacherError(f"HTTP {err.code}") from err
            except (OSError, asyncio.TimeoutError, http.client.HTTPException) as err:
                self.online = False
                raise TeacherError(str(err) or type(err).__name__) from err
            except (ValueError, KeyError, TypeError, AttributeError) as err:
                self.online = self.online and fn == self._label
                raise TeacherError(f"看不懂回覆：{err!r}") from err
            self.online = True
            self.model = out if isinstance(out, str) else out["model"]
            return out

    async def check(self):
        return await self._call(self._health)

    async def label(self, clip: np.ndarray) -> dict:
        return await self._call(self._label, clip)

    async def glance(self, img: np.ndarray) -> dict:
        """即時把關的一張。失敗時不改 online：偶爾慢一次不算離線，真的離線由定期檢查判斷"""
        async with self.lock:
            try:
                out = await asyncio.wait_for(
                    asyncio.to_thread(self._label, img[None], GATE_TIMEOUT_S, GATE_TIMEOUT_S), GATE_TIMEOUT_S)
            except (OSError, asyncio.TimeoutError, http.client.HTTPException,
                    ValueError, KeyError, TypeError, AttributeError) as err:
                raise TeacherError(str(err) or type(err).__name__) from err
            self.online, self.model = True, out["model"]
            return out


class Gate:
    """一個 client 的即時把關"""

    def __init__(self, asked: float = 0.0):
        self.window = Window()
        self.frame: np.ndarray | None = None  # 還沒問過 Jetson 的最新一張
        self.frame_t = 0.0  # 最後一次收到畫面的時間
        self.asked = asked  # 上次輪到這個 client 的時間
        self.result: dict | None = None
        self.result_t = 0.0


class Server:
    def __init__(self, args):
        self.args = args
        self.clients: set = set()
        self.tele = Telemetry()
        self.device = device_name()
        stem = Path(args.weights).stem  # nas-p2_l11_128
        m = re.match(r"(.+?)_l(\d+)_\d+$", stem)
        self.model, self.cut = (m.group(1), int(m.group(2))) if m else (stem, None)

        self.state, self.detail = "loading", "啟動中"
        self.remat = not (args.remat_off or args.no_remat)
        self.remat_ok = False
        self.remat_error = "server 啟動時加了 --no-remat" if args.no_remat else None
        self.learned: list[int] = []

        # worker
        self.proc: asyncio.subprocess.Process | None = None
        self.ready = False
        self.cgroup: Path | None = None
        self.stopping = False
        self.crashes: list[float] = []
        self.infer_waiter = None  # (ws, id)：一次只有一張在 worker 裡
        self.run: dict | None = None  # 正在學的這一次
        self._bg: set = set()

        # 自動標記
        self.teacher = Teacher(args.teacher) if args.teacher else None
        self.teacher_sent = None  # 上次告訴 client 的 teacher 欄位
        self.objects = self._open_registry(stem)
        self.novelty: tuple[str, Novelty | None] | None = None  # (模型, 門檻)
        self.ident: dict | None = None  # 正在問 Jetson 的這一次
        self.proposal: dict | None = None  # 等使用者回答的這一次（留著解碼好的畫面）
        self.filling = False
        self.fill_after = 0.0

        # 即時把關
        self.gates: dict = {}  # ws → Gate
        self.gating = False  # 正在幫即時把關問 Jetson
        self.gate_failed = False  # 上一次失敗了；連續失敗只記一次 log
        self.reset_worker = args.reset

        # 記憶體
        self.mem = 0.0
        self.mem_peak = 0.0
        self.oom_kills = 0
        self.oom_seen = False
        self.unit = None  # worker 的 systemd scope 名稱
        self.unit_seq = 0

    # ------------------------------------------------------------------ WebSocket

    def hello(self) -> dict:
        return {
            "type": "hello", "protocol": PROTOCOL, "device": self.device, "model": self.model, "cut": self.cut,
            "num_classes": NUM_CLASSES, "input_size": INPUT, "mem_limit_mib": self.args.limit,
            "remat": self.remat, "state": self.state, "detail": self.detail, "learned": self.learned,
            **self.label_info(),
        }

    def label_info(self) -> dict:
        """hello、status 的 background、teacher 和 names；沒有設定 Jetson、也沒有自訂名稱時省略後兩個"""
        out = {"background": self.objects.background}
        if self.teacher:
            out["teacher"] = self.teacher.info()
        names = dict(self.objects.names)
        if self.run and self.run["name"]:  # 學習中就先用新名稱顯示；失敗的話下一則 status 會改回來
            names[self.run["label"]] = self.run["name"]
        if self.teacher or names:
            out["names"] = {str(k): v for k, v in sorted(names.items())}
        return out

    def name_of(self, label: int) -> str:
        return self.objects.names.get(label) or label_name(label)

    def send_all(self, msg: dict):
        broadcast(self.clients, json.dumps(msg, ensure_ascii=False))

    @staticmethod
    def push(ws, msg: dict):
        """只送給一個 client，但馬上排進去，和 send_all 的順序不會亂"""
        broadcast({ws}, json.dumps(msg, ensure_ascii=False))

    @staticmethod
    async def reply(ws, msg: dict):
        try:
            await ws.send(json.dumps(msg, ensure_ascii=False))
        except ConnectionClosed:
            pass

    def set_state(self, state: str, detail: str = "", **extra):
        if (state, detail) != (self.state, self.detail) and detail:
            log(f"狀態 {state}：{detail}")
        self.state, self.detail = state, detail
        self.send_all({"type": "status", "state": state, "detail": detail, "remat": self.remat,
                       "learned": self.learned, **self.label_info(), **extra})

    def spawn(self, coro):
        t = asyncio.create_task(coro)
        self._bg.add(t)
        t.add_done_callback(self._bg.discard)
        return t

    async def handler(self, ws):
        self.clients.add(ws)
        peer = ws.remote_address[0] if ws.remote_address else "?"
        log(f"client 連上：{peer}（共 {len(self.clients)} 個）")
        try:
            await self.reply(ws, self.hello())
            async for raw in ws:
                if not isinstance(raw, str):
                    continue
                try:
                    msg = json.loads(raw)
                except json.JSONDecodeError:
                    await self.reply(ws, {"type": "error", "message": "訊息不是 JSON"})
                    continue
                if not isinstance(msg, dict):
                    await self.reply(ws, {"type": "error", "message": "訊息不是 JSON 物件"})
                    continue
                kind = msg.get("type")
                if not is_run(msg.get("run")):
                    await self.reply(ws, {"type": "error", "message": "run 要是 64 個字以內的文字"})
                    continue
                if kind == "ping":
                    await self.reply(ws, {"type": "pong", "ts": msg.get("ts")})
                elif kind == "frame":
                    await self._on_frame(ws, msg)
                elif kind == "set_remat":
                    await self._on_set_remat(ws, msg)
                elif kind in ("learn", "learn_background"):
                    await self._on_learn(ws, msg)
                elif kind == "identify" and self.teacher:
                    await self._on_identify(ws, msg)
                elif kind == "confirm" and self.teacher:
                    await self._on_confirm(ws, msg)
                elif kind == "rename" and self.teacher:
                    await self._on_rename(ws, msg)
        except ConnectionClosed:
            pass
        finally:
            self.clients.discard(ws)
            self.gates.pop(ws, None)
            if self.infer_waiter and self.infer_waiter[0] is ws:
                self.infer_waiter = (None, self.infer_waiter[1])  # worker 的結果照收，只是不回
            if self.ident and self.ident["ws"] is ws:
                self._end_identify()
            if self.proposal and self.proposal["ws"] is ws:
                self._take_proposal()
            log(f"client 離開：{peer}（剩 {len(self.clients)} 個）")

    async def _on_set_remat(self, ws, msg):
        want = bool(msg.get("enabled"))
        if self.state != "idle":
            await self.reply(ws, {"type": "error", "ref": "set_remat", "message": "學習或載入中不能切換 remat"})
            return
        if want and not self.remat_ok:
            await self.reply(ws, {"type": "error", "ref": "set_remat",
                                  "message": f"Rockmate 排程沒有載入，不能開 remat：{self.remat_error or '未知原因'}"})
            self.set_state(self.state, self.detail)
            return
        if want != self.remat:
            self.remat = want
            log(f"remat {'開' if want else '關'}")
        self.set_state(self.state, self.detail)

    async def _on_frame(self, ws, msg):
        fid = msg.get("id")
        if self.state != "idle" or not self.ready or self.infer_waiter is not None:
            await self.reply(ws, {"type": "prediction", "id": fid, "skipped": "busy"})
            return
        img = decode_image(msg.get("image"))
        if img is None:
            await self.reply(ws, {"type": "error", "ref": "frame", "message": "frame 的 image 不是 base64 的 PNG／JPEG"})
            await self.reply(ws, {"type": "prediction", "id": fid, "skipped": "bad_image"})
            return
        self._gate_frame(ws, img)
        self.infer_waiter = (ws, fid)
        if not await self.to_worker({"op": "infer", "id": fid, **pack([img])}):
            self.infer_waiter = None
            await self.reply(ws, {"type": "prediction", "id": fid, "skipped": "busy"})

    async def _on_learn(self, ws, msg):
        """learn 和 learn_background；背景的 label 由這裡決定"""
        run, label, background = msg.get("run"), msg.get("label"), msg["type"] == "learn_background"
        if self.state != "idle" or self.run is not None or not self.ready:
            await self.reply(ws, {"type": "learn_failed", "run": run, "reason": "busy", "message": "樹莓派正在學習或載入中"})
            return
        frames = msg.get("frames")
        if background:
            label = self.objects.background if self.objects.background is not None else self._free_label()
            why = frames_error(frames) or (f"{NUM_CLASSES} 個位置都用完了，不能再加背景" if label is None else None)
        elif not is_label(label):
            why = f"label 要是 0–{NUM_CLASSES - 1}"
        elif label == self.objects.background:
            why = f"label {label} 是背景，要用「學背景」"
        else:
            why = frames_error(frames)
        if why:
            await self.reply(ws, {"type": "learn_failed", "run": run, "reason": "bad_request", "message": why})
            return
        r = self.run = self._new_run(run, label, background=background)  # 先佔住，解碼期間不能再開一次
        self.set_state("learning", f"學習 {r['title']}（解碼 {len(frames)} 張）")
        images, why = await decode_frames(frames)
        if self.run is not r:  # 解碼期間 worker 結束了，已經回過 learn_failed
            return
        if why:
            self.run = None
            self.set_state("idle")
            await self.reply(ws, {"type": "learn_failed", "run": run, "reason": "bad_request", "message": why})
            return
        size = sum(len(f) for f in frames)
        log(f"收到 {msg['type']} {run}：{r['title']}，{len(frames)} 張（{size / 2**20:.1f} MB）")
        await self._start_learn(ws, r, images)

    def _new_run(self, run, label: int, name: str | None = None, auto_name: bool = False, emb=None,
                 background: bool = False) -> dict:
        """name、emb、background 學完才登記；emb 是（老師模型, 特徵），None 表示還要問 Jetson"""
        if background:
            name = BACKGROUND
        return {"run": run, "label": label, "remat": self.remat, "t0": time.monotonic(), "peak": self.mem,
                "peak_before": self.mem_peak, "encode_s": None, "title": name or self.name_of(label),
                "name": name, "auto_name": auto_name, "emb": emb, "clip": None, "background": background}

    async def _start_learn(self, ws, r: dict, images: list):
        self.run = r
        if self.teacher and r["emb"] is None:
            r["clip"] = pick_clip(images)
        log(f"開始學 {r['title']}（label {r['label']}），remat {'開' if r['remat'] else '關'}")
        self.set_state("learning", f"學習 {r['title']}")
        if not await self.to_worker({"op": "learn", "run": r["run"], "label": r["label"], "remat": r["remat"],
                                     **pack(images)}) and self.run is r:
            self.run = None
            self.set_state("idle")
            await self.reply(ws, {"type": "learn_failed", "run": r["run"], "reason": "error", "message": "訓練程序沒有回應"})

    # ------------------------------------------------------------------ 自動標記

    def _open_registry(self, stem: str) -> Registry:
        path = HERE / "state" / f"{stem}.objects.npz"
        try:
            reg = Registry(path)
        except Exception as err:  # noqa: BLE001  檔案壞了：留著備查，從空的開始
            log(f"讀不到 {path}（{err!r}），改名成 .bad")
            os.replace(path, path.with_name(path.name + ".bad"))
            reg = Registry(path)
        if self.args.reset:
            reg.clear()
        return reg

    async def poll_teacher(self):
        """定期檢查 Jetson；連不連得到、模型有變就送 status，連得到時補算還沒有的特徵"""
        while True:
            if not self.teacher.lock.locked() or self.gating:  # 即時把關很短，等它；一直跳過會沒人檢查
                try:
                    await self.teacher.check()
                except TeacherError as err:
                    if self.teacher_sent is None or self.teacher_sent["online"]:
                        log(f"Jetson 連不上（{self.teacher.url}）：{err}")
                self._teacher_changed()
                self._fill()
            await asyncio.sleep(TEACHER_POLL_S)

    def _teacher_changed(self):
        info = self.teacher.info()
        if info != self.teacher_sent:
            if info["online"]:
                log(f"Jetson 連上了：{info['model']}")
            self.teacher_sent = info
            self.set_state(self.state, self.detail)

    def _get_novelty(self, model: str) -> Novelty | None:
        if self.novelty is None or self.novelty[0] != model:
            n = Novelty.load(HERE, model)
            if n is None:
                log(f"沒有 novelty_{model}.npz，不能判斷新舊，一律問使用者")
            self.novelty = (model, n)
        return self.novelty[1]

    def _unique_name(self, base: str) -> str:
        """base #k，和現在的名稱（自訂的，和學過的物件的預設名稱）都不同"""
        used = {self.name_of(label) for label in self.learned} | set(self.objects.names.values())
        base = base.strip()[:NAME_MAX - 4]
        return next(n for n in (f"{base} #{k}" for k in range(1, 1000)) if n not in used)

    def _free_label(self) -> int | None:
        """從後面找，比較不會撞到手動學 CORe50 用的 label"""
        return next((n for n in reversed(range(NUM_CLASSES)) if n not in self.learned), None)

    async def _on_identify(self, ws, msg):
        run, frames = msg.get("run"), msg.get("frames")
        if self.state != "idle" or not self.ready or self.run or self.ident or self.proposal:
            await self.reply(ws, {"type": "learn_failed", "run": run, "reason": "busy",
                                  "message": "上一個物件還沒回答" if self.proposal else "樹莓派正在學習或載入中"})
            return
        why = frames_error(frames)
        if why:
            await self.reply(ws, {"type": "learn_failed", "run": run, "reason": "bad_request", "message": why})
            return
        job = self.ident = {"ws": ws, "run": run}
        self.set_state("identifying", "正在看這是什麼")
        # 另外開 task：handler 要繼續收訊息，才會知道 client 斷線
        self.spawn(self._identify(job, frames))

    def _end_identify(self, reason: str | None = None, message: str = ""):
        """結束正在問 Jetson 的這一次；_identify 醒來後看到 self.ident 換了就會放棄"""
        job, self.ident = self.ident, None
        if reason:
            self.push(job["ws"], {"type": "learn_failed", "run": job["run"], "reason": reason, "message": message})
        if self.state == "identifying":
            self.set_state("idle")

    async def _identify(self, job: dict, frames: list):
        try:
            images, why = await decode_frames(frames)
            if self.ident is not job:
                return
            if why:
                self._end_identify("bad_request", why)
                return
            seen = None
            if self.teacher.online:
                try:
                    seen = await self.teacher.label(pick_clip(images))
                except TeacherError as err:
                    log(f"Jetson 沒有回答：{err}")
                self._teacher_changed()
                if self.ident is not job:
                    return
            await self._propose(job, images, seen)
        except Exception as err:  # noqa: BLE001  不管出什麼錯，都不能卡在 identifying
            log(f"identify 失敗：{err!r}")
            if self.ident is job:
                self._end_identify("error", f"{type(err).__name__}: {err}")

    async def _propose(self, job: dict, images: list, seen: dict | None):
        decision, sims, back, emb, base, trusted = "unsure", [], None, None, UNNAMED, False
        if seen:
            emb = (seen["model"], seen["embedding"])
            decision, sims, back = self.objects.match(*emb, self._get_novelty(seen["model"]), self.learned)
            base = seen["names"][0]["zh"]
            trusted = seen["margin"] >= TRUST_MARGIN and seen["agree"] >= TRUST_AGREE
        found = decision + (f"，最像 {self.name_of(sims[0][0])}（{sims[0][1]:.2f}）" if sims else "") \
            + (f"，背景 {back:.2f}" if back is not None else "")
        if decision == "background":  # 協定裡算 known，第一個候選是背景；使用者可以說有東西
            decision, sims = "known", [(self.objects.background, back), *sims]
        label = self._free_label()
        name = None if label is None else self._unique_name(base)
        auto = decision == "new" and trusted and label is not None
        msg = {
            "type": "proposal", "run": job["run"], "decision": decision, "auto": auto, "teacher": seen is not None,
            "label": label, "name": name,
            "candidates": [{"label": n, "name": self.name_of(n), "sim": round(s, 3)} for n, s in sims[:3]],
            "names": seen["names"] if seen else [], "expires_s": PROPOSAL_EXPIRES_S,
        }
        log(f"identify {job['run']}：{found}" + (f"，{base} margin {seen['margin']:.3f} agree {seen['agree']:.2f}" if seen else "，沒有老師")
            + ("，直接學" if auto else "，等使用者回答"))
        if auto:
            r = self._new_run(job["run"], label, name, emb=emb)
            self.ident = None
            self.push(job["ws"], msg)
            await self._start_learn(job["ws"], r, images)
            return
        self.proposal = {**job, "images": images, "emb": emb, "label": label, "name": name, "base": base}
        self.proposal["timer"] = asyncio.get_running_loop().call_later(PROPOSAL_EXPIRES_S, self._expire)
        self.push(job["ws"], msg)
        self._end_identify()

    def _take_proposal(self) -> dict:
        p, self.proposal = self.proposal, None
        p["timer"].cancel()
        return p

    def _expire(self):
        log(f"identify {self._take_proposal()['run']}：{PROPOSAL_EXPIRES_S:.0f} 秒沒有回答，取消")

    async def _on_confirm(self, ws, msg):
        run, action, label = msg.get("run"), msg.get("action"), msg.get("label")

        async def refuse(text):
            await self.reply(ws, {"type": "error", "ref": "confirm", "message": text})

        if self.ident and self.ident["ws"] is ws and self.ident["run"] == run and action == "cancel":
            self._end_identify()  # 還在問 Jetson 就取消
            return
        if not self.proposal or self.proposal["ws"] is not ws or self.proposal["run"] != run:
            await refuse("這次的詢問已經過期或不存在")
            return
        p = self._take_proposal()  # 不管結果如何都算回答過了，不會佔著下一次 identify
        if action == "cancel":
            self.set_state(self.state, self.detail)
            return
        name = msg.get("name")
        if isinstance(name, str) and not name.strip():
            name = None  # 空白當成省略
        if is_label(label) and label == p["label"]:
            label = None  # 詢問時是空位，所以是指新物件；等回答時可能已經被別的物件或背景用掉
        if action != "learn":
            await refuse("action 要是 learn 或 cancel")
            return
        if name is not None and clean_name(name) is None:
            await refuse(f"名稱要是 1–{NAME_MAX} 個字")
            return
        name = clean_name(name)
        if label is not None and not (is_label(label) and label in self.learned):
            await refuse("label 要是學過的物件")
            return
        if self.state != "idle" or not self.ready or self.run:
            await self.reply(ws, {"type": "learn_failed", "run": run, "reason": "busy", "message": "樹莓派正在學習或載入中"})
            return
        auto_name = False
        background = label is not None and label == self.objects.background  # 名稱固定，msg 的 name 不用
        if label is None:
            # 等回答的期間可能有人手動學了別的，位置和名稱要重新確認
            label = p["label"] if p["label"] not in self.learned else self._free_label()
            if label is None:
                await refuse(f"{NUM_CLASSES} 個位置都用完了，只能選學過的物件")
                return
            if name is None or name == p["name"]:
                name = self._unique_name(p["base"])
                auto_name = p["emb"] is None  # Jetson 回來後換成老師建議的名稱
        await self._start_learn(ws, self._new_run(run, label, name, auto_name, p["emb"], background),
                                p["images"])

    async def _on_rename(self, ws, msg):
        label, name = msg.get("label"), msg.get("name")
        why = None
        if not is_label(label) or label not in self.learned:
            why = "只能改學過的物件的名稱"
        elif label == self.objects.background:
            why = "背景不能改名"
        elif not isinstance(name, str) or (name.strip() and clean_name(name) is None):
            why = f"名稱要是 1–{NAME_MAX} 個字"
        else:
            try:
                self.objects.set_name(label, clean_name(name))
            except OSError as err:
                log(f"名稱沒有存檔：{err}")  # 這次還是有效，下次存檔會一起寫
        if why:
            await self.reply(ws, {"type": "error", "ref": "rename", "message": why})
            return
        log(f"label {label} 改名為 {self.name_of(label)}")
        self.set_state(self.state, self.detail)

    def _remember(self, r: dict):
        """學完才登記名稱和特徵；還沒有特徵的先把畫面存起來，交給 _fill"""
        try:
            if r["background"]:
                self.objects.set_background(r["label"])
            elif r["name"] is not None:
                self.objects.set_name(r["label"], r["name"], r["auto_name"])
            if r["emb"] is not None:
                self.objects.add_clip(r["label"], *r["emb"])
            elif r["clip"] is not None:
                self.objects.queue(r["label"], r["clip"])
                self._fill(now=True)
        except Exception as err:  # noqa: BLE001  磁碟滿了之類的，學習本身是成功的
            log(f"名稱或特徵沒有存檔：{err!r}")

    def _fill(self, now: bool = False):
        """把存著的畫面送給 Jetson 算特徵；一次只有一個 task 在做，失敗後過一陣子再試"""
        if self.teacher.online and not self.filling and (now or time.monotonic() >= self.fill_after) \
                and self.objects.pending():
            self.filling = True
            self.spawn(self._fill_pending())

    async def _fill_pending(self):
        try:
            while waiting := self.objects.pending():
                label, path = waiting[0]
                try:
                    clip = np.load(path)
                    if clip.ndim != 4 or clip.dtype != np.uint8:
                        raise ValueError(f"形狀 {clip.shape}")
                except (OSError, ValueError, EOFError) as err:
                    log(f"{path.name} 讀不到，丟掉：{err}")
                    path.unlink(missing_ok=True)
                    continue
                seen = await self.teacher.label(clip)
                if not path.exists():  # 等的時候這個 label 被清掉了
                    continue
                self.objects.add_clip(label, seen["model"], seen["embedding"])
                path.unlink(missing_ok=True)
                old = self.name_of(label)
                if label in self.objects.auto:
                    self.objects.set_name(label, self._unique_name(seen["names"][0]["zh"]))
                    self.set_state(self.state, self.detail)
                log(f"補上 {old} 的特徵" + (f"，改名為 {self.name_of(label)}" if self.name_of(label) != old else ""))
        except Exception as err:  # noqa: BLE001
            log(f"補算特徵失敗，{TEACHER_RETRY_S:.0f} 秒後再試：{err}")
            # 連不上的話，連回來時馬上重試；連得到卻失敗的才要隔一陣子
            self.fill_after = time.monotonic() + (TEACHER_RETRY_S if self.teacher.online else 0)
        finally:
            self.filling = False
            self._teacher_changed()

    # ------------------------------------------------------------------ 即時把關

    def _gate_frame(self, ws, img: np.ndarray):
        """記下這個 client 最新的一張，等 poll_gate 來拿"""
        if not self.teacher:
            return
        now, g = time.monotonic(), self.gates.get(ws)
        if g is None or now - g.frame_t > GATE_GAP_S:
            g = self.gates[ws] = Gate(g.asked if g else 0.0)
        g.frame, g.frame_t = img, now

    async def poll_gate(self):
        """定期拿一張畫面問 Jetson；沒有 client 送畫面時什麼都不做"""
        while True:
            t0, wait = time.monotonic(), GATE_EVERY_S
            try:
                await self._gate_once()
            except Exception as err:  # noqa: BLE001  少一次把關沒關係，不能停下來
                wait = GATE_RETRY_S
                if not self.gate_failed:
                    self.gate_failed = True
                    log(f"即時把關失敗，先不附 gate：{err if isinstance(err, TeacherError) else repr(err)}")
            await asyncio.sleep(max(0.05, t0 + wait - time.monotonic()))

    async def _gate_once(self):
        # identify、學習、補算特徵優先：它們在等或在用 Jetson 時不開始，所以最多只會讓它們等一張
        if self.state != "idle" or self.run or self.ident or self.filling \
                or not self.teacher.online or self.teacher.lock.locked():
            return
        now = time.monotonic()
        ready = [(g.asked, i, ws) for i, (ws, g) in enumerate(self.gates.items())
                 if g.frame is not None and now - g.frame_t <= GATE_GAP_S]
        if not ready:
            return
        ws = min(ready)[2]  # 最久沒輪到的 client
        g = self.gates[ws]
        img, g.frame, g.asked = g.frame, None, now
        self.gating = True
        try:
            seen = await self.teacher.glance(img)
        except TeacherError:
            g.result = None
            raise
        finally:
            self.gating = False
        if self.gate_failed:
            self.gate_failed = False
            log("即時把關恢復了")
        self._teacher_changed()
        if self.gates.get(ws) is not g:  # 等的時候斷線、停了一陣子，或學了新的東西
            return
        now = time.monotonic()
        if now - g.result_t > GATE_VALID_S:  # Jetson 斷了一陣子，之前的畫面太舊
            g.window = Window()
        novelty = self._get_novelty(seen["model"])
        e = g.window.add(seen["model"], seen["embedding"], novelty)
        decision, sims, back = self.objects.match(seen["model"], e, novelty, self.learned)
        if decision == "new" and len(g.window) < GATE_MIN_FRAMES:
            decision = "unsure"
        best = sims[0] if sims else None
        if back is not None and decision != "known" and (best is None or back > best[1]):
            best = (self.objects.background, back)  # known 時 label 一定是那個物件
        g.result = {"decision": decision, "best": best, "frames": len(g.window)}
        g.result_t = now

    def gate_info(self, ws) -> dict:
        """prediction 的 gate 欄位；沒有可用的結果就是空的"""
        g = self.gates.get(ws)
        if g is None or g.result is None or not self.teacher.online:
            return {}
        age = time.monotonic() - g.result_t
        if age > GATE_VALID_S:
            return {}
        out = {"decision": g.result["decision"]}
        if g.result["best"]:
            label, sim = g.result["best"]
            out.update(label=label, name=self.name_of(label), sim=round(sim, 3))
        return {"gate": {**out, "frames": g.result["frames"], "age_s": round(age, 2)}}

    # ------------------------------------------------------------------ worker

    def worker_cmd(self, prepare: bool) -> list[str]:
        a = self.args
        cmd = [a.python, str(HERE / "worker.py"), "--weights", a.weights, "--project", a.project,
               "--reserve-mib", str(a.reserve_mib), "--solver", a.solver, "--total-gib", str(a.limit / 1024)]
        if prepare:
            return cmd + ["--prepare"]
        if self.reset_worker:
            cmd.append("--reset")
        if a.no_remat:
            cmd.append("--no-remat")
        if a.no_cgroup:
            return cmd
        self.unit_seq += 1
        self.unit = f"eai-demo-worker-{os.getpid()}-{self.unit_seq}"
        return ["systemd-run", "--user", "--scope", "--quiet", "--collect", f"--unit={self.unit}",
                "-p", f"MemoryMax={int(a.limit)}M", "-p", "MemorySwapMax=0", *cmd]

    async def to_worker(self, msg: dict) -> bool:
        if self.proc is None or self.proc.stdin is None or self.proc.returncode is not None:
            return False
        try:
            self.proc.stdin.write((json.dumps(msg) + "\n").encode())
            await self.proc.stdin.drain()
            return True
        except (BrokenPipeError, ConnectionResetError):
            return False

    async def prepare(self) -> bool:
        """在 cgroup 外建 Rockmate 排程快取（已經有就很快結束）"""
        self.set_state("loading", "檢查 Rockmate 排程")
        p = await asyncio.create_subprocess_exec(*self.worker_cmd(True), cwd=self.args.project,
                                                 stdout=asyncio.subprocess.PIPE, limit=2**20)
        async for line in p.stdout:
            try:
                msg = json.loads(line)
            except json.JSONDecodeError:
                continue
            if msg.get("ev") == "loading":
                self.set_state("loading", msg.get("detail", ""))
        rc = await p.wait()
        if rc != 0:
            self.remat_error = f"建 Rockmate 排程失敗（exit {rc}），見 server 的輸出"
            log(self.remat_error)
            return False
        return True

    async def start_worker(self, detail="啟動訓練程序"):
        self.ready = False
        self.set_state("loading", detail)
        self.mem_peak = 0.0
        self.cgroup = None
        self.oom_seen = False
        self.proc = await asyncio.create_subprocess_exec(
            *self.worker_cmd(False), cwd=self.args.project,
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, limit=16 * 2**20)
        log(f"worker pid {self.proc.pid}" + ("" if self.args.no_cgroup else f"，cgroup MemoryMax={int(self.args.limit)}M"))
        self.spawn(self._read_worker(self.proc))
        self.spawn(self._watch_worker(self.proc))

    def _find_cgroup(self):
        if self.args.no_cgroup or self.proc is None or self.cgroup is not None:
            return
        # systemd-run 要先把自己移進新的 scope 才 exec worker；在那之前讀到的是 ssh / 桌面 session 的 cgroup，
        # 所以只認自己指定的 unit 名稱
        s = read_text(f"/proc/{self.proc.pid}/cgroup")
        if s and s.rstrip().endswith(f"/{self.unit}.scope"):
            self.cgroup = Path("/sys/fs/cgroup" + s.split("::", 1)[1])
            self.oom_kills = self._oom_kill_count() or 0
            log(f"worker 的 cgroup：{self.cgroup}")

    def _oom_kill_count(self) -> int | None:
        if self.cgroup is None:
            return None
        ev = read_text(self.cgroup / "memory.events")
        if not ev:
            return None
        return int(dict(line.split() for line in ev.splitlines()).get("oom_kill", 0))

    async def _read_worker(self, proc):
        async for line in proc.stdout:
            try:
                msg = json.loads(line)
            except json.JSONDecodeError:
                continue
            self.on_worker(msg)

    def on_worker(self, msg: dict):
        ev = msg.get("ev")
        if ev == "loading":
            self.set_state("loading", msg.get("detail", ""))
        elif ev == "ready":
            self.ready = True
            self.crashes.clear()
            self.learned = msg.get("learned", [])
            self.gates.clear()
            try:
                gone = self.objects.keep_only(self.learned)
                if gone:
                    log(f"worker 沒學過 {gone}，丟掉它們的名稱和特徵")
            except OSError as err:
                log(f"名稱和特徵沒有存檔：{err}")
            self.remat_ok = bool(msg.get("remat_ok"))
            if msg.get("remat_error"):
                self.remat_error = msg["remat_error"]
            if self.remat and not self.remat_ok:
                self.remat = False
                log(f"Rockmate 沒有載入，remat 關：{self.remat_error}")
            if msg.get("model"):
                self.model, self.cut = msg["model"], msg.get("cut", self.cut)
            log(f"worker 就緒：{self.model} ℓ = {self.cut}，學過 {len(self.learned)} 個物件，buffer {msg.get('buffer')} 筆，"
                f"Rockmate {'可用（每步預算 %.0f MiB）' % msg['budget_mib'] if self.remat_ok else '不可用'}，RSS {msg.get('rss_mib')} MiB")
            self.set_state("idle")
        elif ev == "prediction":
            waiter, self.infer_waiter = self.infer_waiter, None
            if waiter and waiter[0] is not None:
                out = {"type": "prediction", "id": msg.get("id")}
                if "error" in msg:
                    out["skipped"] = "error"
                else:
                    names = self.objects.names
                    out.update(topk=[{**t, "name": names[t["label"]]} if t["label"] in names else t for t in msg["topk"]],
                               infer_ms=msg["infer_ms"], **self.gate_info(waiter[0]))
                self.spawn(self.reply(waiter[0], out))
        elif ev == "progress" and self.run:
            r = self.run
            if msg.get("phase") == "train" and r["encode_s"] is None:
                r["encode_s"] = round(time.monotonic() - r["t0"], 2)
            if msg.get("phase") == "train":
                self.detail = f"第 {msg['step']} / {msg['steps']} 步" if msg["step"] < msg["steps"] else "存檔"
                self.send_all({"type": "status", "state": "learning", "detail": self.detail, "remat": self.remat})
            self.send_all({"type": "learn_progress", "run": r["run"], "phase": msg.get("phase"), "step": msg.get("step"),
                           "steps": msg.get("steps"), "elapsed_s": round(time.monotonic() - r["t0"], 2),
                           "label": r["label"], "remat": r["remat"],
                           **({"loss": msg["loss"]} if "loss" in msg else {})})
        elif ev == "learn_done" and self.run:
            r, self.run = self.run, None
            peak = self.run_peak(r)
            train_s = round(time.monotonic() - r["t0"], 2)
            self.learned = msg.get("learned", self.learned)
            # worker 存過新的狀態了，之後重啟（例如 OOM）要接著用。在這之前重啟仍然要 --reset，否則會載回舊的
            self.reset_worker = False
            self.gates.clear()  # 可以比的東西變了，重新累積
            self._remember(r)
            self.send_all({"type": "learn_done", "run": r["run"], "label": r["label"], "remat": r["remat"],
                           "train_s": train_s, "encode_s": r["encode_s"] or msg.get("encode_s"),
                           "steps": msg.get("steps"), "peak_mib": round(peak, 1), "learned": self.learned})
            log(f"學完 {r['title']}：{train_s:.1f} s，峰值 {peak:.0f} MiB，remat {'開' if r['remat'] else '關'}")
            self.set_state("idle")
        elif ev == "learn_failed" and self.run:
            r, self.run = self.run, None
            self.send_all({"type": "learn_failed", "run": r["run"], "reason": "error", "message": msg.get("message", ""),
                           "elapsed_s": round(time.monotonic() - r["t0"], 2), "peak_mib": round(self.run_peak(r), 1)})
            self.set_state("idle")

    def run_peak(self, r) -> float:
        """這次學習的峰值：取樣到的最大值；cgroup 的 memory.peak 比學習前高的話也算進去（不會漏掉 0.1 s 內的尖峰）"""
        peak = r["peak"]
        if self.mem_peak > r["peak_before"]:
            peak = max(peak, self.mem_peak)
        return peak

    async def _watch_worker(self, proc):
        rc = await proc.wait()
        if self.stopping or proc is not self.proc:
            return
        await asyncio.sleep(0.15)  # 讓 stdout 裡剩下的訊息先處理完
        oom_now = self._oom_kill_count()
        oom = rc in (-signal.SIGKILL, 128 + signal.SIGKILL) or self.oom_seen \
            or (oom_now is not None and oom_now > self.oom_kills)
        self.ready = False
        self.mem = 0.0
        why = "OOM" if oom else f"exit {rc}"
        log(f"worker 結束（{why}）")
        if self.infer_waiter:
            ws, fid = self.infer_waiter
            self.infer_waiter = None
            if ws is not None:
                await self.reply(ws, {"type": "prediction", "id": fid, "skipped": "busy"})
        if self.ident:
            self._end_identify("error", "訓練程序重新啟動中，請再試一次")
        if self.run:
            r, self.run = self.run, None
            limit = self.args.limit
            peak = self.run_peak(r)
            self.send_all({"type": "learn_failed", "run": r["run"], "reason": "oom" if oom else "error",
                           "elapsed_s": round(time.monotonic() - r["t0"], 2), "peak_mib": round(peak, 1),
                           "message": f"記憶體超過 {limit:.0f} MiB，訓練程序被系統終止（OOM）" if oom
                           else f"訓練程序意外結束（{why}）"})
            log(f"學習失敗：{r['title']}，{why}，峰值 {peak:.0f} MiB")
        now = time.monotonic()
        self.crashes = [t for t in self.crashes if now - t < 120] + [now]
        if len(self.crashes) > 3:
            self.set_state("error", f"訓練程序 2 分鐘內結束了 {len(self.crashes)} 次（最後 {why}），見樹莓派上 server 的輸出")
            return
        await self.start_worker("OOM 後重新啟動訓練程序" if oom else f"訓練程序結束（{why}），重新啟動")

    # ------------------------------------------------------------------ 量測

    def sample_mem(self) -> float | None:
        """worker 目前的記憶體（bytes）和峰值"""
        if self.proc is None or self.proc.returncode is not None:
            return None
        self._find_cgroup()
        if self.cgroup is not None:
            cur = read_int(self.cgroup / "memory.current")
            peak = read_int(self.cgroup / "memory.peak")
            n = self._oom_kill_count()
            if n is not None and n > self.oom_kills and not self.oom_seen:
                self.oom_seen = True
                log(f"cgroup memory.events：oom_kill {self.oom_kills} → {n}")
            if peak:
                self.mem_peak = max(self.mem_peak, peak / 2**20)
            return cur
        cur = proc_status(self.proc.pid, "VmRSS:")
        hwm = proc_status(self.proc.pid, "VmHWM:")
        if hwm:
            self.mem_peak = max(self.mem_peak, hwm / 2**20)
        return cur

    async def sampler(self):
        tick = 0
        interval_max = 0.0
        while True:
            await asyncio.sleep(SAMPLE_S)
            cur = self.sample_mem()
            self.mem = cur / 2**20 if cur is not None else 0.0
            interval_max = max(interval_max, self.mem)
            if self.run is not None:
                self.run["peak"] = max(self.run["peak"], self.mem)
            tick += 1
            if tick % SEND_EVERY == 0:
                msg = {"type": "telemetry", "t": round(time.time(), 3), "mem_mib": round(interval_max, 1),
                       "mem_peak_mib": round(self.mem_peak, 1), "mem_limit_mib": self.args.limit}
                temp, cpu = self.tele.temp_c(), self.tele.cpu_pct()
                if temp is not None:
                    msg["temp_c"] = temp
                if self.tele.arm_mhz is not None:
                    msg["arm_mhz"] = self.tele.arm_mhz
                if self.tele.throttled is not None:
                    msg["throttled"] = self.tele.throttled
                if cpu is not None:
                    msg["cpu_pct"] = cpu
                self.send_all(msg)
                interval_max = 0.0

    async def boot(self):
        if not self.args.no_remat and not await self.prepare():
            self.args.no_remat = True
        await self.start_worker()

    async def shutdown(self):
        self.stopping = True
        if self.proc and self.proc.returncode is None:
            await self.to_worker({"op": "quit"})
            try:
                await asyncio.wait_for(self.proc.wait(), 5)
            except asyncio.TimeoutError:
                self.proc.kill()


def resolve_weights(s: str, project: Path) -> str:
    """接受路徑，或 <project>/weights/ 裡的檔名（可省略 .pth）"""
    cands = [Path(s).expanduser(), project / "weights" / s, project / "weights" / f"{s}.pth"]
    for c in cands:
        if c.is_file():
            return str(c.resolve())
    have = sorted(p.stem for p in (project / "weights").glob("*.pth"))
    sys.exit(f"找不到權重 {s}；{project / 'weights'} 裡有：{', '.join(have) or '（沒有 .pth）'}")


async def main_async(args):
    srv = Server(args)
    async with serve(srv.handler, args.host, args.port, max_size=16 * 2**20, ping_interval=20, ping_timeout=20):
        log(f"樹莓派 server：{srv.device}，權重 {Path(args.weights).name}，"
            f"{'不限制記憶體' if args.no_cgroup else f'worker 放在 cgroup（MemoryMax={int(args.limit)}M、不准用 swap）'}")
        log(f"WebSocket：ws://{lan_ip() or '0.0.0.0'}:{args.port}/（網頁在自己的電腦上開：./client.sh）")
        # 自己接 SIGINT / SIGTERM：在背景啟動時 SIGINT 會被繼承成忽略，Ctrl+C 和 kill 都要能正常收尾
        stop = asyncio.Event()
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(sig, stop.set)
        srv.spawn(srv.tele.poll_vcgencmd())
        srv.spawn(srv.boot())
        if srv.teacher:
            log(f"自動標記：Jetson 在 {srv.teacher.url}")
            srv.spawn(srv.poll_teacher())
            srv.spawn(srv.poll_gate())
        sampler = srv.spawn(srv.sampler())
        await stop.wait()
        log("結束中")
        sampler.cancel()
        await srv.shutdown()


def main():
    p = argparse.ArgumentParser(description="樹莓派端的 WebSocket server（訊息格式照 PROTOCOL.md）")
    p.add_argument("--weights", default="nas-p2_l11_128",
                   help="EAI-project 匯出的子網路：路徑，或 <project>/weights/ 裡的檔名，例如 nas-p12_l10_128、AutoFormer-T_l11_128")
    p.add_argument("--project", default=str(Path.home() / "EAI-project"), help="EAI-project 的位置")
    p.add_argument("--python", default=None, help="跑 worker 的 Python，預設就是跑 server 的這一個")
    p.add_argument("--host", default="0.0.0.0")
    p.add_argument("--port", type=int, default=8765, help="WebSocket 埠")
    p.add_argument("--limit", type=float, default=1024, help="worker 的記憶體上限（MiB），cgroup 的 MemoryMax")
    p.add_argument("--no-cgroup", action="store_true", help="worker 不放進 cgroup（不會被 OOM kill，記憶體可以超過上限）")
    p.add_argument("--remat-off", action="store_true", help="一開始 remat 是關的")
    p.add_argument("--no-remat", action="store_true", help="不建、不載入 Rockmate 排程（只能 remat 關）")
    p.add_argument("--reset", action="store_true", help="不載入之前學過的狀態，從原本的 .pth 開始；名稱和特徵也清掉")
    p.add_argument("--teacher", default=None, metavar="URL",
                   help="Jetson 老師服務的位址，例如 http://172.20.10.3:8770；不給就沒有自動標記")
    p.add_argument("--reserve-mib", type=float, default=64, help="從每步預算扣掉的 Rockmate 常駐記憶體（MiB）")
    p.add_argument("--solver", default="rotor", choices=["rotor", "rockmate"], help="Rockmate 求解器")
    args = p.parse_args()
    if args.teacher and not re.fullmatch(r"https?://[^/\s]+/?", args.teacher):
        p.error("--teacher 要像 http://172.20.10.3:8770")
    args.project = str(Path(args.project).expanduser().resolve())
    args.weights = resolve_weights(args.weights, Path(args.project))
    args.python = args.python or sys.executable
    if not args.no_cgroup and not shutil.which("systemd-run"):
        sys.exit("找不到 systemd-run；不在樹莓派上的話加 --no-cgroup")
    try:
        asyncio.run(main_async(args))
    except KeyboardInterrupt:
        pass
    except OSError as err:
        sys.exit(f"埠被佔用或無法監聽：{err}（換一個 --port 試試）")


if __name__ == "__main__":
    main()
