# Client
## 畫面
用於在網頁端顯示輸入（影片），樹莓派的記憶體使用量曲線（1GB）、溫度、時脈和樹莓派預測結果

## 功能性
 - remat 開關

---

## 怎麼跑

不需要建置、不需要 npm，離線也能用。網頁要用 http 開（瀏覽器不准 ES module 從 `file://` 載入）。

**還沒有樹莓派：用模擬的樹莓派**（訊息格式和真的一樣，數字取自 EAI-project `REPORT.md` 的實測）

```bash
uv run client/mock_pi.py --speed 10      # 時間加速 10 倍；uv 會自動裝 websockets
# 或：pip install "websockets>=14" && python3 client/mock_pi.py --speed 10
```

開 http://localhost:8000 ，會自動連上 `ws://localhost:8765`。

**接真的樹莓派**

在樹莓派上啟動 server（細節見 [../raspberry/README.md](../raspberry/README.md)）：

```bash
cd ~/EAI-demo
uv run --project ~/EAI-project --extra remat --with "websockets>=14" \
    python raspberry/server.py --weights nas-p2_l11_128
```

網頁在自己的電腦上開：`./client.sh`（樹莓派的位址用 `./pi.sh address` 設定），或 `python3 client/serve.py` 後開 `http://localhost:8000/?ws=ws://<樹莓派 IP>:8765`。也可以開網頁後點右上角的連線狀態改位址（會記住）。

## Demo 流程

1. 按「圖片資料夾」選 CORe50 的一個 session，例如 `core50_128x128/s11`，輸入標題會出現片段選單（o1–o50）。檔名 `C_11_12_000.png` 或資料夾 `o12` 會自動解析成正確答案。
2. 選一個還沒學過的物件：辨識結果會答錯，通常被認成同類別裡學過的物件。
3. 按「學習這個物件」：從 300 張平均取 60 張（第 0、5、10…295 張，和 `src.core50.subsample(keep=0.2)` 相同），CORe50 的 PNG 原檔直接送到樹莓派跑 Learn mode。記憶體曲線會標出這一段，紅線是 1 GiB 上限。
4. 學完再看辨識結果，應該會答對。
5. 關掉 remat 再學一個：記憶體會頂到上限被 OOM kill（有 cgroup），或衝過紅線（沒有 cgroup）。學習紀錄表會並排列出每次的時間和峰值。

影片檔和攝影機也可以用。影片會跳到平均分布的時間點擷取；攝影機會連續擷取約 6 秒，請在鏡頭前慢慢轉動物體，並自己選要學的物件。

## 自動標記

樹莓派有接 Jetson 老師時（`hello` 有 `teacher` 欄位），輸入下方會多一個「這是什麼？」。把物件放到鏡頭前按一下，不用選類別：

| 判斷 | 接下來 |
|---|---|
| 沒看過，而且有把握 | 自己取名、直接開始學 |
| 學過 | 顯示「這是 杯子 #1」，可以再學一次，或說它是別的物件 |
| 不確定 | 問是哪一個學過的物件，或是新的；名稱可以改，也可以點 Jetson 建議的名稱。沒回答會自動取消 |
| Jetson 連不上 | 一樣可以學，自己取名 |

學過的物件用「幫物件改名」改名。原本的手動學習收在「自己選類別」裡。樹莓派沒有老師時不會出現這些，用法和以前一樣。

用自動標記學會的物件會放在空的位置，不一定是 CORe50 檔名裡的編號，所以學完後「正確答案」會自動改成實際的位置（攝影機除外）。

## 畫面上有什麼

| 區塊 | 內容 |
|---|---|
| 頂列 | 樹莓派、模型、ℓ；連線狀態和延遲（點了可以改位址）；**remat 開關**，以樹莓派確認的狀態為準，學習中不能切換 |
| 輸入 | 圖片資料夾、影片檔、攝影機，也可以直接拖進來。框起來的正方形是送給樹莓派的範圍（128×128） |
| 辨識結果 | 送出的畫面（原尺寸）、top-5、對不對、來回延遲、樹莓派推論時間、最近 30 張的正確率 |
| 記憶體使用量 | 記憶體曲線和 1 GiB 上限；每次學習的區段（藍色是 remat 開，橘色是 remat 關）、峰值、OOM 標記；滑鼠移上去看當時的溫度和時脈 |
| 溫度、時脈、狀態 | 最近 5 分鐘的小曲線；`vcgencmd get_throttled` 解讀成「降頻中」「曾電壓不足」等 |
| 學習新物件 | 選物件和張數；進度（擷取、凍結段編碼、12 步）和預計剩餘時間；學習紀錄表；下載記憶體 CSV（每筆標明屬於哪次學習）和紀錄 JSON，可以拿去畫報告的圖 |

## mock_pi.py 的選項

| 選項 | 作用 |
|---|---|
| `--speed 10` | 時間加速，畫面上的秒數也會跟著變短 |
| `--cut 6` | ℓ = 6（預設 9） |
| `--no-cgroup` | remat 關時不會 OOM，曲線超過上限、照樣學完 |
| `--no-fan` | 沒有風扇：學習時升到 80 °C 以上並降頻 |
| `--remat-off` | 一開始 remat 是關的 |
| `--known 0,5,10` | 一開始學過的物件，預設每類第 1 個 |
| `--decide unsure` | 自動標記一律判斷成 `new`、`known` 或 `unsure`；預設 `auto`：看過的畫面認得，沒看過的輪流直接學、詢問 |
| `--teacher-offline` | Jetson 連不上 |
| `--no-teacher` | 沒有自動標記，和以前一樣 |
| `--teacher-s 3`、`--expires 20` | 老師回答要幾秒、詢問幾秒後取消 |
| `--port`、`--http-port` | WebSocket 埠（8765）、網頁埠（8000，0 是不開網頁） |

## 檔案

| 檔案 | 內容 |
|---|---|
| `index.html`、`css/style.css` | 版面 |
| `js/main.js` | 把各部分接起來 |
| `js/connection.js` | WebSocket、自動重連、ping |
| `js/sources.js` | 輸入來源：CORe50 圖片序列、影片、攝影機；取中央正方形、平均取樣 |
| `js/framepump.js` | 送畫面辨識，一次只有一張在路上，樹莓派慢時不會塞車 |
| `js/charts.js` | 記憶體曲線和小曲線（canvas，不用外部函式庫） |
| `js/learn.js` | Learn mode 的流程、進度、紀錄表 |
| `js/identify.js` | 自動標記的流程和詢問的面板 |
| `js/rename.js` | 改名的對話框 |
| `js/core50.js` | 物件編號和名稱，和 EAI-project `src/core50.py` 一致；自訂名稱也在這裡 |
| `serve.py` | 提供網頁的小 server |
| `mock_pi.py` | 模擬樹莓派，也是樹莓派端的參考實作 |
| `fonts/` | B612 字型（SIL OFL 1.1），數字等寬、投影時好讀 |

## 常見問題

- **點兩下 index.html 沒反應**：要用 http 開，見上面。
- **攝影機打不開**：瀏覽器只允許 `http://localhost` 或 https 使用攝影機。從別台電腦用 IP 開網頁時不能用攝影機，改用圖片資料夾或影片。
- **學習時連線斷掉，紀錄寫「訊息太大」**：樹莓派端 websockets 的 `max_size` 要調高，見 PROTOCOL.md。
- **Windows 上網頁空白**：有些 Windows 的 `python -m http.server` 會把 `.js` 當成純文字，改用 `serve.py`。

## 和樹莓派之間的協定

見 [../PROTOCOL.md](../PROTOCOL.md)。
