# 每日盤後大盤總結 (TW Market Pulse)

本機獨立的台股盤後公開數據總結看板。僅使用 TWSE、TPEx、TAIFEX 公開統計與 Gemini API 摘要，嚴禁接入任何個人庫存、帳戶損益或下單功能。

## 檔案架構

- `index.html`：前端看板網頁（保留原 Google Stitch 深色設計，改為動態載入真實 JSON 與推播 API）
- `fetch_market_summary.py`：自動抓取最新交易日大盤、量能、漲跌家數、三大法人、台指期未平倉、小台散戶多空比、強弱勢類股，並呼叫 Gemini API 生成 3 點核心摘要與 3 點明日觀察重點
- `notifier.py`：純文字訊息排版與 Telegram Bot / LINE Messaging API（含舊版 LINE Notify 相容欄位）推播模組
- `server.py`：僅綁定 `127.0.0.1:8050` 的輕量本機伺服器，提供網頁與 API
- `run_daily_summary.bat`：Windows 一鍵啟動檔（抓取更新 → 啟動伺服器 → 開啟瀏覽器）
- `requirements.txt`：Python 套件清單
- `.env.example`：環境變數設定範本（複製為 `.env` 後填入）
- `data/`：每日盤後 JSON 存檔（`YYYY-MM-DD.json`）與日期清單（`index.json`）

## 快速開始

1. 安裝依賴套件：
   ```powershell
   pip install -r requirements.txt
   ```
2. 複製 `.env.example` 為 `.env`，依需要填入：
   - `GEMINI_API_KEY`（留空則自動改用本地規則摘要）
   - `NOTIFY_TEST_MODE`（預設 `true`，推播按鈕僅會開啟預覽視窗而不實際對外發送；設定完成後改為 `false`）
   - `TELEGRAM_BOT_TOKEN` / `TELEGRAM_CHAT_ID` 或 `LINE_CHANNEL_ACCESS_TOKEN` / `LINE_TARGET_USER_ID`
3. 雙擊 `run_daily_summary.bat` 即可自動更新並開啟 `http://localhost:8050`。

## 常用指令

```powershell
# 抓取最新交易日並生成摘要
python fetch_market_summary.py

# 補抓最近 5 個交易日（方便測試日期切換）
python fetch_market_summary.py --backfill 5

# 僅抓數據不呼叫 Gemini API
python fetch_market_summary.py --skip-ai

# 測試模式預覽推播排版
python notifier.py --test
```
