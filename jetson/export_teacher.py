#!/usr/bin/env python3
"""
把老師模型（圖文模型）的影像編碼器匯出成 ONNX，並先算好詞彙表的文字向量。在樹莓派上跑（Jetson 沒有 PyTorch）。

  python export_teacher.py --model mobileclip2-s0 --out models/
  → models/<名稱>.onnx   輸入 image (1, 3, S, S)，RGB、0–1；輸出 embedding (1, D)，已正規化
  → models/<名稱>.npz    text (V, D)、scale、size、names_en、names_zh

用 opset 13，因為 Jetson Nano 的 TensorRT 8.0 只支援到 13；所以注意力改用 matmul + softmax 展開。
"""
import argparse
import copy
import math
import os
import time

import numpy as np
import torch
import torch.nn.functional as F

MODELS = {  # 名稱 → open_clip 的（模型, 權重）
    "mobileclip2-s0": ("MobileCLIP2-S0", "dfndr2b"),
    "mobileclip2-s2": ("MobileCLIP2-S2", "dfndr2b"),
    "pe-core-s16": ("PE-Core-S-16-384", "meta"),
}
TEMPLATES = ["a photo of a {}.", "a close-up photo of a {}.", "a photo of a hand holding a {}.",
             "a low resolution photo of a {}.", "a cropped photo of the {}."]


def plain_attention(q, k, v, attn_mask=None, dropout_p=0.0, is_causal=False, scale=None, **_):
    """
    和 F.scaled_dot_product_attention 等價，但 FP16 不會溢位：PE-Core 第 0 層的分數到 15 萬，超過 FP16 上限 65504。
    先把 q 縮成 1/4 再相乘，減掉每列最大值（softmax 不受影響）之後才乘回來。
    """
    assert attn_mask is None and not is_causal, "影像編碼器用不到 mask"
    a = (q * ((scale or 1 / math.sqrt(q.shape[-1])) / 4)) @ k.transpose(-2, -1)
    return ((a - a.amax(-1, keepdim=True)) * 4).softmax(-1) @ v


def plain_layer_norm(x, shape, weight=None, bias=None, eps=1e-5):
    """和 F.layer_norm 等價；先除以 64 再平方，FP16 才不會溢位"""
    assert len(shape) == 1
    d = (x - x.mean(-1, keepdim=True)) / 64
    y = d / ((d * d).mean(-1, keepdim=True) + max(eps / 4096, 1e-7)).sqrt()
    return y * weight + bias if weight is not None else y


class ImageEncoder(torch.nn.Module):
    def __init__(self, model, mean, std):
        super().__init__()
        self.visual = model.visual
        self.register_buffer("mean", torch.tensor(mean).view(1, 3, 1, 1))
        self.register_buffer("std", torch.tensor(std).view(1, 3, 1, 1))

    def forward(self, image):
        z = self.visual((image - self.mean) / self.std)
        # x / sqrt(sum x²)；先除以最大值，FP16 才不會溢位
        z = z / z.abs().amax(dim=1, keepdim=True)
        return z / (z * z).sum(dim=1, keepdim=True).sqrt()


def load(path, size):
    from PIL import Image

    im = Image.open(path).convert("RGB").resize((size, size), Image.BILINEAR)
    return torch.from_numpy(np.asarray(im, np.float32).transpose(2, 0, 1)[None] / 255)


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--model", choices=MODELS, required=True)
    p.add_argument("--out", default="models")
    p.add_argument("--vocab", default=os.path.join(os.path.dirname(os.path.abspath(__file__)), "vocab.txt"))
    p.add_argument("--images", nargs="*", default=[], help="用這些圖檢查 FP16 的誤差（建議給幾張真實畫面）")
    p.add_argument("--threads", type=int, default=4)
    a = p.parse_args()
    torch.set_num_threads(a.threads)
    import open_clip

    name, tag = MODELS[a.model]
    model = open_clip.create_model(name, pretrained=tag).eval()
    try:  # MobileOne 的多分支合併成單一卷積
        from timm.utils import reparameterize_model
        model.visual = reparameterize_model(model.visual)
    except ImportError:
        pass
    size = model.visual.image_size
    size = size[0] if isinstance(size, (tuple, list)) else size
    cfg = model.visual.preprocess_cfg
    enc = ImageEncoder(model, cfg["mean"], cfg["std"]).eval()

    pairs = [l.rstrip("\n").split("\t") for l in open(a.vocab, encoding="utf-8") if l.strip() and l[0] != "#"]
    tok = open_clip.get_tokenizer(name)
    os.makedirs(a.out, exist_ok=True)
    path = os.path.join(a.out, a.model + ".onnx")
    with torch.no_grad():
        text = []
        for en, _ in pairs:
            t = F.normalize(model.encode_text(tok([s.format(en) for s in TEMPLATES])), dim=-1).mean(0)
            text.append(F.normalize(t, dim=0))
        np.savez(os.path.join(a.out, a.model + ".npz"), text=torch.stack(text).numpy().astype(np.float32),
                 scale=float(model.logit_scale.exp()), size=size,
                 names_en=np.array([e for e, _ in pairs]), names_zh=np.array([z for _, z in pairs]))

        x = torch.rand(1, 3, size, size)
        ref = enc(x)
        tests = [x, torch.zeros_like(x)] + [load(q, size) for q in a.images]
        refs = [enc(t) for t in tests]
        F.scaled_dot_product_attention = plain_attention
        F.layer_norm = plain_layer_norm
        half = copy.deepcopy(enc).half()
        cos = [float((half(t.half()).float() * r).sum()) for t, r in zip(tests, refs)]
        print("FP16 和 FP32 的 cosine（隨機、全黑、真實畫面）：", " ".join(f"{c:.4f}" for c in cos), flush=True)
        if not min(cos) > 0.99:  # NaN 也會進來
            raise SystemExit("FP16 誤差太大，不匯出")
        del half
        torch.onnx.export(enc, x, path, opset_version=13, input_names=["image"], output_names=["embedding"],
                          do_constant_folding=True, dynamo=False)
    import onnx
    import onnxruntime as ort

    ops = sorted({n.op_type for n in onnx.load(path).graph.node})
    sess = ort.InferenceSession(path, providers=["CPUExecutionProvider"])
    t0 = time.time()
    for _ in range(3):
        got = sess.run(None, {"image": x.numpy()})[0]
    n = sum(q.numel() for q in enc.visual.parameters())
    print(f"{a.model}: 輸入 {size}, 影像參數 {n / 1e6:.1f}M, {os.path.getsize(path) / 2**20:.0f} MiB, "
          f"和 PyTorch 的 cosine {float((got * ref.numpy()).sum()):.6f}, 樹莓派 CPU {(time.time() - t0) / 3 * 1000:.0f} ms")
    print("運算:", " ".join(ops))


if __name__ == "__main__":
    main()
