#!/usr/bin/env python3
"""
驗證 Jetson 的 FP16 結果和 ONNX 一致，並量來回時間（在 Mac 或樹莓派上跑）。

  python check_teacher.py --url http://172.20.10.3:8770 --feats feats/pe.npz --root <eval_teacher 用的資料夾>
"""
import argparse
import glob
import json
import os
import time
import urllib.request

import numpy as np
from PIL import Image

p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
p.add_argument("--url", required=True)
p.add_argument("--feats", required=True)
p.add_argument("--root", required=True)
p.add_argument("--clips", type=int, default=30)
a = p.parse_args()
d = np.load(a.feats)
paths = sorted(glob.glob(os.path.join(a.root, "s*", "o*", "*.png")))
dirs = np.array([os.path.dirname(q) for q in paths])
uniq = sorted(set(dirs))
cos, ms, rtt = [], [], []
for k in np.random.RandomState(0).choice(len(uniq), min(a.clips, len(uniq)), replace=False):
    i = np.where(dirs == uniq[k])[0]
    x = np.stack([np.asarray(Image.open(paths[j]).convert("RGB")) for j in i])
    req = urllib.request.Request(a.url + "/label", x.tobytes(), {"X-Shape": "%d,%d,%d" % x.shape[:3]})
    t0 = time.time()
    r = json.loads(urllib.request.urlopen(req, timeout=60).read())
    rtt.append((time.time() - t0) * 1000)
    ms.append(r["ms"] / len(i))
    e = d["feat_teacher"][i].mean(0)
    cos.append(float(e @ np.array(r["embedding"]) / np.linalg.norm(e)))
print(f"{len(cos)} 段：和 ONNX 的 cosine 平均 {np.mean(cos):.4f}、最低 {np.min(cos):.4f}；"
      f"每張 {np.median(ms):.0f} ms；每段來回 {np.median(rtt):.0f} ms（中位數）")
print("最後一段：", r["names"][:3], "margin", r["margin"], "agree", r["agree"])
