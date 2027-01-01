"""
每日盤後大盤總結 — 本機輕量伺服器 (server.py)
==============================================

功能：
1. 僅綁定 127.0.0.1（本機專用，預設埠號 8050），絕不對外暴露。
2. 提供靜態前端網頁 `index.html` 與公開盤後 JSON API：
   - GET  /api/dates                 取得歷史可用交易日清單
   - GET  /api/summary?date=YYYY-MM-DD 取得指定交易日（或 latest）完整盤後資料
   - POST /api/refresh               觸發重新抓取最新盤後數據
   - POST /api/notify                排版並推播指定日期摘要至 LINE / Telegram（支援測試模式）
3. 嚴格檔案存取白名單：禁止透過 HTTP 讀取 `.env`、`.py`、`.bat` 等非公開檔案。
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from dotenv import load_dotenv

import notifier

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

WEEKDAY_MAP = {0: "一", 1: "二", 2: "三", 3: "四", 4: "五", 5: "六", 6: "日"}


def _list_available_dates() -> list[dict[str, str]]:
    """掃描 data/YYYY-MM-DD.json 並依日期由新到舊排序。"""
    if not DATA_DIR.exists():
        return []
    entries: list[dict[str, str]] = []
    for path in DATA_DIR.glob("????-??-??.json"):
        date_str = path.stem
        if not DATE_RE.match(date_str):
            continue
        weekday = ""
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            weekday = str(data.get("weekday", "")).strip()
        except Exception:
            pass
        if not weekday:
            try:
                from datetime import datetime

                dt = datetime.strptime(date_str, "%Y-%m-%d")
                weekday = WEEKDAY_MAP[dt.weekday()]
            except Exception:
                weekday = ""
        label = f"{date_str} ({weekday}) 收盤" if weekday else f"{date_str} 收盤"
        entries.append({"date": date_str, "weekday": weekday, "label": label})
    entries.sort(key=lambda item: item["date"], reverse=True)
    return entries


def _load_summary(date_str: str | None) -> tuple[dict[str, Any] | None, str | None]:
    dates = _list_available_dates()
    if not dates:
        return None, None
    target_date = date_str if (date_str and DATE_RE.match(date_str)) else dates[0]["date"]
    path = DATA_DIR / f"{target_date}.json"
    if not path.exists():
        return None, target_date
    try:
        return json.loads(path.read_text(encoding="utf-8")), target_date
    except Exception:
        return None, target_date


class MarketSummaryHandler(BaseHTTPRequestHandler):
    """處理每日盤後看板的靜態資源與 REST API 請求。"""

    server_version = "TWMarketPulseLocal/1.0"

    def log_message(self, format: str, *args: Any) -> None:
        sys.stdout.write(f"[Server] {self.address_string()} - {format % args}\n")

    def _send_json(self, status: int, payload: dict[str, Any]) -> None:
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _send_file(self, path: Path, content_type: str) -> None:
        raw = path.read_bytes()
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", content_type)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _read_json_body(self) -> dict[str, Any]:
        length_raw = self.headers.get("Content-Length", "0")
        try:
            length = int(length_raw)
        except ValueError:
            length = 0
        if length <= 0 or length > 1024 * 64:
            return {}
        body = self.rfile.read(length).decode("utf-8", errors="replace")
        try:
            data = json.loads(body)
            return data if isinstance(data, dict) else {}
        except json.JSONDecodeError:
            return {}

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        route = parsed.path
        qs = parse_qs(parsed.query)

        if route in {"/", "/index.html"}:
            index_path = BASE_DIR / "index.html"
            if index_path.exists():
                self._send_file(index_path, "text/html; charset=utf-8")
                return
            self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "找不到 index.html"})
            return

        # PWA 靜態白名單資源（嚴禁開放任意檔案讀取）
        pwa_files = {
            "/manifest.json": ("manifest.json", "application/manifest+json; charset=utf-8"),
            "/sw.js": ("sw.js", "application/javascript; charset=utf-8"),
            "/icon-192.png": ("icon-192.png", "image/png"),
            "/icon-512.png": ("icon-512.png", "image/png"),
        }
        if route in pwa_files:
            filename, mime_type = pwa_files[route]
            asset_path = BASE_DIR / filename
            if asset_path.exists() and asset_path.is_file():
                self._send_file(asset_path, mime_type)
                return
            self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": f"找不到 {filename}"})
            return

        if route == "/api/health":
            self._send_json(HTTPStatus.OK, {"ok": True, "service": "daily-market-summary"})
            return

        if route == "/api/dates":
            dates = _list_available_dates()
            self._send_json(
                HTTPStatus.OK,
                {
                    "ok": True,
                    "dates": dates,
                    "latest": dates[0]["date"] if dates else None,
                },
            )
            return

        if route in {"/api/summary", "/api/summary/latest"}:
            req_date = None if route.endswith("/latest") else (qs.get("date", [None])[0])
            if req_date and not DATE_RE.match(req_date):
                self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "日期格式錯誤，請使用 YYYY-MM-DD"})
                return
            data, resolved_date = _load_summary(req_date)
            if data is None:
                self._send_json(
                    HTTPStatus.NOT_FOUND,
                    {
                        "ok": False,
                        "error": f"尚未有 {resolved_date or '任何交易日'} 的盤後資料",
                    },
                )
                return
            self._send_json(HTTPStatus.OK, {"ok": True, "date": resolved_date, "data": data})
            return

        # 明確放行 8 檔核心指數近 10 年歷史日線靜態檔（與 GitHub Pages 雙模式共用）
        if route == "/data/indices_history.json":
            target = (DATA_DIR / "indices_history.json").resolve()
            if target.exists() and target.is_file():
                self._send_file(target, "application/json; charset=utf-8")
                return
            self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "尚未產出 indices_history.json，請先執行 fetch_market_summary.py"})
            return

        # 僅允許讀取 data/ 下的純 JSON 檔案，嚴禁存取 .env、.py、.bat 或上層目錄
        if route.startswith("/data/") and route.endswith(".json"):
            filename = route.removeprefix("/data/")
            if "/" in filename or "\\" in filename or ".." in filename:
                self._send_json(HTTPStatus.FORBIDDEN, {"ok": False, "error": "禁止存取路徑"})
                return
            target = (DATA_DIR / filename).resolve()
            try:
                target.relative_to(DATA_DIR.resolve())
            except ValueError:
                self._send_json(HTTPStatus.FORBIDDEN, {"ok": False, "error": "禁止存取路徑"})
                return
            if target.exists() and target.is_file():
                self._send_file(target, "application/json; charset=utf-8")
                return
            self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "找不到資料檔"})
            return

        if route == "/favicon.ico":
            self.send_response(HTTPStatus.NO_CONTENT)
            self.end_headers()
            return

        self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "找不到請求資源"})

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        route = parsed.path

        if route == "/api/notify":
            body = self._read_json_body()
            req_date = body.get("date")
            if req_date and (not isinstance(req_date, str) or not DATE_RE.match(req_date)):
                self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "日期格式錯誤"})
                return
            data, _ = _load_summary(req_date)
            if data is None:
                self._send_json(
                    HTTPStatus.NOT_FOUND,
                    {"ok": False, "error": "找不到可推播的盤後資料，請先執行數據更新。"},
                )
                return
            force_test = body.get("test_mode")
            force_test_bool = force_test if isinstance(force_test, bool) else None
            result = notifier.dispatch_summary_notification(data, force_test_mode=force_test_bool)
            status = HTTPStatus.OK if result.get("ok") else HTTPStatus.BAD_GATEWAY
            self._send_json(status, result)
            return

        if route == "/api/refresh":
            body = self._read_json_body()
            req_date = body.get("date")
            cmd = [sys.executable, str(BASE_DIR / "fetch_market_summary.py")]
            if isinstance(req_date, str) and DATE_RE.match(req_date):
                cmd.extend(["--date", req_date])
            try:
                proc = subprocess.run(
                    cmd,
                    cwd=str(BASE_DIR),
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=180,
                )
                ok = proc.returncode == 0
                dates = _list_available_dates()
                self._send_json(
                    HTTPStatus.OK if ok else HTTPStatus.INTERNAL_SERVER_ERROR,
                    {
                        "ok": ok,
                        "latest": dates[0]["date"] if dates else None,
                        "stdout": (proc.stdout or "")[-1500:],
                        "stderr": (proc.stderr or "")[-1500:],
                    },
                )
            except subprocess.TimeoutExpired:
                self._send_json(HTTPStatus.GATEWAY_TIMEOUT, {"ok": False, "error": "抓取盤後數據逾時（超過 180 秒）"})
            except Exception as exc:
                self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"ok": False, "error": f"啟動抓取腳本失敗：{exc}"})
            return

        self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "找不到請求端點"})


def main() -> int:
    for candidate in (
        BASE_DIR / ".env",
        BASE_DIR.parent / ".env",
        BASE_DIR.parent.parent / ".env",
    ):
        if candidate.exists():
            load_dotenv(candidate, override=False)

    host = "127.0.0.1"
    try:
        port = int(os.getenv("SERVER_PORT", "8050"))
    except ValueError:
        port = 8050

    DATA_DIR.mkdir(parents=True, exist_ok=True)
    try:
        server = ThreadingHTTPServer((host, port), MarketSummaryHandler)
    except OSError as exc:
        if getattr(exc, "winerror", None) == 10048 or exc.errno in (48, 98, 10048):
            print(f"[提示] 連接埠 {port} 已被本機程序占用，若為既有的盤後看板伺服器可直接使用 http://localhost:{port}。")
            return 0
        print(f"[錯誤] 無法綁定 {host}:{port}：{exc}")
        return 1
    print(f"每日盤後大盤總結本機伺服器已啟動：http://localhost:{port}")
    print("僅限本機瀏覽，按 Ctrl+C 可停止伺服器。")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n伺服器已正常關閉。")
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
