# GitHub Actions 雲端自動排程推播設定教學

> **適用專案**：`04_量化投資程式 / 02_每日盤後大盤總結`（純公開市場統計數據，不含個人庫存與下單功能）  
> **目標帳號**：`awen6688`（**私有專案庫 Private Repository**）  
> **預設排程**：週一至週五 **台灣時間 15:30**（UTC `07:30`），並支援網頁一鍵手動觸發（`workflow_dispatch`）

---

## 一、上傳前安全確認

本資料夾已完成以下兩項雲端自動化檔案建置：

1. **工作流檔案**：`.github/workflows/daily_market_summary.yml`（自動安裝 `requirements.txt` → 執行 `fetch_market_summary.py` → 執行 `notifier.py`）
2. **忽略清單**：`.gitignore`（已嚴格排除 `.env`、`.env.*`、`*.key`、`*.pem`、`*secret*`、`*token*`、`*.lnk` 本機捷徑、`data/*.json` 與快取檔；僅保留 `.env.example` 範本）

> **最高安全提醒**  
> 本機金鑰檔位於上層讀書室根目錄的 `.env`，且 `.gitignore` 已嚴格攔截本機所有敏感設定檔。**切勿把 `.env` 複製進專案並上傳，也切勿把專案庫設為 Public（公開）。**

---

## 二、步驟 1：在 GitHub 建立私有專案庫（Private）

1. 登入 GitHub 帳號 **`awen6688`**。
2. 點擊右上角 **`+`** → **`New repository`**。
3. 填寫以下資訊：
   - **Repository name**：建議填寫 `tw-market-pulse`（純英文好管理）
   - **Visibility**：務必選擇 **`Private`**（私有）
   - **不要**勾選 `Add a README file`、`.gitignore` 或 `license`（本資料夾都已經準備好了）
4. 點擊 **`Create repository`**。

---

## 三、步驟 2：將本資料夾上傳至私有專案庫

在本機開啟 **PowerShell**，切換到 `02_每日盤後大盤總結` 資料夾，依序執行下列指令（若為初次推送，記得先確認 `git status` 清單內**沒有 `.env` 或任何金鑰檔**）：

```powershell
# 1. 初始化 Git 倉庫並設定主分支為 main
git init
git branch -M main

# 2. 先盤點哪些檔案會被納入追蹤（確認不含 .env、*.lnk 或個人資料）
git status

# 3. 精準加入專案檔案（推薦使用 git status 複檢無誤後再 commit）
git add .gitignore .env.example .github/workflows/daily_market_summary.yml fetch_market_summary.py notifier.py server.py index.html requirements.txt README.md 每日盤後大盤總結小工具.bat 每日盤後大盤總結小工具_操作使用說明書.docx GitHub_Actions_雲端自動排程設定教學.md GitHub_Actions_雲端自動排程設定教學.docx data/.gitkeep

# 4. 建立首次提交
git commit -m "初始化每日盤後大盤總結與 GitHub Actions 雲端自動排程"

# 5. 綁定遠端私有庫並推送上雲
git remote add origin https://github.com/awen6688/tw-market-pulse.git
git push -u origin main
```

> **提示**：若 `git push` 要求登入，請使用 GitHub 網頁授權或您的個人存取權杖（PAT，**絕勿寫入檔案或貼進對話**）。

---

## 四、步驟 3：在 GitHub 網頁填入 6 組 Secrets 金鑰

上傳完成後，前往您的私有庫網頁 `https://github.com/awen6688/tw-market-pulse`：

1. 點擊上方分頁 **`Settings`**。
2. 左側選單找到 **`Security`** → **`Secrets and variables`** → **`Actions`**。
3. 在 **`Repository secrets`** 區塊，點擊綠色的 **`New repository secret`**。
4. 依序新增以下 **6 組 Secret**（名稱須**完全一致、區分大小寫**，值直接從本機上層 `.env` 複製貼上即可）：

| Secret 名稱 | 是否必填 | 說明與參考值 |
| :--- | :---: | :--- |
| `GEMINI_API_KEY` | 選填（強烈建議） | Google AI Studio 免費專案金鑰；留空會自動改用本地規則摘要 |
| `GEMINI_MODEL` | 選填 | 建議填入 `gemini-3.5-flash-lite`（留空時工作流亦預設使用此模型） |
| `TELEGRAM_BOT_TOKEN` | 建議 | Telegram Bot Token（與 `TELEGRAM_CHAT_ID` 成對設定） |
| `TELEGRAM_CHAT_ID` | 建議 | 您的 Telegram Chat ID |
| `LINE_CHANNEL_ACCESS_TOKEN` | 建議 | LINE Messaging API Channel Access Token（與 `LINE_USER_ID` 成對設定） |
| `LINE_USER_ID` | 建議 | 您的 LINE userId 或群組 groupId |

> **說明**：`NOTIFY_TEST_MODE=false` 已直接寫死於工作流 YAML 中（僅影響雲端正式推播，不影響本機設定），因此**不需要**另外建立該 Secret。

---

## 五、步驟 4：手動一鍵測試（`workflow_dispatch`）

設定完 6 組 Secrets 後，**不用等到隔天 15:30**，立刻可以手動實測一次：

1. 回到專案庫上方分頁，點擊 **`Actions`**。
2. 左側點選 **`每日盤後大盤總結自動推播`**。
3. 點擊右側 **`Run workflow`** → 保持 Branch 為 `main` → 再按綠色 **`Run workflow`**。
4. 等待約 30～60 秒出現綠色勾勾 **`✓`**，同時檢查手機 Telegram 與 LINE 是否已收到 AI 版盤後大盤總結！

---

## 六、實務小提醒

- **排程時間微調**：預設為週一至週五台灣時間 **15:30**（`cron: '30 7 * * 1-5'`）。台股收盤後三大法人與期交所（TAIFEX）有時會到 **16:00～17:00** 才全數公布；若發現 15:30 收到的法人或期貨欄位較晚，只要將 `.github/workflows/daily_market_summary.yml` 的 `cron` 改為 `'0 9 * * 1-5'`（台灣時間 **17:00**）再 push 即可。
- **國定假日休市行為**：`fetch_market_summary.py` 遇台股休市時會自動抓取最近一個已完成交易日；若遇連假仍收到前一交易日摘要屬正常現象。
- **GitHub 免費額度**：私有庫每月提供 **2,000 分鐘**免費執行時間，本工具每天僅跑約 1 分鐘（每月約 22 分鐘），消耗不到免費額度的 2%。
- **連線失敗排查**：若 Actions 執行出現紅叉 `✗`，點進該次執行紀錄的 **`抓取盤後公開數據並推播至手機`** 即可查看文字錯誤；所有 Secrets 在日誌中都會自動遮蔽為 `***`，不會外洩。
