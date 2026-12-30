# raspberry

部署在樹莓派上：回傳記憶體用量、溫度、時脈、預測結果，跑 Learn mode。和 client 之間的訊息格式見 [../PROTOCOL.md](../PROTOCOL.md)。

| 檔案 | 內容 |
|---|---|
| `server.py` | WebSocket server（8765）；量記憶體、溫度、時脈；管理 worker。不限制記憶體。網頁不在這裡，在自己的電腦上用 `../client.sh` 開 |
| `worker.py` | 模型：辨識和 Learn mode。放在 `systemd-run --user --scope -p MemoryMax=1G -p MemorySwapMax=0` 裡，被 OOM kill 時 server 不受影響 |
| `state/` | 學過的狀態（可訓練段、optimizer、replay buffer、學過的物件），每次學完更新；不進 git |

## 啟動

在自己的電腦上用 [../pi.sh](../pi.sh) 最方便：`./pi.sh start`、`./pi.sh stop`、`./pi.sh status`、`./pi.sh log`，改了程式就 `./pi.sh sync` 再 `./pi.sh restart`。它在背景啟動，ssh 斷線也不會停，輸出寫到樹莓派的 `~/eai-demo-server.log`。下面是它實際執行的指令，在樹莓派上手動啟動時用。

樹莓派上 `~/EAI-project` 和 `~/EAI-demo` 並排，借用 EAI-project 的環境（不改它的 `pyproject.toml`）。一定要帶 `--extra remat`，不然 uv 會把 Rockmate 移掉。

```bash
cd ~/EAI-demo
uv run --project ~/EAI-project --extra remat --with "websockets>=14" \
    python raspberry/server.py --weights nas-p2_l11_128
```

server 會印出 WebSocket 位址，例如 `ws://172.20.10.2:8765/`。網頁在自己的電腦上用 `./client.sh` 開。

- `--weights`：用哪一個權重。可以寫 `~/EAI-project/weights/` 裡的檔名（`.pth` 可省略），也可以寫路徑。目前有 `nas-p2_l11_128`、`nas-p12_l10_128`、`AutoFormer-T_l11_128`。ℓ 和模型名稱從檔案裡讀。
- 第一次用某個權重時，會先在 cgroup 外建 Rockmate 排程，存到 `~/EAI-project/outputs/remat_cache`（nas-p2 約 1.5 分鐘），之後直接載入。期間 client 顯示「載入中」。
- 學過的狀態存在 `raspberry/state/<權重檔名>.pt`，不覆蓋原本的 `.pth`。重啟 server 或 OOM 重啟 worker 後會接著用。要從頭開始就加 `--reset`，或刪掉這個檔案。
- 直接在 ssh 裡前景執行的話，ssh 斷線時 server 會跟著結束，所以用 `pi.sh`。worker 的 cgroup 掛在 user 的 systemd 底下；樹莓派的桌面登入讓它一直開著。如果改成不登入桌面，要 `loginctl enable-linger`。

## 選項

| 選項 | 作用 |
|---|---|
| `--weights` | 權重，預設 `nas-p2_l11_128` |
| `--limit 1024` | worker 的記憶體上限（MiB），也就是 cgroup 的 `MemoryMax`，也是曲線上的紅線 |
| `--no-cgroup` | worker 不放進 cgroup：不會被 OOM kill，記憶體可以超過紅線 |
| `--remat-off` | 一開始 remat 是關的 |
| `--no-remat` | 不建也不載入 Rockmate，只能 remat 關 |
| `--reset` | 不載入之前學過的狀態 |
| `--reserve-mib 64` | 每步預算要扣掉的 Rockmate 常駐記憶體 |
| `--port` | WebSocket 埠（8765） |
| `--project` | EAI-project 的位置，預設 `~/EAI-project` |

## 怎麼做的

- **辨識**：server 把 PNG / JPEG 解碼成 uint8 128×128 交給 worker。worker 做 `core50.normalize()` → 凍結段 → 可訓練段 → softmax，回傳前 5 名。學習或載入中收到的 `frame` 一律回 `skipped: "busy"`。
- **Learn mode**：和 `src.cl.LatentReplay` 相同：新的 latent，加上從 replay buffer 抽的最多 300 筆舊 latent；batch 64、2 epochs、SGD momentum 0.9、FP16 buffer 1500 筆。每步固定 64 筆，最後一批從這次的資料隨機補滿，符合 Rockmate 排程的輸入形狀。buffer 有 300 筆以上時，一次是 12 步；物件還少時，第二個物件起至少跑 8 步（`worker.py` 的 `MIN_STEPS`）。和 `src.cl` 不同的是，交叉熵和辨識都只看學過的類別，不然學第一個物件時會把其他類別壓得很低，後面的物件學不好。
- **remat**：worker 啟動時載入 Rockmate 排程。切換 remat 只是改訓練時用哪個 forward，參數和 optimizer 共用，所以切換是立即的。
- **記憶體**：`mem_mib` 是 worker cgroup 的 `memory.current`，每 0.1 s 取樣，送出這段期間的最大值。`peak_mib` 是學習期間的最大值；cgroup 的 `memory.peak` 在這段期間變高的話，也算進去。
- **OOM**：讀 cgroup `memory.events` 的 `oom_kill`，或 worker 被 SIGKILL 結束，就送 `learn_failed`（`reason: "oom"`），再重啟 worker（`status: loading`），從 `state/` 恢復。2 分鐘內結束超過 3 次就停在 `error`。

## 2026-12-18 實測（nas-p2，ℓ = 11）

用合成影像在樹莓派 4 上跑完整個流程：

| 項目 | 結果 |
|---|---|
| worker 待命 | RSS 372 MiB；載入學過的狀態後 419 MiB |
| 辨識一張 | 約 400 ms |
| 凍結段編碼 60 張 | 約 7 s |
| 每個訓練步 | 約 1.6 s（不論 remat 開或關） |
| Learn mode 峰值 | 480–580 MiB（remat 開或關都在 1 GiB 內） |
| OOM | 刻意用 `--limit 520 --no-remat` 觸發：收到 `learn_failed`（oom），worker 重啟，之前學過的物件還在 |

nas-p12（ℓ = 10）也跑過同樣的流程：峰值 remat 開 607–701 MiB、關 719 MiB，每步約 2.5–3.5 s。

這兩個網路的可訓練段只有 1–2 個 block，remat 關也不會超過 1 GiB，所以 remat 開和關在曲線上差不多，看不到 OOM。Rockmate 排程三個權重都已經建好（nas-p2 93 s、nas-p12 131 s、AutoFormer-T 79 s）。

`.pth` 的分類頭沒在 CORe50 上訓練過（bias 全是 0），所以一開始沒有學過的物件，要在 demo 現場一個一個教。
