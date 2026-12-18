# TODO：樹莓派端和 client

樹莓派端的 server 放在 `raspberry/`，從 `client/mock_pi.py` 改起，訊息格式照 [PROTOCOL.md](PROTOCOL.md)。需要模型時借用 EAI-project 的環境，不改它的 `pyproject.toml`：

```bash
# 樹莓派上：~/EAI-project 和 ~/EAI-demo 並排
uv run --with websockets python raspberry/server.py                          # 第 1 段
uv run --project ~/EAI-project --with websockets python raspberry/server.py  # 第 2、3 段
```

**已確定**
- 硬體：Raspberry Pi 4B 8 GB
- remat：只用 Rockmate，不做 checkpoint 備案
- 模型：組員 NAS 選出的最佳網路的 `.pth`，不另外匯出；推論和 Learn mode 都直接從這個 `.pth` 載入

**待確認**
- [ ] 向組員拿 `.pth`，並確認：怎麼載入（整個模型還是 state_dict）、切在哪一層（ℓ）、訓練過哪些物件（就是 `hello.learned`）
- [ ] replay buffer 從哪裡來：`.pth` 裡有沒有；沒有的話，要用訓練過的資料在樹莓派上算一次 latent

## raspberry 第 1 段：只有量測

- [ ] `raspberry/server.py`：WebSocket 8765 埠，連上送 `hello`，回 `pong`；多個 client 時 `telemetry`、`status` 廣播給所有人
- [ ] `telemetry` 每 0.25 s：cgroup 的 `memory.current`、`memory.peak`、`memory.max`；溫度讀 sysfs；時脈和 `throttled` 用 `vcgencmd`，每秒讀一次
- [ ] `set_remat` 先只記狀態，回 `status`；`frame` 一律回 `skipped: "busy"`

驗收：client 連真的樹莓派，記憶體、溫度、時脈曲線會動，remat 開關切得過去。

## raspberry 第 2 段：辨識

- [ ] worker 啟動時載入 `.pth`；之後學過的狀態（可訓練段、optimizer、replay buffer、學過的物件）另存一份，不覆蓋原本的 `.pth`
- [ ] worker process：server 解碼成 uint8 後傳給 worker → `core50.normalize()` → 凍結段 → 可訓練段 → softmax 取前 5，回 `infer_ms`
- [ ] `hello.learned` 從載入的狀態讀，不寫死

驗收：學過的物件答對，沒學過的答錯。

## raspberry 第 3 段：學習和 OOM

- [ ] worker 用 `systemd-run --user --scope -p MemoryMax=1G -p MemorySwapMax=0` 啟動；server 不限記憶體
- [ ] Learn mode 接 `LatentReplay`，加進度 callback 送 `learn_progress`；每步固定 64 筆，配合 Rockmate 排程的輸入形狀（共 12 步）
- [ ] Rockmate 排程第一次啟動時建好快取（求解約 5–8 分鐘，綁定這台樹莓派，之後直接載入）；worker 啟動時先載入，切換 remat 只換 forward，參數共用
- [ ] 讀 `memory.events` 的 `oom_kill` 偵測 OOM → 送 `learn_failed`（`reason: "oom"`）→ 重啟 worker（送 `status: loading`），從另存的狀態恢復
- [ ] 每次學完存檔
- [ ] `websockets` 的 `max_size` 設成 16 MiB（60 張 PNG 約 2–4 MB）

驗收：remat 開能學完，cgroup 峰值 < 1 GiB，時間和 NAS 的預估相符；remat 關會 OOM，worker 重啟後之前學過的物件還在。

## client

- [ ] remat 切換的 5 秒等待：收到 `status: loading` 時延長等待，避免載入 Rockmate 時誤判逾時
- [ ] `client/README.md` 的「接真的樹莓派」改成實際的啟動指令
- [ ] （可選）預設位址改成 `ws://raspberrypi.local:8765`

注意：client 15 秒沒收到訊息就會重連，所以學習中和 worker 重啟時，server 都要繼續送 `telemetry`（不用改 client）。
