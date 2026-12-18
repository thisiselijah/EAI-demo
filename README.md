# EAI Demo

EAI 期末專題（樹莓派上的持續學習）的現場 demo：網頁顯示輸入影片和樹莓派的辨識結果，並即時畫出記憶體、溫度、時脈，比較 remat 開和關。

| 路徑 | 內容 |
|---|---|
| [client/](client/) | 網頁 client：輸入、辨識結果、記憶體曲線（1 GiB 上限）、溫度和時脈、remat 開關、學習新物件 |
| [raspberry/](raspberry/) | 部署在樹莓派上，回傳記憶體用量、訓練時間、預測結果 |
| [PROTOCOL.md](PROTOCOL.md) | client 和樹莓派之間的 WebSocket 訊息格式 |

## 使用方法

```bash
./pi.sh address
./pi.sh address 192.168.0.42
./pi.sh start
./pi.sh start --weights nas-p12_l10_128
./pi.sh stop
./pi.sh restart
./pi.sh status
./pi.sh log
./pi.sh sync
./pi.sh model
./pi.sh model nas-p12_l10_128
./client.sh
./client.sh --port 9000
```

不需要樹莓派也能先試：

```bash
uv run client/mock_pi.py --speed 10
# 開 http://localhost:8000
```
