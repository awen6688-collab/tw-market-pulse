# 雲端部署與手機看板設定教學（CLOUD_SETUP.md）

只要完成一次設定，之後**就算家裡電腦關機、人出門在外**：
- 每個週一至週五 **台灣時間 15:30**，GitHub 雲端會自動抓取最新台股公開盤後數據、用 Gemini 生成 AI 摘要，**自動推播到你的 LINE / Telegram**。
- 同時把最新 `data/` 公開 JSON 推送回專案庫，**手機與平板瀏覽器打開專屬網址就能看深色互動看板**（含歷史日期切換、一鍵複製摘要純文字）。

---

## ⚠️ 開始前先看清楚這 2 件事（很重要）

1. **安全紅線**：本專案 100% 只含台股公開市場統計（不含任何個人庫存、券商明細或下單功能）。`.gitignore` 已嚴格封鎖 `.env`、`__pycache__`、`.venv`、`*.lnk` 捷徑與所有金鑰檔。**所有 API 金鑰只會填進 GitHub 網頁的 Secrets，絕不會上傳到程式碼裡面。**
2. **Public vs Private（免費方案限制）**：
   - GitHub **免費帳號**若要開啟 **GitHub Pages**（免費手機瀏覽器網址），專案庫必須選 **`Public`（公開）**。
   - 若你只想要手機收 LINE / Telegram 推播、不開網頁看板，可選 **`Private`（私有）**（要讓私有庫也能開 GitHub Pages 需升級 GitHub Pro）。

---

## 步驟 1：在 GitHub 建立專案並上傳程式

1. 登入你的 GitHub 帳號（`awen6688-collab`）。
2. 點右上角 **`+`** → **`New repository`**。
3. 填寫：
   - **Repository name**：建議取名 `tw-market-pulse`
   - **Visibility**：要開免費 GitHub Pages 請選 **`Public`**（僅收推播不開網頁可選 **`Private`**）
   - **不要勾選** `Add a README file`、`.gitignore` 或 `license`
4. 點 **`Create repository`**。
5. 在本機開啟 **PowerShell**，進入 `02_每日盤後大盤總結` 資料夾，依序執行：

```powershell
# 初始化 Git 倉庫並設定主分支為 main
git init
git branch -M main

# 先檢查有哪些檔案（務必確認清單內「沒有」.env、.venv、__pycache__、*.lnk）
git status

# 加入本工具檔案與公開盤後資料 data/
git add .gitignore .env.example .github/workflows/daily_market_summary.yml fetch_market_summary.py notifier.py server.py index.html manifest.json sw.js icon-192.png icon-512.png requirements.txt README.md CLOUD_SETUP.md data/ 每日盤後大盤總結小工具.bat 每日盤後大盤總結小工具_操作使用說明書.docx

# 首次提交
git commit -m "feat: 支援 GitHub Pages 靜態看板與 Actions 每日自動推播"

# 綁定遠端並推送（請確認帳號與專案名正確）
git remote add origin https://github.com/awen6688-collab/tw-market-pulse.git
git push -u origin main
```

---

## 步驟 2：在 GitHub 網頁填入 6 組 Secrets 金鑰

1. 打開你的專案庫頁面：`https://github.com/awen6688-collab/tw-market-pulse`
2. 點上方分頁 **`Settings`**。
3. 左側選單依序點：**`Security`** → **`Secrets and variables`** → **`Actions`**。
4. 在 **`Repository secrets`** 點擊 **`New repository secret`**，把這 **6 組** 一一貼上（名稱完全區分大小寫；值從本機上層 `E:\我的AI讀書室\.env` 複製）：

| Secret 名稱 | 說明 |
| :--- | :--- |
| `GEMINI_API_KEY` | 你的 Google AI Studio 免費專案金鑰 |
| `GEMINI_MODEL` | 填入 `gemini-3.5-flash-lite`（不填時工作流也會自動用此模型） |
| `TELEGRAM_BOT_TOKEN` | 你的 Telegram Bot Token |
| `TELEGRAM_CHAT_ID` | 你的 Telegram Chat ID |
| `LINE_CHANNEL_ACCESS_TOKEN` | 你的 LINE Messaging API Channel Access Token |
| `LINE_USER_ID` | 你的 LINE userId 或群組 groupId |

> **小提醒**：工作流已經強制設定 `NOTIFY_TEST_MODE=false`，不需要額外新增這個 Secret；所有金鑰在執行紀錄中都會自動遮蔽成 `***`。

---

## 步驟 3：開啟 GitHub Pages 取得手機專屬網址

1. 留在專案庫 **`Settings`** 分頁。
2. 左側選單點擊 **`Pages`**。
3. 在 **`Build and deployment`** 區塊設定：
   - **Source**：選擇 **`Deploy from a branch`**
   - **Branch**：選擇 **`main`**、資料夾選 **`/ (root)`**
   - 點擊 **`Save`**
4. 等待約 1～2 分鐘，重新整理 **`Pages`** 頁面，上方就會出現你的專屬手機看板網址：
   - **`https://awen6688-collab.github.io/tw-market-pulse/`**
5. **手機實測**：用手機瀏覽器打開該網址 → 確認自動進入靜態網頁模式（右上角按鈕會自動變成 **「複製今日摘要純文字（可貼至 LINE / 筆記）」**），加到手機「主畫面捷徑」就跟 App 一樣方便！

---

## 步驟 4：馬上測試一次每日自動排程

1. 點專案庫上方 **`Actions`** 分頁。
2. 左側點選 **`每日盤後大盤總結自動更新與推播`**。
3. 點右側 **`Run workflow`** → 保持 `main` → 再按 **`Run workflow`**。
4. 等約 1 分鐘出現綠色勾勾 **`✓`**，確認：
   - 手機 Telegram / LINE 收到最新 AI 版盤後大盤總結；
   - 專案庫的 `data/` 出現自動提交紀錄；
   - 約 1 分鐘後重新整理 GitHub Pages 網址即顯示最新數據。

---

## 常見小叮嚀

- **排程時間調整**：預設週一至週五台灣時間 **15:30**（`cron: '30 7 * * 1-5'`）。若想等三大法人與期交所完全更新完畢，隨時可改為 `'0 9 * * 1-5'`（台灣時間 **17:00**）。
- **Actions 寫入權限**：若步驟 (c) 自動 `git push` 時出現 `403` 權限錯誤，請到 **`Settings` → `Actions` → `General` → `Workflow permissions`**，改選 **`Read and write permissions`** 並按 **`Save`**。
- **本機模式不受影響**：在家雙擊 `每日盤後大盤總結小工具.bat` 打開 `http://localhost:8050` 時，看板會自動偵測到本機 `/api/dates` 並維持完整的本機 API 與推播功能；同時也支援完整 PWA 圖表、離線快取與三大法人近 5 日柱狀圖。

---

## 步驟 5：如何將網址安裝到 Android 手機與平板桌面變成獨立 App（PWA）

本看板已升級為標準 **PWA（漸進式網頁應用程式）**，內建專屬深色金融風格圖示（`icon-192.png` / `icon-512.png`）、全螢幕 `standalone` 顯示模式與離線快取（`sw.js`）。完成 GitHub Pages 部署後，即可在**三星手機與 11 吋平板**上像原生 App 一樣一鍵啟動、無網址列全螢幕瀏覽！

### 方法 A：使用 Google Chrome（推薦，支援一鍵安裝）

1. 在 Android 手機或平板打開 **Chrome 瀏覽器**，前往你的專屬網址：
   - **`https://awen6688-collab.github.io/tw-market-pulse/`**
2. **快速安裝**：若頁面標題右側自動出現藍色的 **「安裝 App」** 小按鈕，直接點一下並確認「安裝」即可。
3. **手動安裝（若未自動彈出按鈕）**：
   - 點擊右上角 **`⋮`（三個點選單）**。
   - 選擇 **「新增至主畫面」** 或 **「安裝應用程式」**。
   - 在彈出視窗確認名稱為 **「台股盤後戰情」**（短名稱「盤後總結」），點擊 **「安裝」**。
4. 等待數秒後，手機／平板桌面就會出現專屬的深色紅綠柱狀圖 App 圖示！

### 方法 B：使用三星內建瀏覽器（Samsung Internet）

1. 打開 **Samsung Internet**，進入 `https://awen6688-collab.github.io/tw-market-pulse/`。
2. 點擊網址列右側的 **「向下箭頭＋加號（安裝）」** 圖示，或點擊右下角 **`≡` 選單 →「新增頁面至」→「主畫面」**。
3. 確認圖示與名稱 **「台股盤後戰情」**，點擊 **「新增」／「安裝」**。

### 安裝後的體驗與使用小提醒

- **獨立全螢幕無網址列**：從桌面圖示開啟後，會以獨立 App 視窗啟動（無瀏覽器網址列與分頁列），深色狀態列與畫面無縫融合；在 Android 最近使用 App 清單中也會獨立顯示為「台股盤後戰情」。
- **直立／橫放自動切換排版**：
  - **三星手機直立**：自動採單欄清晰排版，上下順暢滑動免左右捲動；點擊柱狀圖可顯示三大法人數值。
  - **11 吋平板橫放**：自動展開為多欄戰情室排版，左欄「三大法人近 5 日／當日買賣超柱狀圖」、右欄「市場多空溫度計」與「選擇權 Max OI 支撐壓力區間條」一目瞭然。
- **基礎離線快取**：當人在高鐵、地下室或暫時斷網時，仍可開啟 App 檢視最近一次連線快取的盤後戰情畫面（頁尾狀態燈會自動提示「離線瀏覽模式」）；恢復網路後重新開啟即會自動抓回最新 JSON 數據。
- **如何更新或移除 App**：未來只要 GitHub Pages 推送新版程式與資料，App 下次有網路開啟時會自動更新（`sw.js` 採網路優先策略）。若想移除，只要像一般 App 一樣長按桌面圖示 → 點「解除安裝」即可，完全不留殘檔。
