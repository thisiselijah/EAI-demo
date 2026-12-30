"""
objects.py：學過的物件的名稱和特徵（自動標記和即時把關用，見 ../PROTOCOL.md「自動標記」「沒看過和背景」）。

每個 label 記自訂名稱，和最多 8 段畫面的特徵（老師模型算的，見 ../jetson/teacher_server.py）。
其中一個 label 可以是「背景」（沒有物件的畫面），判斷新舊時和物件分開算。
存在 worker 的狀態旁邊：
  state/<權重>.objects.npz       名稱、特徵、哪個 label 是背景
  state/<權重>.pending/*.npy     還沒有特徵的畫面（學的時候 Jetson 連不上），檔名是 <label>-<時間>.npy
只用 numpy，不碰 torch 和 asyncio。
"""

from __future__ import annotations

import json
import os
import re
import shutil
import time
from pathlib import Path

import numpy as np

MAX_CLIPS = 8  # 每個 label 最多記幾段，超過就丟掉最舊的
NAME_MAX = 24
BACKGROUND = "背景"
# 和背景的相似度至少要這麼高、而且比每個物件都高，才說畫面是背景。比 hi（約 0.65）嚴格，因為放在同一張桌子上的
# 新物件也會像空桌子。還沒有真實資料可以校正：看 server 的 identify log 裡「背景」的相似度來調
BACKGROUND_SIM = 0.80
# 即時把關
GATE_WINDOW = 5  # 平均最近幾張
# 新的一張和前面幾張平均的相似度（減掉 mean 之後）低於這個值，就當成換了東西，重新累積。
# CORe50 前面有 1、2、3 張時：同一段影片裡 13%、6%、3% 低於它（取樣比現場疏，現場應該更少）；
# 同一個背景換成別的物件 94%、92%、92% 低於它。換成同一類的物件多半測不出來，靠 5 張的視窗換掉
SCENE_SIM = 0.35


def unit(x: np.ndarray) -> np.ndarray:
    return x / np.maximum(np.linalg.norm(x, axis=-1, keepdims=True), 1e-12)


def clean_name(name) -> str | None:
    """去掉頭尾空白；不是 1–24 個字的正常文字就回傳 None"""
    if not isinstance(name, str):
        return None
    name = name.strip()
    if not 1 <= len(name) <= NAME_MAX or any(ord(c) < 32 or ord(c) == 127 or 0xD800 <= ord(c) < 0xE000 for c in name):
        return None
    return name


class Novelty:
    """新舊物件的門檻（jetson/calibrate.py 的輸出），每個老師模型一份"""

    def __init__(self, mean, hi: float, lo: float):
        self.mean, self.hi, self.lo = mean, hi, lo

    @classmethod
    def load(cls, folder: Path, model: str) -> "Novelty | None":
        path = folder / f"novelty_{model}.npz"
        if not re.fullmatch(r"[\w.-]+", model) or not path.is_file():
            return None
        with np.load(path) as d:
            return cls(d["mean"].astype(np.float32), float(d["hi"]), float(d["lo"]))


class Window:
    """即時把關：一個 client 最近幾張畫面的特徵"""

    def __init__(self):
        self.model: str | None = None
        self.items: list[np.ndarray] = []

    def __len__(self):
        return len(self.items)

    def add(self, model: str, embedding: np.ndarray, novelty: Novelty | None) -> np.ndarray:
        """加一張，回傳平均後正規化的特徵；換了老師模型或畫面換成別的東西就從這一張重新累積"""
        e = unit(np.asarray(embedding, np.float32))
        if self.items:
            mean = novelty.mean if novelty else 0.0
            if model != self.model or e.shape != self.items[0].shape \
                    or unit(e - mean) @ unit(self.average() - mean) < SCENE_SIM:
                self.items = []
        self.model = model
        self.items = [*self.items, e][-GATE_WINDOW:]
        return self.average()

    def average(self) -> np.ndarray:
        return unit(np.mean(self.items, axis=0))


class Registry:
    def __init__(self, path: Path):
        self.path = path
        self.pending_dir = path.with_name(path.name.replace(".objects.npz", "") + ".pending")
        self.names: dict[int, str] = {}
        self.auto: set[int] = set()  # 名稱還是自動取的「未命名 #k」，之後可以換成老師建議的
        self.clips: dict[tuple[str, int], np.ndarray] = {}  # (老師模型, label) → (段數, D)
        self.background: int | None = None  # 哪個 label 是背景；使用者也可能把物件改名成「背景」，所以不看名稱
        if path.is_file():
            self._load()

    # ------------------------------------------------------------------ 存檔

    def _load(self):
        with np.load(self.path) as d:
            meta = json.loads(str(d["meta"]))
            clips = {(m, int(label)): d[f"clips{i}"] for i, (m, label) in enumerate(meta["clips"])}
        self.names = {int(k): v for k, v in meta["names"].items()}
        self.auto = set(meta["auto"])
        self.background = meta.get("background")  # 舊的檔案沒有這一欄
        self.clips = clips

    def save(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        keys = list(self.clips)
        meta = {"names": self.names, "auto": sorted(self.auto), "clips": keys, "background": self.background}
        self._write(self.path, lambda f: np.savez(f, meta=np.array(json.dumps(meta)),
                                                  **{f"clips{i}": self.clips[k] for i, k in enumerate(keys)}))

    @staticmethod
    def _write(path: Path, fn):
        """先寫暫存檔再換過去，中途斷電不會留下半個檔案"""
        tmp = path.with_name(path.name + ".tmp")
        with open(tmp, "wb") as f:
            fn(f)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)

    def clear(self):
        self.names, self.auto, self.clips, self.background = {}, set(), {}, None
        self.path.unlink(missing_ok=True)
        shutil.rmtree(self.pending_dir, ignore_errors=True)

    def keep_only(self, learned) -> list[int]:
        """丟掉 worker 沒學過的 label，回傳丟了哪些"""
        learned = set(learned)
        waiting = self.pending()
        gone = ({*self.names, *(label for _, label in self.clips), *(label for label, _ in waiting)}) - learned
        if gone:
            self.names = {k: v for k, v in self.names.items() if k in learned}
            self.auto &= learned
            if self.background in gone:
                self.background = None
            self.clips = {k: v for k, v in self.clips.items() if k[1] in learned}
            for label, path in waiting:
                if label in gone:
                    path.unlink(missing_ok=True)
            self.save()
        return sorted(gone)

    # ------------------------------------------------------------------ 名稱

    def set_name(self, label: int, name: str | None, auto: bool = False):
        """name 是 None 表示改回預設名稱"""
        self.auto.discard(label)
        if name is None:
            self.names.pop(label, None)
        else:
            self.names[label] = name
            if auto:
                self.auto.add(label)
        self.save()

    def set_background(self, label: int):
        self.background = label
        self.set_name(label, BACKGROUND)

    # ------------------------------------------------------------------ 特徵

    def add_clip(self, label: int, model: str, embedding: np.ndarray):
        e = unit(np.asarray(embedding, np.float32))[None]
        old = self.clips.get((model, label))
        if old is not None and old.shape[1] == e.shape[1]:
            e = np.concatenate([old, e])[-MAX_CLIPS:]
        self.clips[(model, label)] = e
        self.save()

    def missing(self, model: str, learned) -> list[int]:
        """學過、但沒有這個老師模型的特徵的物件：永遠比對不到。背景不是物件，不算"""
        return [label for label in learned if label != self.background and (model, label) not in self.clips]

    def match(self, model: str, embedding: np.ndarray, novelty: Novelty | None, learned) \
            -> tuple[str, list, float | None]:
        """→ (decision, 物件 [(label, 相似度), ...由像到不像], 和背景的相似度)

        new、known、unsure 只看物件：放在平常那張桌子上的新物件也會像空桌子，不能因此說它學過。
        """
        mean = novelty.mean if novelty else 0.0
        q = unit(np.asarray(embedding, np.float32) - mean)
        sims = [(label, float((unit(c - mean) @ q).max())) for (m, label), c in self.clips.items()
                if m == model and c.shape[1] == len(q)]
        sims.sort(key=lambda s: -s[1])
        back = next((s for label, s in sims if label == self.background), None)
        sims = [s for s in sims if s[0] != self.background]
        if novelty is None:
            return "unsure", sims, back
        if back is not None and back >= BACKGROUND_SIM and (not sims or back > sims[0][1]):
            return "background", sims, back
        if sims and sims[0][1] >= novelty.hi:
            return "known", sims, back
        if (not sims or sims[0][1] < novelty.lo) and not self.missing(model, learned):
            return "new", sims, back
        return "unsure", sims, back

    # ------------------------------------------------------------------ 等 Jetson 回來再算特徵的畫面

    def queue(self, label: int, frames: np.ndarray):
        self.pending_dir.mkdir(parents=True, exist_ok=True)
        old = [p for lb, p in self.pending() if lb == label]
        for p in old[:max(0, len(old) - MAX_CLIPS + 1)]:
            p.unlink(missing_ok=True)
        self._write(self.pending_dir / f"{label}-{time.time_ns()}.npy", lambda f: np.save(f, frames))

    def pending(self) -> list[tuple[int, Path]]:
        out = []
        for p in self.pending_dir.glob("*.npy"):
            m = re.fullmatch(r"(\d+)-(\d+)", p.stem)
            if m:
                out.append((int(m.group(2)), int(m.group(1)), p))
        return [(label, p) for _, label, p in sorted(out)]
