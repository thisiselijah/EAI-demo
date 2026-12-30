#!/usr/bin/env python3
"""
worker.py：樹莓派端的模型程序（辨識和 Learn mode），由 server.py 啟動，放在 1 GiB 的 cgroup 裡。

和 server.py 之間用 stdin / stdout 傳 JSON，一行一則：
  server → worker  {"op": "infer", "id": 7, "shape": [1, 128, 128, 3], "data": "<base64 uint8>"}
                   {"op": "learn", "run": "r3", "label": 11, "shape": [60, 128, 128, 3], "data": "..."}
                   {"op": "quit"}
  worker → server  {"ev": "loading", "detail": "..."}
                   {"ev": "ready", "model": ..., "cut": ..., "learned": [...], "remat_ok": true, ...}
                   {"ev": "prediction", "id": 7, "topk": [...], "infer_ms": 12.3}
                   {"ev": "progress", "phase": "encode" | "train", "step": 3, "steps": 12, "loss": 1.9}
                   {"ev": "learn_done", "label": 11, "encode_s": 4.1, "steps": 12, "learned": [...]}
                   {"ev": "learn_failed", "message": "..."}
影像由 server 解碼成 uint8 (N, H, W, 3) 才傳過來，worker 不用 PIL。
torch、Rockmate 印到 stdout 的東西會被轉到 stderr，不會弄亂訊息。

模型：EAI-project 匯出的子網路（autoformer_cl/export_subnet.py 的格式：config、state_dict、cut、supernet、
sample_config、name），在 ℓ = cut 切成凍結段和可訓練段，兩段共用同一份參數。

Learn mode（和 src.cl.LatentReplay、src.nas.LearnMode 相同）：新的 latent + replay buffer 抽 300 筆、
batch 64、2 epochs、SGD momentum 0.9、FP16 buffer 1500 筆、新舊不合併。
每步固定 64 筆（最後一批從這次的資料再隨機補滿），Rockmate 排程是依這個形狀求的；
buffer 有 300 筆以上時是 (60 + 300) / 64 → 6 批 × 2 epochs = 12 步。
物件還少時照 2 epochs 算只有幾步，所以第二個物件起至少跑 MIN_STEPS 步。

只在學過的類別（加上正在學的）之間算交叉熵，辨識時也只在學過的類別裡選。和 src.cl 不同（那邊第 0 批就有 10 類）：
這裡一次只來一個物件，如果和全部 50 類一起算，學第一個物件時會把其他類別的 logit 壓得很低，之後每個新物件的
loss 從 10 以上開始，常常學不進去或蓋掉舊的。

logits 蒸餾（--distill ALPHA，DER++ 的做法，0 = 關閉）：每次學完，替剛寫進 buffer 的 latent 存下模型當時的
logits（FP16，還沒學過的類別是 NaN）；之後 loss = 交叉熵 + ALPHA × MSE（現在的 logits, 存下的 logits），
MSE 只算 replay 的樣本和不是 NaN 的欄位（NaN 的欄位當作誤差 0，固定除以 50 類）。loss 在模型外面算，Rockmate 排程不受影響。

remat：Rockmate 排程由 `--prepare`（server 啟動時在 cgroup 外先跑一次）建好存進快取，
worker 啟動時從快取載入；切換 remat 只換訓練時用哪個 forward，參數和 optimizer 共用。

學過的狀態（可訓練段參數、optimizer、replay buffer、學過的物件）每次學完另存到 --state，
不覆蓋原本的 .pth；OOM 被終止後重啟會從這裡恢復。

單獨測試（在 EAI-project 根目錄）：
  uv run --extra remat python ../EAI-demo/raspberry/worker.py --weights weights/nas-p2_l11_128.pth --prepare
"""

from __future__ import annotations

import argparse
import base64
import gc
import json
import math
import os
import random
import sys
import time
from pathlib import Path

# stdout 只留給訊息：先複製一份給自己用，再把 fd 1 指到 stderr
_OUT = os.fdopen(os.dup(1), "w", buffering=1, encoding="utf-8")
os.dup2(2, 1)
sys.stdout = sys.stderr

MiB = 2**20
GiB = 2**30
NUM_CLASSES = 50
STATE_VERSION = 1
# 第二個物件起，每次學習至少幾步。CORe50 6 種順序、各學 4 個物件，換場景測（nas-p2）：不設下限 0.876、8 步 0.915、
# 12 步 0.911（不遮沒學過的類別時是 0.635、沒測、0.720）
MIN_STEPS = 8


def emit(msg: dict):
    _OUT.write(json.dumps(msg, ensure_ascii=False) + "\n")
    _OUT.flush()


def log(text: str):
    print(f"{time.strftime('%H:%M:%S')}  [worker] {text}", file=sys.stderr, flush=True)


def rss_mib() -> float:
    with open("/proc/self/status") as f:
        for line in f:
            if line.startswith("VmRSS:"):
                return int(line.split()[1]) / 1024
    return 0.0


def logit_buffer(capacity, shape, dtype, seed):
    """src.cl.ReservoirBuffer 多存一份 logits（FP16，NaN = 沒有）；抽樣和取代的規則、亂數都沿用原本的"""
    import torch
    from src.cl import ReservoirBuffer

    class LogitBuffer(ReservoirBuffer):
        def __init__(self):
            super().__init__(capacity, shape, dtype=dtype, seed=seed)
            self.logits = torch.full((capacity, NUM_CLASSES), float("nan"), dtype=torch.float16)

        def add(self, z, y):
            """回傳寫到哪些位置，這些位置的 logits 先清成 NaN"""
            super().add(z, -1 - torch.arange(len(y)))  # 先用負數記是第幾筆，才知道 reservoir 寫了哪些位置
            slots = (self.y[:self.size] < 0).nonzero().flatten()
            self.y[slots] = y[-1 - self.y[slots]]
            self.logits[slots] = float("nan")
            return slots

        def sample(self, n):
            n = min(n, self.size)
            idx = torch.tensor(self.rng.sample(range(self.size), n), dtype=torch.long)
            return self.z[idx], self.y[idx], self.logits[idx]

    return LogitBuffer()


class Worker:
    def __init__(self, args):
        import torch

        self.args = args
        self.torch = torch
        torch.set_num_threads(args.threads)
        torch.manual_seed(args.seed)

        project = Path(args.project).resolve()
        sys.path.insert(0, str(project))
        sys.path.insert(0, str(project / "autoformer_cl"))
        from src.cl import LearnConfig
        from src.nas import Genome
        from vit_subnet import Plastic, SubnetViT

        self.cfg = LearnConfig()  # batch 64、replay 300、2 epochs、buffer 1500 FP16、lr 0.01、momentum 0.9

        ck = torch.load(args.weights, map_location="cpu")
        self.meta = {k: ck.get(k) for k in ("name", "supernet", "cut", "source")}
        self.cut = int(ck["cut"])
        net = SubnetViT(**ck["config"])
        net.load_state_dict(ck["state_dict"], strict=True)
        del ck
        self.net = net
        self.genome = Genome(self.meta["supernet"] or "small", net.config["embed_dim"],
                             tuple(net.config["mlp_ratio"]), tuple(net.config["num_heads"]), self.cut)
        self.budget_mib = None
        self.params = net.freeze_until(self.cut)
        self.plastic = Plastic(net, self.cut)  # 和 net 共用參數，給 Rockmate 用
        self.opt = torch.optim.SGD(self.params, lr=self.cfg.lr, momentum=self.cfg.momentum,
                                   weight_decay=self.cfg.weight_decay)
        self.tokens = net.pos_embed.shape[1]
        self.dim = net.config["embed_dim"]
        self.buffer = logit_buffer(self.cfg.buffer, (self.tokens, self.dim), torch.float16, args.seed)
        self.gen = torch.Generator().manual_seed(args.seed)
        self.learned: set[int] = set()
        self.rk_model = None
        self.remat_error = None
        self.weights_id = f"{Path(args.weights).name}:{os.path.getsize(args.weights)}"

    # ------------------------------------------------------------------ remat

    def budget(self) -> int:
        from src.measured_cost import step_budget
        from utils.memory import MemoryModel

        return step_budget(self.genome, int(self.args.total_gib * GiB), MemoryModel(batch=self.cfg.batch),
                           reserve_bytes=int(self.args.reserve_mib * MiB))

    def load_remat(self, build: bool):
        """從快取載入 Rockmate 排程；build=True 時沒有快取就求解（只在 cgroup 外的 --prepare 做）"""
        torch = self.torch
        from utils.remat import _graph_key, _rockmate, _Untuple

        budget = self.budget()
        if budget < 16 * MiB:
            raise RuntimeError(f"每步預算只剩 {budget / MiB:.0f} MiB，放不下")
        example = torch.randn(self.cfg.batch, self.tokens, self.dim)
        cache = Path(self.args.cache_dir)
        sched = cache / f"{_graph_key(self.plastic, [example])}_{self.args.solver}_{budget // MiB * MiB}_sched.pkl"
        cached = sched.exists()
        if not cached and not build:
            raise RuntimeError(f"沒有 Rockmate 排程快取（{sched.name}），要先跑 --prepare")
        self.budget_mib = budget / MiB
        if cached and build:  # --prepare：已經有快取就不用再載入一次
            return
        t0 = time.time()
        rk = _rockmate(self.plastic, [example], budget, quiet=True, solver=self.args.solver, cache_dir=str(cache))
        del example
        gc.collect()
        log(f"Rockmate 排程：每步預算 {budget / MiB:.0f} MiB，模擬峰值 {rk.op_sched.peak_mem / MiB:.0f} MiB，"
            f"{'載入' if cached else '求解'} {time.time() - t0:.0f} s")
        self.rk_model = _Untuple(rk)

    # ------------------------------------------------------------------ 狀態

    def load_state(self):
        torch = self.torch
        path = Path(self.args.state)
        if self.args.reset or not path.exists():
            return
        st = torch.load(path, map_location="cpu", weights_only=False)
        if st.get("version") != STATE_VERSION or st.get("weights") != self.weights_id:
            log(f"{path} 是別的權重（{st.get('weights')}）存的，不載入")
            return
        named = dict(self.net.named_parameters())
        with torch.no_grad():
            for k, v in st["params"].items():
                named[k].copy_(v)
        self.opt.load_state_dict(st["opt"])
        b = st["buffer"]
        self.buffer.z.copy_(b["z"])
        self.buffer.y.copy_(b["y"])
        if "logits" in b:  # 舊的狀態檔沒有這一欄，留著 NaN（這些樣本只算交叉熵）
            self.buffer.logits.copy_(b["logits"])
        self.buffer.size, self.buffer.seen = b["size"], b["seen"]
        self.buffer.rng.setstate(b["rng"])
        self.gen.set_state(st["gen"])
        self.learned = set(st["learned"])
        del st
        gc.collect()
        log(f"從 {path} 恢復：學過 {sorted(self.learned)}，buffer {len(self.buffer)} 筆")

    def save_state(self):
        torch = self.torch
        path = Path(self.args.state)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        torch.save({
            "version": STATE_VERSION, "weights": self.weights_id, "learned": sorted(self.learned),
            "params": {k: p for k, p in self.net.named_parameters() if p.requires_grad},
            "opt": self.opt.state_dict(),
            "buffer": {"z": self.buffer.z, "y": self.buffer.y, "logits": self.buffer.logits,
                       "size": self.buffer.size, "seen": self.buffer.seen, "rng": self.buffer.rng.getstate()},
            "gen": self.gen.get_state(),
        }, tmp)
        os.replace(tmp, path)

    # ------------------------------------------------------------------ 辨識和學習

    def images(self, msg) -> "torch.Tensor":
        """uint8 (N, H, W, 3) → normalize 過的 (N, 3, H, W)，和 src.core50.normalize 相同"""
        from src.core50 import normalize

        torch = self.torch
        n, h, w, c = msg["shape"]
        raw = bytearray(base64.b64decode(msg["data"]))
        x = torch.frombuffer(raw, dtype=torch.uint8).view(n, h, w, c).permute(0, 3, 1, 2)
        return normalize(x)

    def unseen(self, *also) -> "torch.Tensor":
        """沒學過的類別是 True；also 是要當成學過的（正在學的）"""
        mask = self.torch.ones(NUM_CLASSES, dtype=self.torch.bool)
        mask[[*self.learned, *also]] = False
        return mask

    def infer(self, msg):
        torch = self.torch
        x = self.images(msg)
        t0 = time.perf_counter()
        self.net.eval()
        with torch.no_grad():
            logits = self.net.forward_plastic(self.net.forward_frozen(x, self.cut), self.cut)
        ms = (time.perf_counter() - t0) * 1000
        if self.learned:
            logits = logits.masked_fill(self.unseen(), float("-inf"))
        p = torch.softmax(logits[0], 0)
        top = torch.topk(p, min(5, len(self.learned) or 5))
        emit({"ev": "prediction", "id": msg.get("id"), "infer_ms": round(ms, 1),
              "topk": [{"label": int(i), "prob": round(float(v), 4)} for v, i in zip(top.values, top.indices)]})

    def learn(self, msg):
        torch = self.torch
        import torch.nn.functional as F

        label, remat = int(msg["label"]), bool(msg.get("remat"))
        if remat and self.rk_model is None:
            raise RuntimeError(f"Rockmate 排程沒有載入：{self.remat_error}")
        model = self.rk_model if remat else self.plastic
        x = self.images(msg)
        n_new = len(x)

        # 凍結段：新影像 → latent，每 10 張回報一次
        t0 = time.time()
        self.net.eval()
        zs = []
        with torch.no_grad():
            for i in range(0, n_new, 10):
                zs.append(self.net.forward_frozen(x[i:i + 10], self.cut))
                emit({"ev": "progress", "phase": "encode", "step": min(i + 10, n_new), "steps": n_new})
        z_new = torch.cat(zs)
        del zs, x
        y_new = torch.full((n_new,), label, dtype=torch.long)
        encode_s = time.time() - t0

        # 新的 + buffer 抽的舊 latent（FP16，不合併，每個 mini-batch 才組）
        alpha = self.args.distill
        parts = [(z_new, y_new, None)]
        if len(self.buffer):
            parts.append(self.buffer.sample(self.cfg.replay))
        sizes = [len(p[1]) for p in parts]
        n = sum(sizes)
        bs = self.cfg.batch
        per_epoch = math.ceil(n / bs)
        steps = per_epoch * self.cfg.epochs
        if len(self.buffer):  # 只有一個類別時 loss 固定是 0，多跑沒有用
            steps = max(steps, MIN_STEPS)
        unseen = self.unseen(label)
        for m in self.net.plastic_modules(self.cut):
            m.train()
        emit({"ev": "progress", "phase": "train", "step": 0, "steps": steps})
        zb = torch.empty((bs, self.tokens, self.dim))
        yb = torch.empty(bs, dtype=torch.long)
        tb = torch.empty(bs, NUM_CLASSES)  # 蒸餾的目標，新樣本整列是 NaN
        step = 0
        for _ in range(math.ceil(steps / per_epoch)):
            perm = torch.randperm(n, generator=self.gen)
            pad = per_epoch * bs - n  # 最後一批補滿 64 筆，形狀固定
            if pad:
                perm = torch.cat([perm, torch.randint(0, n, (pad,), generator=self.gen)])
            for i in range(min(per_epoch, steps - step)):  # 最後一個 epoch 可能只跑一部分
                idx = perm[i * bs:(i + 1) * bs]
                s0 = 0
                tb.fill_(float("nan"))
                for (zp, yp, tp), sz in zip(parts, sizes):
                    sel = (idx >= s0) & (idx < s0 + sz)
                    zb[sel] = zp[idx[sel] - s0].float()
                    yb[sel] = yp[idx[sel] - s0]
                    if tp is not None:
                        tb[sel] = tp[idx[sel] - s0].float()
                    s0 += sz
                out = model(zb)
                loss = F.cross_entropy(out.masked_fill(unseen, float("-inf")), yb)
                has = ~torch.isnan(tb)
                if alpha > 0 and has.any():
                    # 除以固定的 NUM_CLASSES 而不是學過的類別數：不然剛開始只有一兩類時，每個 logit 的梯度太大，會發散
                    rows = int(has.any(1).sum())
                    loss = loss + alpha * F.mse_loss(out[has], tb[has], reduction="sum") / (rows * NUM_CLASSES)
                self.opt.zero_grad(set_to_none=False)
                loss.backward()
                self.opt.step()
                step += 1
                emit({"ev": "progress", "phase": "train", "step": step, "steps": steps, "loss": round(float(loss), 4)})
        del zb, yb, tb, parts, out, loss

        slots = self.buffer.add(z_new, y_new)
        self.learned.add(label)
        self.net.eval()
        del z_new
        if alpha > 0:
            self.store_logits(slots)
        gc.collect()
        self.save_state()
        emit({"ev": "learn_done", "label": label, "remat": remat, "encode_s": round(encode_s, 2),
              "steps": steps, "learned": sorted(self.learned), "buffer": len(self.buffer)})

    def store_logits(self, slots):
        """把模型現在對 buffer 這些位置的 logits 存起來，還沒學過的類別存 NaN"""
        torch = self.torch
        unseen = self.unseen()
        with torch.no_grad():
            for s in slots.split(16):
                out = self.net.forward_plastic(self.buffer.z[s].float(), self.cut)
                out[:, unseen] = float("nan")
                self.buffer.logits[s] = out.half()

    # ------------------------------------------------------------------ 主迴圈

    def ready(self):
        emit({"ev": "ready", "model": self.meta["name"], "cut": self.cut, "supernet": self.meta["supernet"],
              "learned": sorted(self.learned), "remat_ok": self.rk_model is not None, "remat_error": self.remat_error,
              "budget_mib": self.budget_mib, "rss_mib": round(rss_mib(), 1),
              "buffer": len(self.buffer), "distill": self.args.distill})

    def serve(self):
        for line in sys.stdin:
            if not line.strip():
                continue
            msg = json.loads(line)
            op = msg.get("op")
            if op == "quit":
                break
            try:
                if op == "infer":
                    self.infer(msg)
                elif op == "learn":
                    self.learn(msg)
            except Exception as err:  # noqa: BLE001  回報給 server，worker 繼續活著
                log(f"{op} 失敗：{err!r}")
                if op == "learn":
                    emit({"ev": "learn_failed", "message": f"{type(err).__name__}: {err}"})
                else:
                    emit({"ev": "prediction", "id": msg.get("id"), "error": str(err)})


def main():
    here = Path(__file__).resolve().parent
    p = argparse.ArgumentParser(description="樹莓派端的模型程序（由 server.py 啟動）")
    p.add_argument("--weights", required=True, help="EAI-project 匯出的子網路 .pth")
    p.add_argument("--project", default=str(Path.home() / "EAI-project"), help="EAI-project 的位置")
    p.add_argument("--state", default=None, help="學過的狀態存在哪裡，預設 raspberry/state/<權重檔名>.pt")
    p.add_argument("--reset", action="store_true", help="不載入之前學過的狀態")
    p.add_argument("--cache-dir", default=None, help="Rockmate 排程快取，預設 <project>/outputs/remat_cache")
    p.add_argument("--solver", default="rotor", choices=["rotor", "rockmate"])
    p.add_argument("--total-gib", type=float, default=1.0, help="整個 process 的記憶體預算")
    p.add_argument("--reserve-mib", type=float, default=64, help="Rockmate 本身的常駐記憶體（REPORT.md §8）")
    p.add_argument("--no-remat", action="store_true", help="不載入 Rockmate")
    p.add_argument("--distill", type=float, default=0.3, metavar="ALPHA",
                   help="logits 蒸餾的權重，0 = 關閉；太大（3 以上）會學不進新物件")
    p.add_argument("--threads", type=int, default=4)
    p.add_argument("--seed", type=int, default=0)
    p.add_argument("--prepare", action="store_true", help="只建 Rockmate 排程快取就結束（在 cgroup 外跑）")
    args = p.parse_args()
    args.weights = str(Path(args.weights).expanduser().resolve())
    args.project = str(Path(args.project).expanduser().resolve())
    args.cache_dir = args.cache_dir or str(Path(args.project) / "outputs" / "remat_cache")
    args.state = args.state or str(here / "state" / (Path(args.weights).stem + ".pt"))

    emit({"ev": "loading", "detail": "載入模型"})
    w = Worker(args)
    if args.prepare:
        emit({"ev": "loading", "detail": "建 Rockmate 排程（第一次要求解，可能要幾分鐘）"})
        w.load_remat(build=True)
        emit({"ev": "prepared", "budget_mib": round(w.budget_mib, 1)})
        return
    w.load_state()
    if not args.no_remat:
        emit({"ev": "loading", "detail": "載入 Rockmate 排程"})
        try:
            w.load_remat(build=False)
        except Exception as err:  # noqa: BLE001  沒有 remat 也能辨識、能學（remat 關）
            w.remat_error = f"{type(err).__name__}: {err}"
            log(f"Rockmate 載入失敗：{w.remat_error}")
    gc.collect()
    w.ready()
    log(f"就緒：{w.meta['name']} ℓ = {w.cut}，RSS {rss_mib():.0f} MiB")
    w.serve()


if __name__ == "__main__":
    main()
