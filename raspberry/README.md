# raspberry 
正來部署在樹莓派上，回傳記憶體用量、訓練時間、預測結果

和 client 之間的訊息格式見 [../PROTOCOL.md](../PROTOCOL.md)。`client/mock_pi.py` 是照協定寫的模擬版，可以從它改起：訊息收發照用，把模擬的辨識、Learn mode、量測換成真的模型和 EAI-project `utils/perf.py` 的 `pi_status()`。
