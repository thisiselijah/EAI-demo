#!/usr/bin/env python3
"""
Jetson Nano 上的老師服務：收一段新物件的畫面，回傳名稱建議和特徵。不存任何狀態。

  python3 teacher_server.py --model models/pe-core-s16 --port 8770

  GET  /health  → {"model": ..., "dim": ..., "names": ...}
  POST /label   body = uint8 RGB (N, H, W, 3) 的原始位元組，標頭 X-Shape: N,H,W
                → {"names": [{"en", "zh", "score"}, ...前 5 名], "margin", "agree", "embedding", "ms"}
  embedding：各張特徵平均後正規化，樹莓派拿它和已學物件的原型比，判斷是不是新物件
  margin：第 1 名和第 2 名的相似度差；agree：單張投票和整段第 1 名相同的比例

只用 JetPack 4.6 內建的東西（Python 3.6、TensorRT 8.0、OpenCV、numpy），GPU 記憶體用 ctypes 呼叫 CUDA。
"""
import argparse
import ctypes
import json
import time
from http.server import BaseHTTPRequestHandler, HTTPServer

import cv2
import numpy as np
import tensorrt as trt

MAX_FRAMES, MAX_SIDE = 32, 1024


class Cuda:
    """只包需要的幾個 CUDA runtime 函式"""

    def __init__(self):
        self.lib = ctypes.CDLL("libcudart.so.10.2")
        self.lib.cudaMalloc.argtypes = [ctypes.POINTER(ctypes.c_void_p), ctypes.c_size_t]
        self.lib.cudaMemcpy.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_size_t, ctypes.c_int]
        self.check(self.lib.cudaSetDevice(0))

    @staticmethod
    def check(code):
        if code != 0:
            raise RuntimeError("CUDA 錯誤碼 %d" % code)

    def malloc(self, n):
        p = ctypes.c_void_p()
        self.check(self.lib.cudaMalloc(ctypes.byref(p), n))
        return p

    def upload(self, dst, a):
        self.check(self.lib.cudaMemcpy(dst, a.ctypes.data, a.nbytes, 1))

    def download(self, a, src):
        self.check(self.lib.cudaMemcpy(a.ctypes.data, src, a.nbytes, 2))


class Teacher:
    def __init__(self, prefix):
        meta = np.load(prefix + ".npz")
        self.text, self.size = meta["text"], int(meta["size"])
        self.en, self.zh = list(meta["names_en"]), list(meta["names_zh"])
        self.name = prefix.split("/")[-1]
        self.cuda = Cuda()
        self.logger = trt.Logger(trt.Logger.WARNING)
        self.runtime = trt.Runtime(self.logger)
        with open(prefix + ".engine", "rb") as f:
            self.engine = self.runtime.deserialize_cuda_engine(f.read())
        if self.engine is None:
            raise RuntimeError("engine 載入失敗，要在這台 Jetson 上重跑 bench.sh")
        self.context = self.engine.create_execution_context()
        self.x = np.zeros((1, 3, self.size, self.size), np.float32)
        self.y = np.zeros((1, self.text.shape[1]), np.float32)
        self.dx, self.dy = self.cuda.malloc(self.x.nbytes), self.cuda.malloc(self.y.nbytes)
        self.bind = [None] * self.engine.num_bindings
        self.bind[self.engine.get_binding_index("image")] = self.dx.value
        self.bind[self.engine.get_binding_index("embedding")] = self.dy.value
        self.embed(np.zeros((128, 128, 3), np.uint8))  # 暖機

    def embed(self, img):
        r = cv2.resize(img, (self.size, self.size), interpolation=cv2.INTER_LINEAR)
        self.x[0] = r.transpose(2, 0, 1).astype(np.float32) / 255
        self.cuda.upload(self.dx, self.x)
        if not self.context.execute_v2(self.bind):  # TensorRT 8.0 的同步執行，不收 stream
            raise RuntimeError("TensorRT 執行失敗")
        self.cuda.download(self.y, self.dy)
        if not np.isfinite(self.y).all():
            raise RuntimeError("輸出有 NaN / Inf（FP16 溢位）")
        return self.y[0].copy()

    def label(self, frames):
        t0 = time.time()
        f = np.stack([self.embed(i) for i in frames])
        sim = f.dot(self.text.T)
        mean = sim.mean(0)
        top = np.argsort(-mean)[:5]
        e = f.mean(0)
        e /= np.linalg.norm(e)
        return {"names": [{"en": str(self.en[i]), "zh": str(self.zh[i]), "score": round(float(mean[i]), 4)}
                          for i in top],
                "margin": round(float(mean[top[0]] - mean[top[1]]), 4),
                "agree": round(float((sim.argmax(1) == top[0]).mean()), 3),
                "embedding": [round(float(v), 6) for v in e],
                "ms": round((time.time() - t0) * 1000, 1)}


def handler(teacher):
    class H(BaseHTTPRequestHandler):
        def reply(self, code, obj):
            body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            if self.path != "/health":
                return self.reply(404, {"error": "not found"})
            self.reply(200, {"model": teacher.name, "dim": int(teacher.text.shape[1]), "names": len(teacher.en)})

        def do_POST(self):
            if self.path != "/label":
                return self.reply(404, {"error": "not found"})
            try:
                n, h, w = [int(v) for v in self.headers["X-Shape"].split(",")]
                length = int(self.headers["Content-Length"])
                if not (1 <= n <= MAX_FRAMES and 1 <= h <= MAX_SIDE and 1 <= w <= MAX_SIDE):
                    raise ValueError("X-Shape 超出範圍")
                if length != n * h * w * 3:
                    raise ValueError("大小和 X-Shape 不符")
            except (KeyError, TypeError, ValueError, AttributeError) as err:
                self.close_connection = True
                return self.reply(400, {"error": str(err)})
            data = np.frombuffer(self.rfile.read(length), np.uint8)
            if data.size != length:
                return self.reply(400, {"error": "資料不完整"})
            try:
                self.reply(200, teacher.label(data.reshape(n, h, w, 3)))
            except RuntimeError as err:
                self.reply(500, {"error": str(err)})

    H.timeout = 30
    return H


def main():
    p = argparse.ArgumentParser(description="Jetson 上的老師服務")
    p.add_argument("--model", default="models/pe-core-s16")
    p.add_argument("--host", default="0.0.0.0")
    p.add_argument("--port", type=int, default=8770)
    a = p.parse_args()
    t = Teacher(a.model)
    print("就緒：%s，%d 個名稱，port %d" % (t.name, len(t.en), a.port), flush=True)
    HTTPServer((a.host, a.port), handler(t)).serve_forever()  # 單執行緒：GPU 一次只做一件事


if __name__ == "__main__":
    main()
