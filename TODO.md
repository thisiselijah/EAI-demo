# TODO：樹莓派端和 client

樹莓派端的 server 放在 `raspberry/`，從 `client/mock_pi.py` 改起，訊息格式照 [PROTOCOL.md](PROTOCOL.md)。需要模型時借用 EAI-project 的環境，不改它的 `pyproject.toml`：

```bash
# 樹莓派上：~/EAI-project 和 ~/EAI-demo 並排
uv run --project ~/EAI-project --extra remat --with "websockets>=14" python raspberry/server.py --weights nas-p2_l11_128
```

**已確定**
- 硬體：Raspberry Pi 4B 8 GB
- remat：只用 Rockmate，不做 checkpoint 備案
- 模型：組員 NAS 選出的網路的 `.pth`，不另外匯出；推論和 Learn mode 都直接從這個 `.pth` 載入
- 權重放在 EAI-project 的 `weights/`（不進 git），用 `--weights` 選：`nas-p2_l11_128`、`nas-p12_l10_128`、`AutoFormer-T_l11_128`

**待確認**
- [x] 向組員拿 `.pth`：`export_subnet.py` 的格式（`config` + `state_dict`），ℓ 存在 `cut`；分類頭沒在 CORe50 上訓練過（bias 全是 0），所以一開始 `learned` 是空的
- [ ] replay buffer 從哪裡來：`.pth` 裡沒有。目前從空的開始，demo 時現場教；要像 NICv2 一開始就會 10 個物件，得把 CORe50 第 0 批放到樹莓派上先訓練一次

## raspberry 第 1 段：只有量測

- [x] `raspberry/server.py`：WebSocket 8765 埠，連上送 `hello`，回 `pong`；多個 client 時 `telemetry`、`status` 廣播給所有人
- [x] `telemetry` 每 0.25 s：cgroup 的 `memory.current`、`memory.peak`、`memory.max`；溫度讀 sysfs；時脈和 `throttled` 用 `vcgencmd`，每秒讀一次
- [x] `set_remat` 回 `status`；學習或載入中 `frame` 回 `skipped: "busy"`

驗收：client 連真的樹莓派，記憶體、溫度、時脈曲線會動，remat 開關切得過去。

## raspberry 第 2 段：辨識

- [x] worker 啟動時載入 `.pth`；之後學過的狀態（可訓練段、optimizer、replay buffer、學過的物件）另存一份，不覆蓋原本的 `.pth`
- [x] worker process：server 解碼成 uint8 後傳給 worker → `core50.normalize()` → 凍結段 → 可訓練段 → softmax 取前 5，回 `infer_ms`
- [x] `hello.learned` 從載入的狀態讀，不寫死

驗收：學過的物件答對，沒學過的答錯。

## raspberry 第 3 段：學習和 OOM

- [x] worker 用 `systemd-run --user --scope -p MemoryMax=1G -p MemorySwapMax=0` 啟動；server 不限記憶體
- [x] Learn mode 接 `LatentReplay`，加進度 callback 送 `learn_progress`；每步固定 64 筆，配合 Rockmate 排程的輸入形狀（共 12 步）
- [x] Rockmate 排程第一次啟動時建好快取（求解約 5–8 分鐘，綁定這台樹莓派，之後直接載入）；worker 啟動時先載入，切換 remat 只換 forward，參數共用
- [x] 讀 `memory.events` 的 `oom_kill` 偵測 OOM → 送 `learn_failed`（`reason: "oom"`）→ 重啟 worker（送 `status: loading`），從另存的狀態恢復
- [x] 每次學完存檔
- [x] `websockets` 的 `max_size` 設成 16 MiB（60 張 PNG 約 2–4 MB）

驗收：remat 開能學完，cgroup 峰值 < 1 GiB，時間和 NAS 的預估相符；remat 關會 OOM，worker 重啟後之前學過的物件還在。

2026-12-18 用 nas-p2（ℓ = 11）和合成影像實測，見 [raspberry/README.md](raspberry/README.md)：
- [x] remat 開能學完，峰值 480–580 MiB
- [x] OOM 流程：用 `--limit 520 --no-remat` 觸發，`learn_failed`（oom）→ worker 重啟 → 學過的物件還在
- [ ] remat 關「自然」OOM：nas-p2 的可訓練段只有 1 個 block，remat 關也只到約 580 MiB，不會超過 1 GiB。要展示 remat 的效果，得用 ℓ 比較小的網路（例如 AutoFormer-S ℓ = 9），要和組員討論
- [ ] 用真的 CORe50 影像驗收：樹莓派上目前沒有資料
- [ ] 時間和 NAS 的預估比對

## client

- [x] remat 切換的 5 秒等待：不用改 client，server 收到 `set_remat` 立刻回 `status`（Rockmate 在 worker 啟動時就載入了，切換不用等）
- [x] `client/README.md` 的「接真的樹莓派」改成實際的啟動指令
- [ ] （可選）預設位址改成 `ws://raspberrypi.local:8765`

注意：client 15 秒沒收到訊息就會重連，所以學習中和 worker 重啟時，server 都要繼續送 `telemetry`（不用改 client）。
