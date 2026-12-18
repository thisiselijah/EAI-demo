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
然後在同網路的電腦開 http://<樹莓派 IP>:8000/?ws=ws://<樹莓派 IP>:8765

第一次用某個權重時會先建 Rockmate 排程（在 cgroup 外，存進 EAI-project 的 outputs/remat_cache），
之後直接載入。
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import binascii
import io
import json
import os
import re
import shutil
import signal
import sys
import time
from pathlib import Path

try:
    import numpy as np
    from PIL import Image
    from websockets.asyncio.server import broadcast, serve
    from websockets.exceptions import ConnectionClosed
except ImportError as err:  # pragma: no cover
    sys.exit(f"缺少套件（{err.name}）：用 uv run --project ~/EAI-project --extra remat --with \"websockets>=14\" 啟動")

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "client"))
import serve as static_site  # noqa: E402  client/serve.py

PROTOCOL = 1
NUM_CLASSES = 50
INPUT = 128
SAMPLE_S = 0.1  # 記憶體取樣間隔
SEND_EVERY = 3  # 每幾次取樣送一則 telemetry（≈ 0.3 s）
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


def decode_image(b64) -> np.ndarray | None:
    """base64 PNG／JPEG → uint8 (128, 128, 3)；不是影像就回傳 None"""
    if not isinstance(b64, str) or not b64:
        return None
    try:
        data = base64.b64decode(b64, validate=True)
        with Image.open(io.BytesIO(data)) as im:
            im = im.convert("RGB")
            if im.size != (INPUT, INPUT):
                im = im.resize((INPUT, INPUT), Image.BILINEAR)
            return np.asarray(im, dtype=np.uint8)
    except (binascii.Error, ValueError, OSError):
        return None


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
        }

    def send_all(self, msg: dict):
        broadcast(self.clients, json.dumps(msg, ensure_ascii=False))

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
                       "learned": self.learned, **extra})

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
                kind = msg.get("type")
                if kind == "ping":
                    await self.reply(ws, {"type": "pong", "ts": msg.get("ts")})
                elif kind == "frame":
                    await self._on_frame(ws, msg)
                elif kind == "set_remat":
                    await self._on_set_remat(ws, msg)
                elif kind == "learn":
                    await self._on_learn(ws, msg)
        except ConnectionClosed:
            pass
        finally:
            self.clients.discard(ws)
            if self.infer_waiter and self.infer_waiter[0] is ws:
                self.infer_waiter = (None, self.infer_waiter[1])  # worker 的結果照收，只是不回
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
        self.infer_waiter = (ws, fid)
        if not await self.to_worker({"op": "infer", "id": fid, **pack([img])}):
            self.infer_waiter = None
            await self.reply(ws, {"type": "prediction", "id": fid, "skipped": "busy"})

    async def _on_learn(self, ws, msg):
        run, label = msg.get("run"), msg.get("label")
        if self.state != "idle" or self.run is not None or not self.ready:
            await self.reply(ws, {"type": "learn_failed", "run": run, "reason": "busy", "message": "樹莓派正在學習或載入中"})
            return
        if not isinstance(label, int) or not 0 <= label < NUM_CLASSES:
            await self.reply(ws, {"type": "learn_failed", "run": run, "reason": "bad_request",
                                  "message": f"label 要是 0–{NUM_CLASSES - 1}"})
            return
        frames = msg.get("frames") or []
        t0 = time.monotonic()
        remat = self.remat
        # 先佔住，解碼期間不能再開一次
        self.run = {"run": run, "label": label, "remat": remat, "t0": t0, "peak": self.mem,
                    "peak_before": self.mem_peak, "encode_s": None}
        self.set_state("learning", f"學習 {label_name(label)}（解碼 {len(frames)} 張）")
        images = await asyncio.to_thread(lambda: [decode_image(f) for f in frames])
        bad = next((i for i, im in enumerate(images) if im is None), None)
        if not frames or bad is not None:
            self.run = None
            self.set_state("idle")
            await self.reply(ws, {"type": "learn_failed", "run": run, "reason": "bad_request",
                                  "message": "沒有畫面" if not frames else f"第 {bad + 1} 張不是 base64 的 PNG／JPEG"})
            return
        size = sum(len(f) for f in frames)
        log(f"收到 learn {run}：{label_name(label)}，{len(frames)} 張（{size / 2**20:.1f} MB），remat {'開' if remat else '關'}")
        self.set_state("learning", f"學習 {label_name(label)}")
        if not await self.to_worker({"op": "learn", "run": run, "label": label, "remat": remat, **pack(images)}):
            self.run = None
            self.set_state("idle")
            await self.reply(ws, {"type": "learn_failed", "run": run, "reason": "error", "message": "訓練程序沒有回應"})

    # ------------------------------------------------------------------ worker

    def worker_cmd(self, prepare: bool) -> list[str]:
        a = self.args
        cmd = [a.python, str(HERE / "worker.py"), "--weights", a.weights, "--project", a.project,
               "--reserve-mib", str(a.reserve_mib), "--solver", a.solver, "--total-gib", str(a.limit / 1024)]
        if prepare:
            return cmd + ["--prepare"]
        if a.reset:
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
                    out.update(topk=msg["topk"], infer_ms=msg["infer_ms"])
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
            self.send_all({"type": "learn_done", "run": r["run"], "label": r["label"], "remat": r["remat"],
                           "train_s": train_s, "encode_s": r["encode_s"] or msg.get("encode_s"),
                           "steps": msg.get("steps"), "peak_mib": round(peak, 1), "learned": self.learned})
            log(f"學完 {label_name(r['label'])}：{train_s:.1f} s，峰值 {peak:.0f} MiB，remat {'開' if r['remat'] else '關'}")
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
        if self.run:
            r, self.run = self.run, None
            limit = self.args.limit
            peak = self.run_peak(r)
            self.send_all({"type": "learn_failed", "run": r["run"], "reason": "oom" if oom else "error",
                           "elapsed_s": round(time.monotonic() - r["t0"], 2), "peak_mib": round(peak, 1),
                           "message": f"記憶體超過 {limit:.0f} MiB，訓練程序被系統終止（OOM）" if oom
                           else f"訓練程序意外結束（{why}）"})
            log(f"學習失敗：{label_name(r['label'])}，{why}，峰值 {peak:.0f} MiB")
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
    if args.http_port:
        static_site.start_in_thread(args.http_port, args.host)
    async with serve(srv.handler, args.host, args.port, max_size=16 * 2**20, ping_interval=20, ping_timeout=20):
        log(f"樹莓派 server：{srv.device}，權重 {Path(args.weights).name}，"
            f"{'不限制記憶體' if args.no_cgroup else f'worker 放在 cgroup（MemoryMax={int(args.limit)}M、不准用 swap）'}")
        log(f"WebSocket：ws://0.0.0.0:{args.port}/")
        ip = static_site.lan_ip()
        if args.http_port and ip:
            log(f"client 網頁：http://{ip}:{args.http_port}/?ws=ws://{ip}:{args.port}")
        # 自己接 SIGINT / SIGTERM：在背景啟動時 SIGINT 會被繼承成忽略，Ctrl+C 和 kill 都要能正常收尾
        stop = asyncio.Event()
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(sig, stop.set)
        srv.spawn(srv.tele.poll_vcgencmd())
        srv.spawn(srv.boot())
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
    p.add_argument("--http-port", type=int, default=8000, help="同時提供 client 網頁的埠，0 = 不提供")
    p.add_argument("--limit", type=float, default=1024, help="worker 的記憶體上限（MiB），cgroup 的 MemoryMax")
    p.add_argument("--no-cgroup", action="store_true", help="worker 不放進 cgroup（不會被 OOM kill，記憶體可以超過上限）")
    p.add_argument("--remat-off", action="store_true", help="一開始 remat 是關的")
    p.add_argument("--no-remat", action="store_true", help="不建、不載入 Rockmate 排程（只能 remat 關）")
    p.add_argument("--reset", action="store_true", help="不載入之前學過的狀態，從原本的 .pth 開始")
    p.add_argument("--reserve-mib", type=float, default=64, help="從每步預算扣掉的 Rockmate 常駐記憶體（MiB）")
    p.add_argument("--solver", default="rotor", choices=["rotor", "rockmate"], help="Rockmate 求解器")
    args = p.parse_args()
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
        sys.exit(f"埠被佔用或無法監聽：{err}（換一個 --port / --http-port 試試）")


if __name__ == "__main__":
    main()
