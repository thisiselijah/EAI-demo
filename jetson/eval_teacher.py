#!/usr/bin/env python3
"""
用 CORe50 評估老師模型：命名準不準、特徵能不能認出新物件。只要 onnxruntime、numpy、pillow，不用 PyTorch。

  python eval_teacher.py --model models/pe-core-s16 --root <test 資料夾> --out feats/pe.npz

輸出的 npz 可以直接給 EAI-project 的 `python -m utils.novelty score`。
"""
import argparse
import glob
import os
import time

import numpy as np

# CORe50 每 5 個物件一類，對應 vocab.txt 的前 10 個名稱
CLASSES = ["plug adapter", "mobile phone", "scissors", "light bulb", "soda can",
           "eyeglasses", "ball", "marker pen", "cup", "remote control"]


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--model", required=True, help="models/<名稱>，不含副檔名")
    p.add_argument("--root", required=True, help="底下是 s3/o1/*.png")
    p.add_argument("--out", required=True)
    p.add_argument("--crop", type=float, default=1.0, help="只取中央這個比例的畫面，減少背景")
    p.add_argument("--threads", type=int, default=4)
    a = p.parse_args()
    import onnxruntime as ort
    from PIL import Image

    meta = np.load(a.model + ".npz")
    names, size = list(meta["names_en"]), int(meta["size"])
    opt = ort.SessionOptions()
    opt.intra_op_num_threads = a.threads
    sess = ort.InferenceSession(a.model + ".onnx", opt, providers=["CPUExecutionProvider"])
    paths = sorted(glob.glob(os.path.join(a.root, "s*", "o*", "*.png")))
    feats, obj, ses = [], [], []
    t0 = time.time()
    for q in paths:
        im = Image.open(q).convert("RGB")
        w, h = im.size
        mx, my = round(w * (1 - a.crop) / 2), round(h * (1 - a.crop) / 2)
        im = im.crop((mx, my, w - mx, h - my)).resize((size, size), Image.BILINEAR)
        x = np.asarray(im, np.float32).transpose(2, 0, 1)[None] / 255
        feats.append(sess.run(None, {"image": x})[0][0])
        parts = q.split(os.sep)
        obj.append(int(parts[-2][1:]) - 1)
        ses.append(int(parts[-3][1:]))
    f, obj, ses = np.array(feats), np.array(obj), np.array(ses)
    os.makedirs(os.path.dirname(a.out) or ".", exist_ok=True)
    np.savez(a.out, feat_teacher=f, obj=obj, sess=ses)

    truth = np.array([names.index(c) for c in CLASSES])[obj // 5]
    ten = np.array([names.index(c) for c in CLASSES])
    sim = f @ meta["text"].T
    clip_key = obj * 100 + ses
    keys = np.unique(clip_key)
    csim = np.stack([sim[clip_key == k].mean(0) for k in keys])
    ct = np.array([truth[clip_key == k][0] for k in keys])
    print(f"{os.path.basename(a.model)}：{len(paths)} 張，{(time.time() - t0) / len(paths) * 1000:.0f} ms / 張")
    for tag, s, t in (("單張", sim, truth), ("整段", csim, ct)):
        print(f"  {tag}  {len(names)} 個名稱 top-1 {(s.argmax(1) == t).mean():.1%}  "
              f"top-5 {(np.argsort(-s, 1)[:, :5] == t[:, None]).any(1).mean():.1%}  "
              f"只選 10 類 top-1 {(ten[s[:, ten].argmax(1)] == t).mean():.1%}")
    print("  各類（整段）：", "  ".join(
        f"{c} {(csim[ct == i].argmax(1) == i).mean():.0%}→{names[np.bincount(csim[ct == i].argmax(1)).argmax()]}"
        for c, i in zip(CLASSES, ten)))


if __name__ == "__main__":
    main()
