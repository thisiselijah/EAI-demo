# Client ↔ 樹莓派通訊協定（v1）

網頁 client 和樹莓派之間只用一條 WebSocket 連線。每則訊息都是 JSON 文字訊息，都有 `type` 欄位。

- 位址：`ws://<樹莓派 IP>:8765/`，client 右上角可以改，也可以用網址參數 `?ws=ws://192.168.0.42:8765`。
- 連上後，樹莓派先送一則 `hello`，之後每 0.25–0.5 秒送一則 `telemetry`。
- 沒看過的 `type` 和欄位一律忽略，之後加功能不會互相弄壞。
- 參考實作：`client/mock_pi.py`。數值是模擬的，但訊息格式和流程都照這份協定；樹莓派端可以從它改起，把模擬的部分換成真的模型。

## 流程

```
client                                   樹莓派
  │ ── 連線 ─────────────────────────────▶ │
  │ ◀──────────────────────────── hello ── │
  │ ◀─────────────── telemetry（每 0.25 s）│
  │                                         │
  │ ── frame {id: 7} ─────────────────────▶ │   辨識：一次只有一張在路上，
  │ ◀──────────────── prediction {id: 7} ── │   收到結果才送下一張
  │                                         │
  │ ── set_remat {enabled: false} ────────▶ │
  │ ◀─────────── status {remat: false} ──── │   開關以樹莓派回報為準
  │                                         │
  │ ── learn {label: 11, frames: [60 張]} ─▶ │
  │ ◀─────────── status {state: learning} ─ │   學習中 client 暫停送 frame
  │ ◀──────── learn_progress（每步一則）── │
  │ ◀──── learn_done 或 learn_failed ────── │   OOM 也是 learn_failed
  │ ◀─────────────── status {state: idle} ─ │
```

## 樹莓派 → client

### `hello`：連上後馬上送

```json
{
  "type": "hello",
  "protocol": 1,
  "device": "Raspberry Pi 4 Model B (8 GB)",
  "model": "AutoFormer-S",
  "cut": 9,
  "num_classes": 50,
  "input_size": 128,
  "mem_limit_mib": 1024,
  "remat": true,
  "state": "idle",
  "learned": [0, 5, 10, 15, 20, 25, 30, 35, 40, 45]
}
```

| 欄位 | 必填 | 說明 |
|---|---|---|
| `protocol` | 是 | 協定版本，目前是 `1` |
| `remat` | 是 | 目前 remat 是否開啟 |
| `state` | 是 | 見 `status`；可以附 `detail` 說明目前在做什麼 |
| `device`、`model`、`cut` | 否 | 顯示在標題列；`cut` 是 ℓ |
| `num_classes` | 否 | 預設 50 |
| `input_size` | 否 | client 送的影像邊長，預設 128 |
| `mem_limit_mib` | 否 | 記憶體上限，畫成曲線上的紅線，預設 1024 |
| `learned` | 否 | 目前學過的物件（0–49），client 在選單裡標示 |

### `telemetry`：定期送，建議每 0.25–0.5 秒

```json
{
  "type": "telemetry",
  "t": 1765879200.25,
  "mem_mib": 812.4,
  "mem_peak_mib": 962.0,
  "mem_limit_mib": 1024,
  "temp_c": 56.4,
  "arm_mhz": 1800,
  "throttled": "0x0",
  "cpu_pct": 396.0
}
```

| 欄位 | 必填 | 說明 |
|---|---|---|
| `mem_mib` | 是 | 訓練程序目前的記憶體（MiB）。建議在樹莓派上每 0.1 秒取樣，送出這段期間的最大值，才不會漏掉訓練步的短暫峰值 |
| `temp_c` | 是 | SoC 溫度（°C） |
| `arm_mhz` | 是 | ARM 時脈（MHz） |
| `throttled` | 否 | `vcgencmd get_throttled` 的十六進位字串，client 會解讀成「電壓不足」「降頻中」等 |
| `mem_peak_mib` | 否 | 訓練程序開始以來的峰值 |
| `mem_limit_mib` | 否 | 上限有變時才需要 |
| `cpu_pct` | 否 | 四核加總，最多 400 |
| `t` | 否 | 樹莓派的 Unix 時間（秒），只當參考，見下方「時間」 |

欄位名稱 `temp_c`、`arm_mhz`、`throttled` 和 EAI-project `utils/perf.py` 的 `pi_status()` 相同，可以直接沿用。

### `status`：狀態或 remat 改變時送

```json
{"type": "status", "state": "learning", "remat": true, "detail": "第 3 / 12 步"}
```

| `state` | 意思 | client 的反應 |
|---|---|---|
| `idle` | 可以辨識、可以學習 | 正常送 frame |
| `identifying` | 自動標記：正在問 Jetson（見「自動標記」） | 同 `learning` |
| `learning` | 正在 Learn mode | 暫停送 frame、鎖住 remat 開關和學習按鈕 |
| `loading` | 載入模型或 remat 排程、OOM 後重啟訓練程序 | 同上 |
| `error` | 無法運作 | 顯示 `detail` |

`remat`、`detail`、`learned` 可以省略，省略就是沒變。

### `prediction`：回覆一則 `frame`

```json
{
  "type": "prediction",
  "id": 7,
  "topk": [
    {"label": 11, "prob": 0.83},
    {"label": 12, "prob": 0.07},
    {"label": 10, "prob": 0.04}
  ],
  "infer_ms": 182.5
}
```

- `id`：照抄 `frame` 的 `id`。
- `topk`：機率由大到小，最多 5 個，只有學過的類別（還沒學過任何物件時才會有其他類別）。`label` 是物件編號 0–49（o1–o50），和 `src/core50.py` 相同；可以另外附 `name`，否則 client 用 CORe50 的類別名稱。
- `infer_ms`：樹莓派上的推論時間（凍結段加可訓練段），不含網路。
- 忙碌時不用推論，直接回 `{"type": "prediction", "id": 7, "skipped": "busy"}`，client 會等一下再送。

### `learn_progress`：學習進度，每一步送一則

```json
{"type": "learn_progress", "run": "r3", "phase": "train", "step": 3, "steps": 12, "elapsed_s": 37.8, "loss": 1.92}
```

- `phase`：`encode`（凍結段把新影像算成 latent）或 `train`（訓練可訓練段）。
- `step`：已經**完成**幾步，`steps`：總步數。開始訓練時送一則 `step: 0`，之後每做完一步送一則。`encode` 時兩者可以是已經算好的張數和總張數。Learn mode 是 60 張新的加 300 筆 replay、batch 64、2 epochs，所以 `steps` 是 12；replay 還不到 300 筆時會比較少（第一個物件 2 步，之後至少 8 步）。
- `elapsed_s`：從收到 `learn` 開始算的秒數。
- `loss` 可以省略。也可以附上 `label`、`remat`，同時連著的其他 client 才知道在學什麼。

### `learn_done`：學完

```json
{
  "type": "learn_done",
  "run": "r3",
  "label": 11,
  "remat": true,
  "train_s": 137.2,
  "encode_s": 6.0,
  "steps": 12,
  "peak_mib": 962.0,
  "learned": [0, 5, 10, 11, 15, 20, 25, 30, 35, 40, 45]
}
```

`train_s` 是整次 Learn mode 的時間（含 encode），會顯示在學習紀錄表，用來比較 remat 開和關。`peak_mib` 是這一次的記憶體峰值。

### `learn_failed`：沒學完

```json
{"type": "learn_failed", "run": "r3", "reason": "oom", "message": "記憶體超過 1024 MiB，訓練程序被系統終止", "peak_mib": 1024.0, "elapsed_s": 9.6}
```

`reason`：`oom`、`busy`（已經在學習）、`bad_request`（例如 label 超出範圍）、`error`。

### `error`、`pong`

```json
{"type": "error", "message": "學習中不能切換 remat", "ref": "set_remat"}
{"type": "pong", "ts": 12345.6}
```

`ref` 是引起錯誤的訊息 `type`，可以省略。`pong` 照抄 `ping` 的 `ts`，client 用來算來回延遲；不實作也可以。

## client → 樹莓派

### `frame`：要辨識的一張影像

```json
{"type": "frame", "id": 7, "image": "<base64>", "format": "jpeg", "w": 128, "h": 128, "gt": 11}
```

- `image`：base64，不含 `data:image/...;base64,` 開頭。`format` 是 `jpeg` 或 `png`，用 `PIL.Image.open(io.BytesIO(base64.b64decode(s)))` 都讀得到。
- 影像已經取中央正方形、縮成 `input_size`。如果輸入就是 CORe50 的 128×128 PNG，client 直接送原檔，和訓練資料完全一樣。
- `gt`：client 知道正確答案時才有（從 CORe50 檔名解析，例如 `C_11_12_000.png` 或資料夾 `o12` 是物件 11）。樹莓派可以忽略。
- client 一次只會有一張在路上：收到同 `id` 的 `prediction`，或等了 3 秒，才送下一張。

### `set_remat`

```json
{"type": "set_remat", "enabled": false}
```

成功就回 `status`（帶新的 `remat`），不行就回 `error`。

### `learn`：把目前的物件學起來

```json
{"type": "learn", "run": "r3", "label": 11, "format": "png", "frames": ["<base64>", "..."]}
```

- `frames`：預設 60 張，從目前輸入平均取樣。CORe50 一段 300 張時取第 0、5、10…295 張，和 `src.core50.subsample(keep=0.2)` 一樣。
- `run`：client 產生的編號，後續的 `learn_progress`、`learn_done`、`learn_failed` 都要帶回來。
- 60 張 PNG 約 2–4 MB，樹莓派端要把訊息大小上限調高（見下方）。

### `ping`

```json
{"type": "ping", "ts": 12345.6}
```

## 樹莓派端實作建議

**數值怎麼量**

| 欄位 | 來源 |
|---|---|
| `mem_mib` | 訓練程序所在 cgroup 的 `memory.current`；沒有 cgroup 時用訓練程序 `/proc/<pid>/status` 的 `VmRSS` |
| `mem_peak_mib` | cgroup 的 `memory.peak`，或 `VmHWM` |
| `mem_limit_mib` | cgroup 的 `memory.max` |
| `temp_c` | `/sys/class/thermal/thermal_zone0/temp` ÷ 1000，或 `vcgencmd measure_temp` |
| `arm_mhz` | `vcgencmd measure_clock arm` ÷ 10⁶（實際時脈）；`/sys/devices/system/cpu/cpu0/cpufreq/scaling_cur_freq` ÷ 1000 是 governor 要求的時脈，降頻時不一定準 |
| `throttled` | `vcgencmd get_throttled` |

**訓練放在獨立的 process，並放進 cgroup**

remat 關掉時，ℓ = 9、6 的 Learn mode 都會超過 1 GiB（EAI-project `REPORT.md` §6 的實測，batch 64 則照 §11.2 的記憶體公式估計）。訓練和 WebSocket server 在同一個 process 的話，被 OOM killer 終止時連線也會斷。建議：

- WebSocket server 是一個 process，不限制記憶體，負責收發訊息和量溫度、時脈。
- 模型（辨識和 Learn mode）放在另一個 worker process，用 `systemd-run --user --scope -p MemoryMax=1G -p MemorySwapMax=0 .venv/bin/python -m ...` 啟動，兩邊用 pipe 或 queue 溝通。
- worker 被 SIGKILL 結束，而且 cgroup 的 `memory.events` 裡 `oom_kill` 增加，就送 `learn_failed`（`reason: "oom"`），再重啟 worker。重啟期間送 `status`（`state: "loading"`）。
- 每次學完把可訓練段和 replay buffer 存起來，OOM 重啟後才不會忘記前面學過的物件。

**其他**

- 訊息大小：Python `websockets` 預設上限 1 MiB，`learn` 會超過，請設 `max_size=16 * 2**20`。超過時連線會以 1009 關閉，client 會顯示提示。
- 時間：client 用自己收到訊息的時間畫曲線，不用 `t`。離線的樹莓派沒有 RTC，時鐘可能差很多。
- 辨識和學習都會用滿 CPU，學習中收到 `frame` 請回 `skipped`，不要排隊。
- 同時可以有多個 client（例如操作用的筆電和投影的螢幕）：`telemetry`、`status`、`learn_*` 送給所有人，`prediction`、`pong`、`error` 只回給發出請求的那個。

## 自動標記（v1 的擴充，要有 Jetson 老師）

使用者只要把物件放到鏡頭前按一下，不用選類別。樹莓派把其中幾張畫面交給 Jetson（`jetson/teacher_server.py`），
拿回名稱建議和特徵，再和已學物件的特徵比，判斷是新的還是學過的。
樹莓派端不支援時 `hello` 沒有 `teacher` 欄位，client 就不顯示這個功能。

```
client                                   樹莓派                          Jetson
  │ ── identify {run, frames} ───────────▶ │ ── POST /label（8 張）──────▶ │
  │                                         │ ◀─── 名稱、特徵 ──────────── │
  │ ◀── proposal {decision, auto: true} ── │   新物件而且有把握：直接開始學
  │ ◀── learn_progress … learn_done ────── │
  │                                         │
  │ ◀── proposal {auto: false} ─────────── │   沒把握或學過的：等使用者
  │ ── confirm {run, action, …} ──────────▶ │
```

### `hello`、`status` 多兩個欄位

```json
{"teacher": {"online": true, "model": "pe-core-s16"}, "names": {"3": "杯子 #1", "7": "未命名 #1"}}
```

- `teacher`：`online` 是現在連不連得到 Jetson（樹莓派定期檢查，改變時送 `status`）。沒有設定 Jetson 時整個欄位省略。
- `names`：自訂名稱，key 是 label 的字串。沒列出的 label 用 CORe50 的名稱。`status` 裡每次都給完整的一份，省略就是沒變。
- `prediction.topk` 裡有自訂名稱的 label 會附 `name`。

### `identify`（client → 樹莓派）

```json
{"type": "identify", "run": "r4", "format": "png", "frames": ["<base64>", "…"]}
```

`frames` 和 `learn` 一樣，60 張。之後要學的話就用這一批，不用重送。
樹莓派不是 `idle` 或上一個 `proposal` 還沒回答時，回 `learn_failed`（`reason: "busy"`）。
處理期間 `status` 是 `identifying`，client 的反應和 `learning` 相同。

### `proposal`（樹莓派 → 發起的那個 client）

```json
{
  "type": "proposal", "run": "r4", "decision": "unsure", "auto": false, "teacher": true,
  "label": 7, "name": "杯子 #2",
  "candidates": [{"label": 3, "name": "杯子 #1", "sim": 0.41}],
  "names": [{"en": "cup", "zh": "杯子", "score": 0.31}, {"en": "bowl", "zh": "碗", "score": 0.27}],
  "expires_s": 120
}
```

- `decision`：`new`（沒看過）、`known`（學過，就是 `candidates[0]`）、`unsure`（可能是 `candidates[0]`，也可能是新的）。
- `auto`：`true` 表示已經直接開始學，後面會有 `learn_progress`，不用回 `confirm`。只有 `new` 會是 `true`。
- `label`、`name`：當成新物件時會用的位置和名稱。50 個位置都用完時 `label` 是 `null`，只能併進舊的。
- `candidates`：最像的已學物件，最多 3 個，由像到不像，可以是空的。
- `names`：老師建議的名稱，最多 5 個。`teacher` 是 `false`（Jetson 連不上）時是空的，`decision` 一定是 `unsure`。
- 等待回答時 `status` 回到 `idle`，可以照常辨識。過了 `expires_s` 秒沒回答就取消。

### `confirm`（client → 樹莓派）

```json
{"type": "confirm", "run": "r4", "action": "learn", "label": null, "name": "我的杯子"}
```

- `action`：`learn` 或 `cancel`。
- `label`：`null` 是新物件（用 `proposal.label`）；給已學物件的 label 就是再學一次那個物件。
- `name`：可以省略。新物件省略時用 `proposal.name`，已學物件省略時名稱不變。
- `learn` 之後走一般的 `learn_progress` → `learn_done`／`learn_failed`，`run` 相同。`cancel` 回 `status`。
- 過期或 `run` 不對時回 `error`（`ref: "confirm"`）。

### `rename`（client → 樹莓派）

```json
{"type": "rename", "label": 7, "name": "我的杯子"}
```

成功就送 `status`（帶新的 `names`）。`name` 去掉頭尾空白後 1–24 個字；空字串表示改回預設名稱。
`label` 必須是學過的，否則回 `error`（`ref: "rename"`）。

## 沒看過和背景（v1 的擴充）

分類模型一定會從學過的類別裡選一個。這兩個功能讓畫面可以說「沒看過」和「沒有物件」。

### 即時把關：`prediction` 多一個 `gate`

樹莓派在 `idle` 時，每隔約 0.6 秒把收到的最新一張 `frame` 交給 Jetson 算特徵，用最近 5 張的平均和已學物件比。
每個 client 分開算；畫面換成別的東西時重新累積。

```json
{"type": "prediction", "id": 7, "topk": [{"label": 49, "prob": 0.98, "name": "滑鼠 #1"}], "infer_ms": 398.0,
 "gate": {"decision": "new", "label": 49, "name": "滑鼠 #1", "sim": 0.21, "frames": 4, "age_s": 0.4}}
```

- `decision`：
  - `new`：和學過的都不像。至少看了 3 張才會這樣說。
  - `known`：像 `label` 這個物件。
  - `unsure`：不確定，或張數還不夠。
  - `background`：畫面是背景，沒有物件。
- `label`、`name`、`sim`：最像的已學類別（包含背景）和相似度；沒有可以比的就省略。
- `frames`：這次平均了幾張。`age_s`：最新一次比對距離現在幾秒。
- 沒有 `gate` 欄位就是沒有把關（沒設 Jetson、Jetson 離線、還沒有結果，或結果超過 5 秒），client 照以前的方式顯示。
- 有學過的物件還沒有特徵時，不會說 `new`，改回 `unsure`。

### `learn_background`（client → 樹莓派）

```json
{"type": "learn_background", "run": "r5", "format": "png", "frames": ["<base64>", "…"]}
```

拍一段沒有物件的畫面當「背景」類別。沒有 Jetson 也能用。`frames` 和 `learn` 一樣，之後走一般的
`learn_progress` → `learn_done`／`learn_failed`。`label` 由樹莓派決定；背景只有一個類別，再送一次就是補充新的背景。

`hello`、`status` 多一個 `background`：背景類別的 label，還沒學過是 `null`。樹莓派端不支援時整個欄位省略，client 就不顯示背景按鈕。
背景的名稱固定是「背景」，會出現在 `names` 裡，不能改名，也不會出現在 `proposal.candidates` 裡（下一條除外）。
`topk[0]` 是背景時，client 顯示「沒有物件」。

`identify` 看到的是背景時，`proposal` 是 `decision: "known"`，`candidates[0]` 是背景。使用者可以選「有東西，是新物件」，
照一般的 `confirm`（`label: null`）；選「再學一次」就是補充背景。
