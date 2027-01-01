@echo off
cd /d "%~dp0"
if errorlevel 1 (
    echo [錯誤] 無法切換至程式所在資料夾：%~dp0
    pause
    exit /b 1
)
chcp 65001 >nul
setlocal EnableExtensions

title TW Market Pulse - Daily Market Summary

echo ========================================================
echo   每日盤後大盤總結 (TW Market Pulse) 本機一鍵啟動
echo ========================================================
echo [工作目錄] %CD%
echo.

set "HAS_WARN=0"

REM 檢查核心程式檔是否存在（防止資料夾移位或只複製了批次檔）
if not exist "fetch_market_summary.py" (
    echo [錯誤] 在目前資料夾找不到 fetch_market_summary.py：%CD%
    echo        請確認本批次檔位於完整專案資料夾內，若從桌面啟動請使用「建立捷徑」。
    pause
    exit /b 1
)
if not exist "server.py" (
    echo [錯誤] 在目前資料夾找不到 server.py：%CD%
    echo        請確認本批次檔位於完整專案資料夾內，若從桌面啟動請使用「建立捷徑」。
    pause
    exit /b 1
)

REM 優先使用專案虛擬環境並轉成完整絕對路徑（支援本資料夾、上層與根目錄共用環境）
set "PY_CMD="
if exist ".venv\Scripts\python.exe" (
    for %%I in (".venv\Scripts\python.exe") do set "PY_CMD=%%~fI"
) else if exist "..\.venv\Scripts\python.exe" (
    for %%I in ("..\.venv\Scripts\python.exe") do set "PY_CMD=%%~fI"
) else if exist "..\..\.venv\Scripts\python.exe" (
    for %%I in ("..\..\.venv\Scripts\python.exe") do set "PY_CMD=%%~fI"
) else (
    set "PY_CMD=python"
)

REM 檢查 Python 是否可用
"%PY_CMD%" --version >nul 2>&1
if errorlevel 1 (
    echo [錯誤] 找不到可用的 Python（已檢查 .venv、..\.venv、..\..\.venv 與系統 PATH）。
    echo        請先安裝 Python 3.10 以上版本並加入 PATH，或確認共用虛擬環境存在。
    pause
    exit /b 1
)

REM 僅提醒 .env 狀態，不自動複製 .env.example，避免覆蓋上層讀書室共用設定（例如 NOTIFY_TEST_MODE=false）
if not exist ".env" if not exist "..\.env" if not exist "..\..\.env" (
    echo [提示] 尚未偵測到任何 .env 設定檔（將使用本地規則摘要與推播測試模式）。
    echo        若需啟用 AI 摘要或手機推播，請將 .env.example 複製為 .env 並填入設定。
    echo.
)

echo [步驟 1/3] 正在抓取最新交易日台股盤後公開數據並生成摘要...
"%PY_CMD%" "%CD%\fetch_market_summary.py"
if errorlevel 1 (
    set "HAS_WARN=1"
    echo.
    echo [警告] 本次數據抓取未完全成功（可能尚未收盤、網路異常或官方伺服器忙碌），
    echo        仍將繼續啟動本機看板以便檢視歷史交易日摘要。
    echo.
)

REM 依序從本資料夾或上層 .env 讀取自訂埠號（預設 8050）
set "APP_PORT=8050"
if exist ".env" (
    for /f "usebackq tokens=1,* delims==" %%A in (".env") do (
        if /I "%%A"=="SERVER_PORT" if not "%%B"=="" set "APP_PORT=%%B"
    )
) else if exist "..\.env" (
    for /f "usebackq tokens=1,* delims==" %%A in ("..\.env") do (
        if /I "%%A"=="SERVER_PORT" if not "%%B"=="" set "APP_PORT=%%B"
    )
) else if exist "..\..\.env" (
    for /f "usebackq tokens=1,* delims==" %%A in ("..\..\.env") do (
        if /I "%%A"=="SERVER_PORT" if not "%%B"=="" set "APP_PORT=%%B"
    )
)
if "%APP_PORT%"=="" set "APP_PORT=8050"

echo [步驟 2/3] 檢查本機伺服器狀態 (http://localhost:%APP_PORT%)...
call :CHECK_SERVER
if not errorlevel 1 (
    echo 本機伺服器已在背景執行中，無須重複啟動。
    goto :OPEN_BROWSER
)

echo 正在啟動本機伺服器視窗...
REM 先清零 errorlevel，再使用純 ASCII 視窗標題搭配 cmd /k（若啟動失敗會保留完整錯誤訊息）
cmd /c exit 0
start "TW Market Pulse Server" /MIN cmd /k ""%PY_CMD%" "%CD%\server.py""

REM 輪詢等待伺服器就緒（最多 10 秒）
set /a WAIT_TRY=0
:WAIT_SERVER_LOOP
set /a WAIT_TRY+=1
timeout /t 1 /nobreak >nul
call :CHECK_SERVER
if not errorlevel 1 (
    echo 本機伺服器已就緒（耗時約 %WAIT_TRY% 秒）。
    goto :OPEN_BROWSER
)
if %WAIT_TRY% LSS 10 goto :WAIT_SERVER_LOOP

echo.
echo [錯誤] 本機伺服器啟動逾時（超過 10 秒仍無法連線 http://127.0.0.1:%APP_PORT%/api/health）。
echo        請切到最小化的「TW Market Pulse Server」視窗檢視錯誤訊息，或確認埠號 %APP_PORT% 未被其他程式占用。
pause
exit /b 1

:OPEN_BROWSER
echo [步驟 3/3] 正在於預設瀏覽器開啟每日盤後看板...
cmd /c exit 0
if /I not "%TW_MARKET_NO_BROWSER%"=="1" (
    start "" "http://localhost:%APP_PORT%"
)

echo.
echo [完成] 已就緒！看板網址：http://localhost:%APP_PORT%
echo        若需停止伺服器，關閉最小化的「TW Market Pulse Server」視窗即可。
if "%HAS_WARN%"=="1" (
    echo [提醒] 本次執行過程中曾出現警告，請檢視上方訊息後按任意鍵關閉本視窗。
    pause
) else (
    timeout /t 3 /nobreak >nul
)
endlocal
exit /b 0

:CHECK_SERVER
powershell -NoProfile -Command "try { $r = Invoke-WebRequest -Uri 'http://127.0.0.1:%APP_PORT%/api/health' -TimeoutSec 2 -UseBasicParsing; if ($r.StatusCode -eq 200) { exit 0 } else { exit 1 } } catch { exit 1 }" >nul 2>&1
exit /b %errorlevel%
