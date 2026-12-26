#!/usr/bin/env python3
"""
用 CORe50 的老師特徵（eval_teacher.py 的輸出）算新舊物件的兩個門檻，存給樹莓派的 server 用。

  python calibrate.py feats/pe.npz ../raspberry/novelty_pe-core-s16.npz

分數 = 減掉 mean 再正規化後，和某個物件存過的各段特徵的最大 cosine 相似度。
  分數 >= hi：學過的；分數 < lo：新的，自動學；中間：問使用者。
模擬實際使用：已學 --known 個物件，每個存 1 段；另一個 session（換了背景）的影片是學過的還是新的？
lo 讓 --dup 比例的舊物件被誤當成新的，hi 讓 --merge 比例的新物件被誤認成舊的。
"""
import argparse

import numpy as np


def unit(x):
    return x / np.linalg.norm(x, axis=-1, keepdims=True)


def simulate(clip, obj, sess, use, mean, known, trials, rng):
    """回傳（舊物件的分數, 新物件的分數, 舊物件認對是哪一個的比例）"""
    f = unit(clip - mean)
    ks, ns, ok = [], [], []
    for _ in range(trials):
        perm = rng.permutation(use)
        a, b = rng.choice(np.unique(sess), 2, replace=False)
        reg = np.isin(obj, perm[:known]) & (sess == a)
        q = np.isin(obj, use) & (sess == b)
        s = f[q] @ f[reg].T
        isk = np.isin(obj[q], perm[:known])
        ks.append(s[isk].max(1))
        ns.append(s[~isk].max(1))
        ok.append((obj[reg][s[isk].argmax(1)] == obj[q][isk]).mean())
    return np.concatenate(ks), np.concatenate(ns), np.mean(ok)


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("feats")
    p.add_argument("out")
    p.add_argument("--known", type=int, default=15)
    p.add_argument("--dup", type=float, default=0.10)
    p.add_argument("--merge", type=float, default=0.05)
    a = p.parse_args()
    d = np.load(a.feats)
    f, key = d["feat_teacher"], d["obj"] * 100 + d["sess"]
    keys = np.unique(key)
    clip = unit(np.stack([f[key == k].mean(0) for k in keys]))
    obj, sess = keys // 100, keys % 100
    rng = np.random.default_rng(0)

    def fit(use, trials):
        mean = clip[np.isin(obj, use)].mean(0)
        k, n, _ = simulate(clip, obj, sess, use, mean, a.known, trials, rng)
        hi, lo = np.quantile(n, 1 - a.merge), np.quantile(k, a.dup)
        return mean, max(hi, lo), lo

    # 交叉驗證：25 個物件定 mean 和門檻，另外 25 個測
    r = []
    for _ in range(40):
        perm = rng.permutation(50)
        mean, hi, lo = fit(perm[:25], 40)
        k, n, ok = simulate(clip, obj, sess, perm[25:], mean, a.known, 40, rng)
        r.append([(k >= hi).mean(), (k < lo).mean(), ok, (n < lo).mean(), (n >= hi).mean()])
    r = np.mean(r, 0)
    print(f"交叉驗證，已學 {a.known} 個：")
    print(f"  舊物件：認出 {r[0]:.0%}、要問 {1 - r[0] - r[1]:.0%}、誤當新的 {r[1]:.0%}（最像的那個是對的 {r[2]:.0%}）")
    print(f"  新物件：自動學 {r[3]:.0%}、要問 {1 - r[3] - r[4]:.0%}、誤認成舊的 {r[4]:.0%}")
    mean, hi, lo = fit(np.arange(50), 400)
    np.savez(a.out, mean=mean.astype(np.float32), hi=np.float32(hi), lo=np.float32(lo))
    print(f"存檔（用全部 50 個物件）：hi {hi:.3f}  lo {lo:.3f}")


if __name__ == "__main__":
    main()
