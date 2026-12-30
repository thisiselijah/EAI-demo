#!/usr/bin/env python3
# /// script
# requires-python = ">=3.9"
# dependencies = ["websockets>=14"]
# ///
"""
mock_pi.py：模擬樹莓派端，給 client 開發、排練 demo 用，也是樹莓派端的參考實作。

訊息格式和流程照 ../PROTOCOL.md。數值是模擬的，取自 EAI-project REPORT.md 的實測
（樹莓派 4、AutoFormer-S、Learn mode：60 張新的 + 300 筆 replay、batch 64、12 步）：

  ℓ = 9：每步 8.87 s，remat ×1.23（10.9 s）；凍結段 99 ms/張；remat 的 cgroup 峰值 962 MiB
  ℓ = 6：每步 15.25 s，remat ×1.31（20.0 s）；凍結段 64 ms/張；remat 的 cgroup 峰值 896 MiB
  不做 remat 的峰值是用記憶體公式估的：ℓ = 9 約 1188 MiB、ℓ = 6 約 1708 MiB，都超過 1 GiB。

remat 關掉時，預設模擬 cgroup（MemoryMax=1G）把訓練程序 OOM kill，再重啟；
加 --no-cgroup 則讓曲線超過上限、照樣學完。

用法（在 eai-demo 根目錄）：
  uv run client/mock_pi.py                 # uv 會自動裝 websockets
  pip install "websockets>=14" && python3 client/mock_pi.py
  uv run client/mock_pi.py --speed 10      # 時間加速 10 倍，快速走完整個流程
  uv run client/mock_pi.py --cut 6 --no-cgroup --no-fan
  uv run client/mock_pi.py --decide unsure      # 自動標記每次都要問；也可以是 new、known
  uv run client/mock_pi.py --teacher-offline    # Jetson 連不上
  uv run client/mock_pi.py --no-teacher         # 沒有自動標記的樹莓派
  uv run client/mock_pi.py --gate new           # 每張都說沒看過；也可以是 known、unsure、background、mismatch、off
然後開 http://localhost:8000

樹莓派端可以從這個檔案改起：把 Sim 裡模擬的部分（_learn、predict、_decide、sampler 量到的數值）換成真的模型和量測，
訊息收發（handler、broadcast、各個 _on_*）照用。
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import binascii
import json
import math
import random
import sys
import time
from dataclasses import dataclass
from pathlib import Path

try:
    from websockets.asyncio.server import broadcast, serve
    from websockets.exceptions import ConnectionClosed
except ImportError:  # pragma: no cover
    sys.exit("需要 websockets 14 以上：uv run client/mock_pi.py，或 pip install \"websockets>=14\"")

sys.path.insert(0, str(Path(__file__).resolve().parent))
import serve as static_site  # noqa: E402  同資料夾的 serve.py

PROTOCOL = 1
NUM_CLASSES = 50
REPLAY = 300
BATCH = 64
EPOCHS = 2
CATEGORIES = ["插頭轉接器", "手機", "剪刀", "燈泡", "罐子", "眼鏡", "球", "麥克筆", "杯子", "遙控器"]
# 自動標記：模擬的老師會說的名稱
NOUNS = [("cup", "杯子"), ("bowl", "碗"), ("bottle", "瓶子"), ("stapler", "釘書機"), ("mouse", "滑鼠"),
         ("toy car", "玩具車"), ("notebook", "筆記本"), ("keyring", "鑰匙圈"), ("wallet", "錢包")]
NAME_MAX = 24
BACKGROUND = "背景"
GATE_EVERY_S = 0.6  # 每隔多久比對一次（不受 --speed 影響）
GATE_FRAMES = 5  # 平均最近幾張
GATE_MIN_NEW = 3  # 至少看幾張才說沒看過


def label_name(label: int) -> str:
    return f"{CATEGORIES[label // 5]} #{label % 5 + 1}"


@dataclass(frozen=True)
class Profile:
    model: str
    cut: int
    step_s: float  # PyTorch 原生每步（batch 64），REPORT.md §11.1
    remat_ratio: float  # Rockmate 時間倍率，§11.1
    encode_s: float  # 凍結段每張，§8
    idle_mib: float  # 剛啟動、待命時的訓練程序（runtime、權重、replay buffer）
    learn_mib: float  # 學習時步與步之間（再加上 latent、梯度、momentum、glibc 碎片）
    peak_native: float  # 不做 remat 的整個 process 峰值（記憶體公式估計）
    peak_remat: float  # Rockmate 的 cgroup 峰值（§8 實測）
    reserve_mib: float  # Rockmate 排程常駐（§8）
    infer_s: float  # 辨識一張（凍結段 + 可訓練段，batch 1；估計）


PROFILES = {
    9: Profile("AutoFormer-S", 9, 8.87, 1.23, 0.099, 470, 640, 1188, 962, 62, 0.17),
    6: Profile("AutoFormer-S", 6, 15.25, 1.31, 0.064, 480, 660, 1708, 896, 90, 0.16),
}


class OomKilled(Exception):
    pass


class Sim:
    """模擬的樹莓派：記憶體、溫度、時脈、辨識、Learn mode"""

    def __init__(self, args):
        self.args = args
        self.prof = PROFILES[args.cut]
        self.speed = max(0.1, args.speed)
        self.limit = float(args.limit)
        self.cgroup = not args.no_cgroup
        self.fan = not args.no_fan
        self.rng = random.Random(args.seed)
        self.clients: set = set()

        self.remat = not args.remat_off
        self.state = "idle"
        self.detail = ""
        self.learned = set(args.known)
        self.task: asyncio.Task | None = None
        self.infer_lock = asyncio.Lock()
        self._bg: set = set()

        # 自動標記
        self.has_teacher = not args.no_teacher
        self.online = not args.teacher_offline
        self.names: dict = {}  # label → 自訂名稱
        self.pending = None  # 等使用者回答的 proposal：{run, ws, n, seen, label, name, timer}
        self.seen: dict = {}  # label → 學過的畫面；同一批畫面再來一次就認得
        self.asked = 0
        self.last_label = None  # 最近用自動標記學會的（或背景），沒有正確答案的畫面就猜它

        # 沒看過和背景
        self.gate = args.gate if self.has_teacher else "off"
        self.has_background = not args.no_background
        self.background = None  # 背景類別的 label
        self.background_gt: set = set()  # 拍背景時畫面附的 gt：同一個資料夾的其他張也當成背景
        self.gates: dict = {}  # ws → {gt, key, frames, at, result}

        # 訓練程序（worker）的狀態
        self.alive = True
        self.schedule_loaded = False  # Rockmate 排程已載入（換 process 或切換 remat 後要重新載入）
        self.learned_once = False
        self.mem = self.prof.idle_mib
        self.peak = self.mem  # 訓練程序啟動以來的峰值（telemetry 的 mem_peak_mib）
        self.run_peak = None  # 這次學習的峰值（learn_done 的 peak_mib）
        self.activity = "idle"  # idle | infer | learn | load | dead
        self._oom_since = None

        self.temp = 46.0 if self.fan else 52.0
        self.mhz = 600.0
        self.clock_cap = 1800.0
        self.throttled = 0

    # ------------------------------------------------------------------ 訊息

    def hello(self) -> dict:
        return {
            "type": "hello", "protocol": PROTOCOL,
            "device": "Raspberry Pi 4 Model B 8 GB（模擬）",
            "model": self.prof.model, "cut": self.prof.cut,
            "num_classes": NUM_CLASSES, "input_size": 128, "mem_limit_mib": self.limit,
            "remat": self.remat, "state": self.state, "detail": self.detail,
            "learned": sorted(self.learned),
            **self.extra_fields(),
        }

    def extra_fields(self) -> dict:
        out = {}
        if self.has_teacher:
            out["teacher"] = {"online": self.online, "model": "pe-core-s16"}
        if self.has_background:
            out["background"] = self.background
        if out:
            out["names"] = {str(k): v for k, v in sorted(self.names.items())}
        return out

    def objects(self) -> list:
        """學過的物件，不含背景"""
        return sorted(self.learned - {self.background})

    def free_label(self):
        """從後面排，少佔到要手動學的"""
        return next((c for c in reversed(range(NUM_CLASSES)) if c not in self.learned), None)

    def name_of(self, label: int) -> str:
        return self.names.get(label) or label_name(label)

    def send_all(self, msg: dict):
        broadcast(self.clients, json.dumps(msg, ensure_ascii=False))

    @staticmethod
    async def reply(ws, msg: dict):
        try:
            await ws.send(json.dumps(msg, ensure_ascii=False))
        except ConnectionClosed:
            pass

    def set_state(self, state: str, detail: str = ""):
        self.state, self.detail = state, detail
        self.send_all({"type": "status", "state": state, "detail": detail, "remat": self.remat,
                       **self.extra_fields()})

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
                    t = asyncio.create_task(self._on_frame(ws, msg))
                    self._bg.add(t)  # 留著參照，task 才不會被回收
                    t.add_done_callback(self._bg.discard)
                elif kind == "set_remat":
                    await self._on_set_remat(ws, msg)
                elif kind == "learn":
                    await self._on_learn(ws, msg)
                elif kind == "learn_background" and self.has_background:
                    await self._on_learn(ws, msg, background=True)
                elif kind == "identify" and self.has_teacher:
                    await self._on_identify(ws, msg)
                elif kind == "confirm" and self.has_teacher:
                    await self._on_confirm(ws, msg)
                elif kind == "rename" and self.has_teacher:
                    await self._on_rename(ws, msg)
                # 其他 type 忽略（協定規定）
        except ConnectionClosed:
            pass
        finally:
            self.clients.discard(ws)
            self.gates.pop(ws, None)
            if self.pending and self.pending["ws"] is ws:  # 沒有人可以回答了
                self._drop_pending()
            log(f"client 離開：{peer}（剩 {len(self.clients)} 個）")

    async def _on_set_remat(self, ws, msg):
        want = bool(msg.get("enabled"))
        if self.state != "idle":
            await self.reply(ws, {"type": "error", "ref": "set_remat", "message": "學習或載入中不能切換 remat"})
            return
        if want != self.remat:
            self.remat = want
            self.schedule_loaded = False
            log(f"remat {'開' if want else '關'}")
        self.set_state(self.state, self.detail)

    async def _on_learn(self, ws, msg, background=False):
        run = msg.get("run")
        label = msg.get("label")
        if background:
            label = self.background if self.background is not None else self.free_label()
        if self.state != "idle" or (self.task and not self.task.done()):
            await self.reply(ws, {"type": "learn_failed", "run": run, "reason": "busy", "message": "樹莓派正在學習或載入中"})
            return
        if background and label is None:
            await self.reply(ws, {"type": "learn_failed", "run": run, "reason": "bad_request", "message": f"{NUM_CLASSES} 個位置都用完了，沒有地方放背景"})
            return
        if not isinstance(label, int) or not 0 <= label < NUM_CLASSES or (label == self.background and not background):
            text = "這個位置是背景" if label is not None and label == self.background else f"label 要是 0–{NUM_CLASSES - 1}"
            await self.reply(ws, {"type": "learn_failed", "run": run, "reason": "bad_request", "message": text})
            return
        frames = await self._checked_frames(ws, msg)
        if frames is None:
            return
        size = sum(len(f) for f in frames)
        log(f"收到 {msg['type']} {run}：{BACKGROUND if background else self.name_of(label)}，{len(frames)} 張（{msg.get('format')}，{size / 2**20:.1f} MB），remat {'開' if self.remat else '關'}")
        if background:
            self._remember_background_gt(ws)
        self.task = asyncio.create_task(self._learn(run, label, len(frames), name=BACKGROUND if background else None,
                                                    seen=set(frames), background=background))

    async def _checked_frames(self, ws, msg):
        """learn、identify 的 frames；有問題就回 learn_failed 並回傳 None"""
        frames = msg.get("frames") or []
        bad = next((i for i, f in enumerate(frames) if decode_image(f) is None), None)
        if frames and bad is None:
            return frames
        await self.reply(ws, {"type": "learn_failed", "run": msg.get("run"), "reason": "bad_request",
                              "message": "沒有畫面" if not frames else f"第 {bad + 1} 張不是 base64 的 PNG／JPEG"})
        return None

    # ------------------------------------------------------------------ 自動標記（老師是模擬的）

    async def _on_identify(self, ws, msg):
        run = msg.get("run")
        if self.state != "idle" or (self.task and not self.task.done()) or self.pending:
            await self.reply(ws, {"type": "learn_failed", "run": run, "reason": "busy",
                                  "message": "上一個問題還沒回答" if self.pending else "樹莓派正在學習或載入中"})
            return
        frames = await self._checked_frames(ws, msg)
        if frames is None:
            return
        self.set_state("identifying", "詢問 Jetson" if self.online else "Jetson 連不上")
        self.task = asyncio.create_task(self._identify(ws, run, frames))

    async def _identify(self, ws, run, frames):
        await asyncio.sleep(self.args.teacher_s)
        p = self._decide(set(frames))
        proposal = {"type": "proposal", "run": run, **p, "expires_s": self.args.expires}
        log(f"identify {run}：{p['decision']}{'（直接學）' if p['auto'] else ''}，{p['name'] or '沒有空位'}")
        await self.reply(ws, proposal)
        if p["auto"]:
            await self._learn(run, p["label"], len(frames), name=p["name"], seen=set(frames), auto=True)
            return
        if ws in self.clients:
            self.pending = {"run": run, "ws": ws, "n": len(frames), "seen": set(frames), "label": p["label"], "name": p["name"],
                            "timer": asyncio.get_running_loop().call_later(self.args.expires, self._expire)}
        self.set_state("idle")

    def _decide(self, seen: set) -> dict:
        """真的樹莓派用老師給的特徵比；這裡：看過的畫面是 known，沒看過的輪流是 new（直接學）、unsure"""
        rng = self.rng
        noun = NOUNS[sum(map(len, seen)) % len(NOUNS)]
        match = max(self.seen, key=lambda c: len(self.seen[c] & seen), default=None)
        if match is not None and len(self.seen[match] & seen) * 2 < len(seen):
            match = None
        decision = self.args.decide
        if decision == "auto":
            decision = "known" if match is not None else ("new", "unsure")[self.asked % 2]
            if match is None:
                self.asked += 1
        if self.online and self.background is not None and (
                decision == "background" or (decision == "known" and match == self.background)):
            only_background, decision = True, "known"
        else:
            only_background = False
        objects = self.objects()
        if not self.online or decision == "background" or (decision == "known" and not only_background and not objects):
            decision = "unsure"
        label = self.free_label()
        if decision == "new" and label is None:
            decision = "unsure"

        candidates = []
        if only_background:
            candidates = [{"label": self.background, "name": BACKGROUND, "sim": 0.93}]
        elif self.online and objects:
            pool = sorted(objects, key=lambda c: (c != match, c not in self.names, rng.random()))[:3]
            top = {"known": 0.86, "unsure": 0.41, "new": 0.18}[decision]
            candidates = [{"label": c, "name": self.name_of(c), "sim": round(top - 0.07 * i - rng.uniform(0, 0.03), 2)}
                          for i, c in enumerate(pool)]
        others = rng.sample([n for n in NOUNS if n != noun], 4)
        scores = [0.31, 0.27, 0.12, 0.08, 0.05]
        names = [{"en": en, "zh": zh, "score": s} for (en, zh), s in zip([noun, *others], scores)] if self.online else []
        base = noun[1] if self.online else "未命名"
        used = {self.name_of(c) for c in self.learned}
        name = next(f"{base} #{k}" for k in range(1, NUM_CLASSES + 2) if f"{base} #{k}" not in used)
        return {"decision": decision, "auto": decision == "new", "teacher": self.online,
                "label": label, "name": name if label is not None else None, "candidates": candidates, "names": names}

    def _drop_pending(self):
        p, self.pending = self.pending, None
        if p:
            p["timer"].cancel()
        return p

    def _expire(self):
        if self.pending:
            log(f"identify {self.pending['run']}：沒有人回答，取消")
            self._drop_pending()
            self.set_state(self.state, self.detail)

    async def _on_confirm(self, ws, msg):
        async def refuse(text):
            await self.reply(ws, {"type": "error", "ref": "confirm", "message": text})

        run = msg.get("run")
        if not self.pending or self.pending["run"] != run:
            await refuse("這個問題已經過期")
            return
        if msg.get("action") == "cancel":
            self._drop_pending()
            self.set_state(self.state, self.detail)
            return
        if self.state != "idle" or (self.task and not self.task.done()):
            await refuse("樹莓派正在學習或載入中")
            return
        label, name = msg.get("label"), msg.get("name")
        name = name.strip() if isinstance(name, str) else ""
        if len(name) > NAME_MAX:
            await refuse(f"名稱最多 {NAME_MAX} 個字")
            return
        if label is None:
            label = self.pending["label"]
            if label is None or label in self.learned:  # 沒有空位，或等待時被別的 client 用掉
                await refuse("沒有位置可以放新物件")
                return
            name = name or self.pending["name"]
        elif label not in self.learned:
            await refuse("沒有學過這個物件")
            return
        p = self._drop_pending()
        background = label is not None and label == self.background
        if background:
            self._remember_background_gt(ws)
        self.task = asyncio.create_task(self._learn(run, label, p["n"], name=None if background else name or None,
                                                    seen=p["seen"], auto=True, background=background))

    async def _on_rename(self, ws, msg):
        label, name = msg.get("label"), msg.get("name")
        name = name.strip() if isinstance(name, str) else None
        if label not in self.objects() or name is None or len(name) > NAME_MAX:
            text = "背景不能改名" if label is not None and label == self.background else "沒有學過這個物件" if label not in self.learned else f"名稱要是 1–{NAME_MAX} 個字"
            await self.reply(ws, {"type": "error", "ref": "rename", "message": text})
            return
        if name:
            self.names[label] = name
        else:
            self.names.pop(label, None)
        log(f"{label_name(label)} 改名為 {self.name_of(label)}")
        self.set_state(self.state, self.detail)

    async def _on_frame(self, ws, msg):
        fid = msg.get("id")
        if self.state != "idle" or not self.alive or self.infer_lock.locked():
            await self.reply(ws, {"type": "prediction", "id": fid, "skipped": "busy"})
            return
        if decode_image(msg.get("image")) is None:
            await self.reply(ws, {"type": "error", "ref": "frame", "message": "frame 的 image 不是 base64 的 PNG／JPEG"})
            await self.reply(ws, {"type": "prediction", "id": fid, "skipped": "bad_image"})
            return
        async with self.infer_lock:
            self.activity = "infer"
            seconds = self.prof.infer_s * self.slowdown() * self.rng.uniform(0.9, 1.15) / self.speed
            await asyncio.sleep(seconds)
            if self.activity == "infer":
                self.activity = "idle"
        gt = msg.get("gt") if isinstance(msg.get("gt"), int) else None
        what = self._subject(gt, msg["image"])
        topk = self.predict(gt, empty=what is not None and what == self.background)
        out = {"type": "prediction", "id": fid, "topk": topk, "infer_ms": round(seconds * 1000, 1)}
        gate = self._gate(ws, gt, what, topk)
        if gate:
            out["gate"] = gate
        await self.reply(ws, out)

    # ------------------------------------------------------------------ 沒看過和背景（模擬）

    def _remember_background_gt(self, ws):
        gt = self.gates.get(ws, {}).get("gt")
        if gt is not None and gt not in self.learned:
            self.background_gt.add(gt)

    def _subject(self, gt, image):
        """這張畫面其實是哪個學過的類別（可能是背景），None 是沒看過。
        真的樹莓派用 Jetson 的特徵比；這裡看畫面學過沒有，再看正確答案。
        兩個都沒有（攝影機）就猜最近學會的那個，所以攝影機換了東西也看不出來，要試的話用 --gate"""
        if self.background is not None and (image in self.seen.get(self.background, ()) or (gt in self.background_gt and gt not in self.learned)):
            return self.background
        if gt is not None:
            return gt if gt in self.learned else None
        return next((c for c, seen in self.seen.items() if image in seen), self.last_label)

    def _gate(self, ws, gt, what, topk):
        now = time.monotonic()
        g = self.gates.setdefault(ws, {"gt": None, "key": None, "frames": 0, "at": -math.inf, "result": None})
        g["gt"] = gt
        if self.gate == "off" or not self.online:
            g["result"] = None
            return None
        old, old_at = g["result"], g["at"]  # 比對要花時間，附的是上一次的結果
        if now - g["at"] >= GATE_EVERY_S:
            key = (gt, what)
            g["frames"] = min(GATE_FRAMES, g["frames"] + 1) if key == g["key"] and now - g["at"] < 5 else 1
            g["key"], g["at"] = key, now
            g["result"] = self._decide_gate(what, topk[0]["label"], g["frames"])
        if old is None or now - old_at > 5:
            return None
        return {**old, "age_s": round(now - old_at, 2)}

    def _decide_gate(self, what, top, frames) -> dict:
        decision = self.gate
        near, sim = top if top in self.learned else None, 0.21  # 最像的學過類別
        if decision == "auto":
            if what is None:
                decision = "new" if frames >= GATE_MIN_NEW and self.learned else "unsure"
            else:
                near, sim = what, 0.86
                decision = "background" if what == self.background else "known"
        elif decision == "mismatch":  # 像另一個物件，和分類的答案不同
            near, sim = next((c for c in self.objects() if c != top), near), 0.74
            decision = "known"
        elif decision == "background":
            near, sim = self.background, 0.93
        elif decision == "known":
            sim = 0.86
        elif decision == "unsure":
            sim = 0.45
        out = {"decision": decision, "frames": frames}
        if near is not None:
            out.update(label=near, name=self.name_of(near), sim=round(sim + self.rng.uniform(-0.03, 0.03), 2))
        return out

    # ------------------------------------------------------------------ 辨識（模擬）

    def predict(self, gt: int | None, empty: bool = False) -> list:
        """學過的物件大多答對；沒學過的會被認成同一類裡學過的物件（真的模型也會這樣）"""
        rng = self.rng
        everything = sorted(self.learned) or list(range(NUM_CLASSES))
        pool = self.objects() or everything
        if empty:
            top, p1 = self.background, rng.uniform(0.8, 0.98)
        elif gt is not None and 0 <= gt < NUM_CLASSES:
            if gt in self.learned:
                siblings = [c for c in pool if c != gt and c // 5 == gt // 5]
                top = gt if rng.random() < 0.95 or not siblings else rng.choice(siblings)
                p1 = rng.uniform(0.62, 0.97) if top == gt else rng.uniform(0.38, 0.55)
            else:
                same = [c for c in pool if c // 5 == gt // 5]
                cands = same or pool
                top = cands[gt % len(cands)]
                p1 = rng.uniform(0.35, 0.7)
        else:
            top = self.last_label if self.last_label in pool else pool[int(time.time() / 3) % len(pool)]
            p1 = rng.uniform(0.3, 0.6)
        others = [c for c in everything if c != top]
        others.sort(key=lambda c: (c // 5 != top // 5, rng.random()))
        rest = others[:4]
        left = 1 - p1
        weights = [0.45, 0.25, 0.17, 0.13][: len(rest)]
        probs = [left * w / sum(weights) * rng.uniform(0.7, 1.0) for w in weights] if rest else []
        named = lambda c: {"name": self.names[c]} if c in self.names else {}  # noqa: E731
        out = [{"label": top, "prob": round(p1, 4), **named(top)}]
        out += [{"label": c, "prob": round(min(p, p1 * 0.95), 4), **named(c)} for c, p in zip(rest, sorted(probs, reverse=True))]
        return out

    # ------------------------------------------------------------------ Learn mode（模擬）

    def slowdown(self) -> float:
        """過熱降頻時變慢（閒置時 governor 降到 600 MHz 不算，一有負載就會拉回最高時脈）"""
        return 1800 / self.clock_cap

    async def _run_for(self, seconds: float, mem_at):
        """模擬一段 seconds 秒（模擬時間）的工作，期間記憶體照 mem_at(p)，p 從 0 到 1"""
        loop = asyncio.get_running_loop()
        real = seconds / self.speed
        t0 = loop.time()
        while True:
            p = (loop.time() - t0) / real if real > 0 else 1.0
            if p >= 1:
                break
            self._set_mem(mem_at(p))
            await asyncio.sleep(0.04)
        self._set_mem(mem_at(1.0))

    def _set_mem(self, value: float):
        if self.cgroup and value >= self.limit:
            # cgroup 到上限：先回收、卡住一下，撐不住就被 OOM killer 終止
            self.mem = self.limit - self.rng.uniform(0, 3)
            self._track_peak()
            now = time.monotonic()
            if self._oom_since is None:
                self._oom_since = now
            elif now - self._oom_since > 0.3 / self.speed:  # 沒有 swap 時回收不了多少，很快就會 OOM
                self._oom_since = None
                raise OomKilled()
            return
        self._oom_since = None
        self.mem = value
        self._track_peak()

    def _track_peak(self):
        if self.run_peak is not None and self.mem > self.run_peak:
            self.run_peak = self.mem

    def _steps(self, n_new: int) -> int:
        return math.ceil((n_new + REPLAY) / BATCH) * EPOCHS

    def _step_shape(self, p: float, remat: bool) -> float:
        """一個訓練步裡 activation 佔峰值的比例（0–1）"""
        if not remat:
            if p < 0.33:  # 前向：activation 越存越多
                return p / 0.33
            if p < 0.95:  # 反向：一層一層釋放
                q = (p - 0.33) / 0.62
                return max(0.08, 1 - math.floor(q * 10) / 10)
            return 0.08 * (1 - (p - 0.95) / 0.05)
        # Rockmate：前向只留一部分，反向時分段重算，出現幾個較矮的峰
        envelope = min(1.0, p / 0.3) if p < 0.3 else max(0.0, 1 - (p - 0.3) / 0.7)
        bumps = 0.55 + 0.45 * abs(math.sin(math.pi * p * 4))
        return min(1.0, (0.35 + 0.65 * envelope) * bumps) if p < 0.97 else 0.05

    async def _learn(self, run, label: int, n: int, name: str | None = None, seen=None, auto: bool = False,
                     background: bool = False):
        old_name = self.names.get(label)
        if name:
            self.names[label] = name  # 一開始學就送出去，其他 client 才知道在學什麼
        ok = False
        try:
            ok = await self._learn_steps(run, label, n, background)
            if ok:
                self.seen[label] = self.seen.get(label, set()) | (seen or set())
                if auto or background:
                    self.last_label = label
        finally:
            if not ok and name and label not in self.learned:  # 沒學成的新物件不留名稱
                if old_name:
                    self.names[label] = old_name
                else:
                    self.names.pop(label, None)
                self.set_state(self.state, self.detail)

    async def _learn_steps(self, run, label: int, n: int, background: bool = False) -> bool:
        prof = self.prof
        loop = asyncio.get_running_loop()
        t0 = loop.time()
        remat = self.remat
        elapsed = lambda: round(loop.time() - t0, 2)  # noqa: E731  實際經過的秒數（--speed 加速時會比真的樹莓派短）
        steps = self._steps(n)
        self.run_peak = self.mem

        def progress(phase, step, total, **extra):
            self.send_all({"type": "learn_progress", "run": run, "phase": phase, "step": step, "steps": total,
                           "elapsed_s": elapsed(), "label": label, "remat": remat, **extra})

        try:
            self.activity = "learn"
            self.set_state("learning", f"學習 {self.name_of(label)}")
            base = prof.learn_mib if self.learned_once else (prof.idle_mib + prof.learn_mib) / 2

            if remat and not self.schedule_loaded:
                self.set_state("learning", "載入 remat 排程（快取）")
                start = self.mem
                await self._run_for(1.5, lambda p: start + prof.reserve_mib * min(1, p * 1.5))
                self.schedule_loaded = True
            reserve = prof.reserve_mib if remat else 0.0

            # 凍結段：把新影像算成 latent
            self.set_state("learning", "凍結段編碼")
            start = self.mem
            per = prof.encode_s * self.slowdown()
            for i in range(0, n, 10):
                k = min(10, n - i)
                await self._run_for(per * k, lambda p, i=i: start + 70 * min(1, (i + p * k) / 5))
                progress("encode", i + k, n)
            encode_s = elapsed()

            # 可訓練段：12 步
            peak = prof.peak_remat if remat else prof.peak_native
            floor_ = base + reserve
            await self._run_for(0.6, lambda p: start + 70 + (floor_ - start - 70) * p)
            progress("train", 0, steps)
            loss = self.rng.uniform(2.6, 3.1)
            for s in range(steps):
                self.set_state("learning", f"第 {s + 1} / {steps} 步")
                dur = prof.step_s * (prof.remat_ratio if remat else 1.0) * self.slowdown() * self.rng.uniform(0.97, 1.04)
                await self._run_for(dur, lambda p: floor_ + (peak - floor_) * self._step_shape(p, remat) + self.rng.uniform(-3, 3))
                loss *= self.rng.uniform(0.78, 0.9)
                progress("train", s + 1, steps, loss=round(loss, 4))

            self.learned.add(label)
            if background:
                self.background = label
            self.learned_once = True
            train_s = elapsed()
            run_peak = self.run_peak
            self.run_peak = None
            await self._run_for(0.5, lambda p: floor_ - (floor_ - (prof.learn_mib + reserve)) * p)
            self.send_all({"type": "learn_done", "run": run, "label": label, "remat": remat, "train_s": train_s,
                           "encode_s": encode_s, "steps": steps, "peak_mib": round(run_peak, 1), "learned": sorted(self.learned)})
            log(f"學完 {self.name_of(label)}：{train_s:.1f} s，峰值 {run_peak:.0f} MiB，remat {'開' if remat else '關'}")
            self.activity = "idle"
            self.set_state("idle")
            return True
        except OomKilled:
            self.run_peak = None
            log(f"OOM：remat 關、記憶體到 {self.limit:.0f} MiB，訓練程序被終止，重啟中")
            self.send_all({"type": "learn_failed", "run": run, "reason": "oom", "elapsed_s": elapsed(),
                           "peak_mib": round(self.limit, 1),
                           "message": f"記憶體超過 {self.limit:.0f} MiB，訓練程序被系統終止（OOM）"})
            await self._restart_worker()
        except asyncio.CancelledError:
            raise
        except Exception as err:  # 模擬程式本身的錯誤也照協定回報
            self.run_peak = None
            log(f"學習失敗：{err!r}")
            self.send_all({"type": "learn_failed", "run": run, "reason": "error", "message": str(err)})
            self.activity = "idle"
            self.set_state("idle")
        return False

    async def _restart_worker(self):
        """OOM 之後：程序消失 → 重新啟動 → 載入模型和上一次存的 replay buffer"""
        self.alive = False
        self.activity = "dead"
        self.mem = 0.0
        self.set_state("loading", "OOM 後重新啟動訓練程序")
        await asyncio.sleep(0.8 / min(self.speed, 4))
        self.alive = True
        self.schedule_loaded = False
        self.activity = "load"
        self.peak = 0.0
        await self._run_for(1.6, lambda p: 215 * p)  # Python + torch
        await self._run_for(2.0, lambda p: 215 + ((self.prof.learn_mib if self.learned_once else self.prof.idle_mib) - 215) * p)
        self.activity = "idle"
        self.set_state("idle")

    # ------------------------------------------------------------------ 量測（模擬）

    async def sampler(self):
        """每 0.05 秒更新溫度、時脈；每 0.25 秒送一則 telemetry（記憶體取這段期間的最大值）"""
        tick = 0
        interval_max = 0.0
        last = time.monotonic()
        while True:
            await asyncio.sleep(0.05)
            now = time.monotonic()
            dt = (now - last) * self.speed
            last = now
            load = {"idle": 0.015, "infer": 0.3, "learn": 0.985, "load": 0.35, "dead": 0.0}[self.activity]
            ambient, rise = (40.0, 18.0) if self.fan else (44.0, 46.0)
            target = ambient + rise * load
            self.temp += (target - self.temp) * (1 - math.exp(-dt / 45.0))
            if self.temp >= 80:
                self.throttled |= 0xE | 0xE0000  # 限頻、降頻中、溫度軟限制（現在和曾經）
                self.clock_cap = max(1000.0, 1800 - (self.temp - 79.5) * 110)
            else:
                self.throttled &= ~0xF
                self.clock_cap = 1800.0
            self.mhz = self.clock_cap if load >= 0.1 else 600.0
            mem = self.mem + (self.rng.uniform(-2.5, 2.5) if self.alive else 0)
            mem = max(0.0, min(mem, self.limit) if self.cgroup else mem)  # cgroup 的 memory.current 不會超過 memory.max
            interval_max = max(interval_max, mem)
            self.peak = max(self.peak, mem)
            tick += 1
            if tick % 5 == 0:
                cpu = load * 400 * self.rng.uniform(0.96, 1.01) if load > 0 else 0
                self.send_all({
                    "type": "telemetry", "t": round(time.time(), 3),
                    "mem_mib": round(interval_max, 1), "mem_peak_mib": round(self.peak, 1),
                    "mem_limit_mib": self.limit, "temp_c": round(self.temp + self.rng.uniform(-0.3, 0.3), 1),
                    "arm_mhz": round(self.mhz), "throttled": hex(self.throttled), "cpu_pct": round(cpu, 1),
                })
                interval_max = 0.0


def decode_image(b64) -> bytes | None:
    """base64 → bytes；不是 PNG／JPEG 就回傳 None"""
    if not isinstance(b64, str) or not b64:
        return None
    try:
        data = base64.b64decode(b64, validate=True)
    except (binascii.Error, ValueError):
        return None
    if data.startswith(b"\x89PNG\r\n\x1a\n") or data.startswith(b"\xff\xd8\xff"):
        return data
    return None


def log(text: str):
    print(f"{time.strftime('%H:%M:%S')}  {text}", flush=True)


def parse_known(s: str) -> list:
    if not s.strip():
        return []
    out = []
    for part in s.split(","):
        v = int(part)
        if not 0 <= v < NUM_CLASSES:
            raise argparse.ArgumentTypeError(f"物件編號要在 0–{NUM_CLASSES - 1}：{v}")
        out.append(v)
    return out


async def main_async(args):
    sim = Sim(args)
    if args.http_port:
        static_site.start_in_thread(args.http_port, args.host)
    async with serve(sim.handler, args.host, args.port, max_size=16 * 2**20, ping_interval=20, ping_timeout=20):
        prof = sim.prof
        log(f"模擬樹莓派：{prof.model} ℓ = {prof.cut}，remat {'開' if sim.remat else '關'}，"
            f"{'cgroup 1 GiB（remat 關會 OOM）' if sim.cgroup else '不限制記憶體（remat 關會超過上限）'}，"
            f"{'有' if sim.fan else '沒有'}風扇" + (f"，時間加速 {sim.speed:g} 倍" if sim.speed != 1 else ""))
        log(f"WebSocket：ws://localhost:{args.port}/")
        if args.http_port:
            log(f"client 網頁：http://localhost:{args.http_port}/")
            ip = static_site.lan_ip()
            if ip:
                log(f"同網路的其他裝置：http://{ip}:{args.http_port}/?ws=ws://{ip}:{args.port}")
        log(f"一開始學過的物件：{', '.join(label_name(c) for c in sorted(sim.learned)) or '沒有'}")
        if sim.has_teacher:
            how = {"auto": "看過的畫面認得，沒看過的輪流直接學、詢問"}.get(args.decide, f"一律 {args.decide}")
            log(f"自動標記：{how if sim.online else 'Jetson 連不上，每次都要自己取名'}；即時把關：{sim.gate if sim.online else '沒有'}")
        log("Ctrl+C 結束")
        await sim.sampler()


def main():
    p = argparse.ArgumentParser(description="模擬樹莓派端（訊息格式照 PROTOCOL.md）")
    p.add_argument("--host", default="0.0.0.0")
    p.add_argument("--port", type=int, default=8765, help="WebSocket 埠")
    p.add_argument("--http-port", type=int, default=8000, help="同時提供 client 網頁的埠，0 = 不提供")
    p.add_argument("--cut", type=int, choices=sorted(PROFILES), default=9, help="切點 ℓ")
    p.add_argument("--speed", type=float, default=1.0, help="時間加速倍數，例如 10")
    p.add_argument("--limit", type=float, default=1024, help="記憶體上限（MiB）")
    p.add_argument("--no-cgroup", action="store_true", help="不模擬 cgroup：remat 關時超過上限也照樣學完")
    p.add_argument("--no-fan", action="store_true", help="沒有風扇：學習時溫度升到 80 °C 以上並降頻")
    p.add_argument("--remat-off", action="store_true", help="一開始 remat 是關的")
    p.add_argument("--known", type=parse_known, default=[c * 5 for c in range(10)],
                   help="一開始學過的物件（0–49，逗號分隔），預設每類第 1 個，像 NICv2 的第 0 批")
    p.add_argument("--decide", choices=["auto", "new", "known", "unsure", "background"], default="auto",
                   help="自動標記的判斷；auto：看過的畫面是 known，沒看過的輪流是 new、unsure；background 要先拍過背景")
    p.add_argument("--gate", choices=["auto", "new", "known", "unsure", "background", "mismatch", "off"], default="auto",
                   help="即時把關的判斷；auto：學過的是 known，沒學過的看幾張後是 new；mismatch：像另一個物件；off：不附 gate")
    p.add_argument("--no-background", action="store_true", help="不支援拍背景（hello 沒有 background 欄位）")
    p.add_argument("--teacher-offline", action="store_true", help="有自動標記，但 Jetson 連不上")
    p.add_argument("--no-teacher", action="store_true", help="沒有自動標記（hello 沒有 teacher 欄位）")
    p.add_argument("--teacher-s", type=float, default=1.5, help="老師回答要幾秒（不受 --speed 影響）")
    p.add_argument("--expires", type=float, default=120, help="詢問幾秒沒回答就取消")
    p.add_argument("--seed", type=int, default=0)
    args = p.parse_args()
    try:
        asyncio.run(main_async(args))
    except KeyboardInterrupt:
        pass
    except OSError as err:
        sys.exit(f"埠被佔用或無法監聽：{err}（換一個 --port / --http-port 試試）")


if __name__ == "__main__":
    main()
