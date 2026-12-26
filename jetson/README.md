# Jetson 老師服務

Jetson Nano 上跑一個圖文模型（PE-Core-S16-384 的影像編碼器，TensorRT FP16）。樹莓派把新物件的 8 張畫面送過來，
它回傳名稱建議和特徵；樹莓派拿特徵和已學物件比，判斷是新的還是學過的。流程見 [PROTOCOL.md](../PROTOCOL.md)「自動標記」。
這裡不存任何狀態，Jetson 關掉時樹莓派照常辨識和學習，只是要自己取名。

實測：每張 327 ms，記憶體約 1 GB；CORe50 的影片片段從 90 個名稱裡選，第 1 名就對的有 81.3%。

> **沒有帳號密碼，也沒有加密**：連得到 8770 埠的人都能用。只在信任的區網開，不要對外開放。

## 第一次：準備模型

**1. 在樹莓派上匯出 ONNX 和名稱的文字向量**（Jetson 沒有 PyTorch）。環境要有 torch、open_clip、onnx、onnxruntime：

```bash
cd ~/EAI-demo/jetson
python export_teacher.py --model pe-core-s16 --out models/   # → models/pe-core-s16.onnx、.npz
```

名稱在 `vocab.txt`（英文、Tab、中文），改了要重新匯出，並把新的 `.npz` 複製到 Jetson。

**2. 在自己的電腦上，把程式和模型複製到 Jetson**（換成自己的位址）：

```bash
ssh cadlab@172.20.10.3 mkdir -p eai-teacher/models
./jetson.sh sync
scp -3 "<樹莓派>:EAI-demo/jetson/models/pe-core-s16.*" cadlab@172.20.10.3:eai-teacher/models/
```

**3. 在 Jetson 上建 TensorRT engine**，約 15 分鐘。engine 只能在建它的那種 Jetson 和 TensorRT 版本上用：

```bash
cd ~/eai-teacher && ./bench.sh pe-core-s16                   # → models/pe-core-s16.engine
```

## 平常使用

在自己的電腦上：

```bash
./jetson.sh address 172.20.10.3   # 只要設一次，存在 .jetson-address
./jetson.sh start                 # 也有 stop、restart、status、log、sync
./pi.sh sync && ./pi.sh restart   # 樹莓派啟動時會帶上 --teacher
./pi.sh teacher off               # 不想用 Jetson 時
```

## 檔案

| 檔案 | 在哪裡跑 | 用途 |
|---|---|---|
| `teacher_server.py` | Jetson | 服務本身：`GET /health`、`POST /label` |
| `bench.sh` | Jetson | ONNX → engine，順便量延遲和記憶體 |
| `export_teacher.py`、`vocab.txt` | 樹莓派 | 匯出 ONNX 和文字向量 |
| `eval_teacher.py` | 有 CORe50 的機器 | 評估命名準確度，輸出特徵 |
| `calibrate.py` | 同上 | 用特徵算新舊物件的門檻 → `raspberry/novelty_<模型>.npz` |
| `check_teacher.py` | 同上 | 檢查 Jetson 的結果和 ONNX 一致 |

換模型時要重跑 `eval_teacher.py` 和 `calibrate.py`；沒有對應的 `novelty_<模型>.npz` 時，樹莓派一律問使用者。
