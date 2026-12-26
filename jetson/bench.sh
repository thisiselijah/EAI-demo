#!/usr/bin/env bash
# 在 Jetson 上把 ONNX 轉成 TensorRT engine，並量延遲和記憶體：./bench.sh mobileclip2-s0 pe-core-s16
# 一次只跑一個模型，同時跑會搶 GPU，數字不準。
cd "$(dirname "$0")/models" || exit 1
for m in "$@"; do
  echo "=== ${m}"
  before=$(awk '/MemAvailable/{print int($2/1024)}' /proc/meminfo)
  : > "${m}.mem"
  ( while sleep 0.5; do awk '/MemAvailable/{print int($2/1024)}' /proc/meminfo; done >> "${m}.mem" ) & w=$!
  t0=$(date +%s)
  /usr/src/tensorrt/bin/trtexec --onnx="${m}.onnx" --fp16 --saveEngine="${m}.engine" \
    --duration=3 --workspace=256 --timingCacheFile=timing.cache > "${m}.log" 2>&1
  echo "結束碼 $?，共 $(( $(date +%s) - t0 )) s（含轉換）"
  kill "$w"; wait "$w" 2>/dev/null
  echo "可用記憶體：開始 ${before} MiB，最低 $(sort -n "${m}.mem" | head -1) MiB"
  grep -E "\[E\]|rror|GPU Compute|Latency: min" "${m}.log" | tail -6
  ls -la "${m}.engine" 2>/dev/null
done
echo DONE
