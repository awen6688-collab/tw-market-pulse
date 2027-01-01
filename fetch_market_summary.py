"""
每日盤後大盤總結 — 自動化公開數據抓取與 AI 摘要生成腳本 (fetch_market_summary.py)
================================================================================

資料來源（100% 公開市場統計，嚴禁接入任何個人庫存、帳戶損益或下單功能）：
- TWSE 臺灣證券交易所：FMTQIK、MI_5MINS_HIST、MI_INDEX (IND/MS)、BFI82U
- TPEx 證券櫃買中心：afterTrading/otc、afterTrading/highlight、dailyQuotes（附 OpenAPI 備援）
- TAIFEX 臺灣期貨交易所：futContractsDateDown、futDailyMarketReportDown、PutCallRatio、DailyMarketReportOpt、三大法人選擇權明細（附 OpenAPI 與 FinMind 備援）
- 國際股市與總經指標：Yahoo Finance 公開圖表介面（附 yfinance 單檔備援）
- AI 摘要：Google Gemini API（google-genai SDK），讀取環境變數 GEMINI_API_KEY

使用方式：
  python fetch_market_summary.py                   # 抓取最新已完成交易日並生成摘要
  python fetch_market_summary.py --date 2026-12-31 # 指定日期（遇休市自動往回找最近交易日）
  python fetch_market_summary.py --skip-ai         # 僅抓取數據，跳過 Gemini API 呼叫
  python fetch_market_summary.py --backfill 3      # 補抓最近 3 個交易日
"""

from __future__ import annotations

import argparse
import csv
import io
import json
import os
import re
import sys
import tempfile
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import requests
from dotenv import load_dotenv
from pydantic import BaseModel, Field

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"
INST_CACHE_PATH = DATA_DIR / "_inst_history.json"
VIX_CACHE_PATH = DATA_DIR / "_vix_history.json"
INDICES_HISTORY_PATH = DATA_DIR / "indices_history.json"
TAIPEI_TZ = timezone(timedelta(hours=8))
WEEKDAY_MAP = {0: "一", 1: "二", 2: "三", 3: "四", 4: "五", 5: "六", 6: "日"}

DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/130.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json, text/csv, */*;q=0.8",
    "Accept-Language": "zh-TW,zh;q=0.9,en;q=0.5",
}


class MarketSummaryAIResponse(BaseModel):
    takeaways: list[str] = Field(
        description="3 點精簡的盤後核心摘要（繁體中文台灣用語，每點 25~55 字，嚴格依據數據不編造）",
        min_length=3,
        max_length=3,
    )
    watchlist: list[str] = Field(
        description="3 點次一交易日觀察重點（繁體中文台灣用語，每點 25~55 字，僅作客觀指標追蹤，不含個股買賣建議）",
        min_length=3,
        max_length=3,
    )
    top_sectors_note: str = Field(
        description="1 句話摘要強勢領漲類股資金動向（繁體中文，20~45 字）"
    )
    bottom_sectors_note: str = Field(
        description="1 句話摘要弱勢整理類股結構（繁體中文，20~45 字）"
    )


def _load_env() -> None:
    """依序從本資料夾及上層目錄載入 `.env`（相對路徑，優先權由近至遠，不覆蓋既有環境變數）。"""
    for candidate in (
        BASE_DIR / ".env",
        BASE_DIR.parent / ".env",
        BASE_DIR.parent.parent / ".env",
    ):
        if candidate.exists():
            load_dotenv(candidate, override=False)


def _atomic_write_json(path: Path, payload: dict[str, Any], compact: bool = False) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as fh:
            if compact:
                json.dump(payload, fh, ensure_ascii=False, separators=(",", ":"))
            else:
                json.dump(payload, fh, ensure_ascii=False, indent=2)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, path)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except Exception:
            pass
        raise


def _parse_float(raw: Any) -> float | None:
    if raw is None:
        return None
    s = str(raw).strip().replace(",", "").replace("%", "").replace("+", "")
    if s in {"", "--", "---", "N/A", "null", "None", "X", "x"}:
        return None
    # 移除括號內文字，例如 "642(24)"
    s = re.sub(r"\(.*?\)", "", s).strip()
    try:
        return float(s)
    except ValueError:
        return None


def _parse_int(raw: Any) -> int | None:
    val = _parse_float(raw)
    if val is None:
        return None
    return int(round(val))


def _roc_to_iso(roc_str: str) -> str | None:
    """將 '115/12/31' 或 '1151231' 轉為 '2026-12-31'。"""
    s = str(roc_str).strip().replace("-", "/")
    if "/" in s:
        parts = s.split("/")
        if len(parts) != 3:
            return None
        try:
            year = int(parts[0])
            if year < 1911:
                year += 1911
            return f"{year:04d}-{int(parts[1]):02d}-{int(parts[2]):02d}"
        except ValueError:
            return None
    if len(s) == 8 and s.isdigit():
        return f"{s[0:4]}-{s[4:6]}-{s[6:8]}"
    if len(s) == 7 and s.isdigit():
        return f"{int(s[0:3]) + 1911:04d}-{s[3:5]}-{s[5:7]}"
    return None


def _iso_to_roc_slash(dt: date) -> str:
    return f"{dt.year - 1911}/{dt.month:02d}/{dt.day:02d}"


def _parse_count_and_limit(raw: str) -> tuple[int, int]:
    """解析 TWSE 漲跌證券數欄位，如 '642(24)' -> (642, 24)。"""
    s = str(raw).strip().replace(",", "")
    m = re.match(r"^(\d+)(?:\((\d+)\))?", s)
    if not m:
        return 0, 0
    return int(m.group(1)), int(m.group(2) or 0)


def _create_session() -> requests.Session:
    session = requests.Session()
    session.headers.update(DEFAULT_HEADERS)
    return session


def _http_get_json(
    session: requests.Session,
    url: str,
    params: dict[str, Any] | None = None,
    timeout: int = 20,
    retries: int = 2,
) -> Any:
    last_exc: Exception | None = None
    for attempt in range(retries + 1):
        try:
            # 明確指定 Accept: application/json，避免 TAIFEX OpenAPI 因含 text/csv 而改回 CSV
            resp = session.get(
                url,
                params=params,
                headers={"Accept": "application/json"},
                timeout=timeout,
            )
            resp.raise_for_status()
            return resp.json()
        except Exception as exc:
            last_exc = exc
            if attempt < retries:
                time.sleep(0.8 * (attempt + 1))
    raise RuntimeError(f"GET JSON 失敗：{url} ({last_exc})")


def _decode_csv_bytes(content: bytes) -> str:
    for enc in ("utf-8-sig", "cp950", "big5", "utf-8"):
        try:
            return content.decode(enc)
        except UnicodeDecodeError:
            continue
    return content.decode("utf-8", errors="replace")


def _extract_sign(raw_sign: str) -> float:
    """安全解析 TWSE 漲跌符號欄（可能包含 HTML 標籤與 CSS 屬性），避免誤判連字號。"""
    s = str(raw_sign or "")
    visible = re.sub(r"<[^>]+>", "", s).strip()
    if visible in {"-", "－", "−"} or visible.startswith("-"):
        return -1.0
    if visible in {"+", "＋"} or visible.startswith("+"):
        return 1.0
    low = s.lower()
    if "color:green" in low or "color: green" in low or "arrow_drop_down" in low:
        return -1.0
    if "color:red" in low or "color: red" in low or "arrow_drop_up" in low:
        return 1.0
    return 0.0


def _month_starts_back(end_dt: date, months: int = 3) -> list[date]:
    result: list[date] = []
    y, m = end_dt.year, end_dt.month
    for _ in range(months):
        result.append(date(y, m, 1))
        m -= 1
        if m == 0:
            m = 12
            y -= 1
    result.reverse()
    return result


# ==============================================================================
# 1. TWSE 臺灣證券交易所抓取模組
# ==============================================================================

def fetch_twse_fmtqik_history(session: requests.Session, end_dt: date) -> list[dict[str, Any]]:
    """抓取近 3 個月的 TWSE 每日市場成交資訊（用於確定交易日清單與計算 20 日均量）。"""
    rows_by_date: dict[str, dict[str, Any]] = {}
    for ms in _month_starts_back(end_dt, months=3):
        url = "https://www.twse.com.tw/rwd/zh/afterTrading/FMTQIK"
        try:
            data = _http_get_json(session, url, {"date": ms.strftime("%Y%m%d"), "response": "json"})
        except Exception as exc:
            print(f"[警告] 無法取得 TWSE FMTQIK ({ms:%Y-%m})：{exc}")
            continue
        if data.get("stat") != "OK":
            continue
        for item in data.get("data", []):
            if len(item) < 6:
                continue
            iso_date = _roc_to_iso(item[0])
            if not iso_date or iso_date > end_dt.strftime("%Y-%m-%d"):
                continue
            turnover_raw = _parse_float(item[2])
            close_val = _parse_float(item[4])
            change_val = _parse_float(item[5])
            if turnover_raw is None or close_val is None:
                continue
            rows_by_date[iso_date] = {
                "date": iso_date,
                "turnover_billion": round(turnover_raw / 1e8, 2),
                "close": round(close_val, 2),
                "change": round(change_val or 0.0, 2),
            }
        time.sleep(0.25)
    return sorted(rows_by_date.values(), key=lambda r: r["date"])


def fetch_twse_taiex_range(session: requests.Session, target_date: str) -> dict[str, float | None]:
    """從 TWSE MI_5MINS_HIST 取得加權指數當日開高低收。"""
    dt = datetime.strptime(target_date, "%Y-%m-%d").date()
    url = "https://www.twse.com.tw/rwd/zh/TAIEX/MI_5MINS_HIST"
    try:
        data = _http_get_json(session, url, {"date": dt.strftime("%Y%m01"), "response": "json"})
        if data.get("stat") == "OK":
            for row in data.get("data", []):
                if _roc_to_iso(row[0]) == target_date:
                    return {
                        "open": _parse_float(row[1]),
                        "high": _parse_float(row[2]),
                        "low": _parse_float(row[3]),
                        "close": _parse_float(row[4]),
                    }
    except Exception as exc:
        print(f"[警告] 無法取得 TWSE MI_5MINS_HIST ({target_date})：{exc}")
    return {"open": None, "high": None, "low": None, "close": None}


def _find_table(data: dict[str, Any], keyword: str) -> dict[str, Any] | None:
    for table in data.get("tables", []):
        title = str(table.get("title", ""))
        if keyword in title:
            return table
    return None


def _filter_and_rank_sectors(indices: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """從 TWSE 價格指數清單篩選出產業類股指數，回傳漲幅前 4 名與後 4 名。"""
    exclude_keywords = (
        "發行量",
        "未含",
        "臺灣50",
        "台灣50",
        "中型100",
        "寶島",
        "高股息",
        "公司治理",
        "報酬指數",
        "臺指",
        "電子工業類",
        "工業類指數",
    )
    filtered: list[dict[str, Any]] = []
    seen_names: set[str] = set()
    for item in indices:
        raw_name = item["name"]
        if not raw_name.endswith("類指數"):
            continue
        if any(k in raw_name for k in exclude_keywords):
            continue
        clean_name = raw_name.removesuffix("類指數").strip()
        if not clean_name or clean_name in seen_names:
            continue
        # 避免與大類重複，例如若已有「半導體」「電腦及週邊設備」等，保留完整產業別
        if clean_name == "電子" and len(indices) > 20:
            continue
        seen_names.add(clean_name)
        filtered.append(
            {
                "name": clean_name,
                "full_name": raw_name,
                "close": item["close"],
                "change_pct": round(item["change_pct"], 2),
            }
        )

    filtered.sort(key=lambda x: x["change_pct"], reverse=True)
    if len(filtered) >= 8:
        return filtered[:4], sorted(filtered[-4:], key=lambda x: x["change_pct"])
    half = len(filtered) // 2
    return filtered[:half], sorted(filtered[half:], key=lambda x: x["change_pct"])


def fetch_twse_mi_index(session: requests.Session, target_date: str) -> dict[str, Any]:
    """從 TWSE MI_INDEX 抓取類股指數、上市漲跌家數（含漲跌停）與電子類成交比重。"""
    ymd = target_date.replace("-", "")
    url = "https://www.twse.com.tw/rwd/zh/afterTrading/MI_INDEX"
    result: dict[str, Any] = {
        "taiex_from_index": None,
        "sectors_top": [],
        "sectors_bottom": [],
        "breadth": {"up": 0, "limit_up": 0, "down": 0, "limit_down": 0, "flat": 0, "valid": False},
        "electronics_ratio_pct": None,
    }

    # 1. 類股價格指數 (IND)
    try:
        ind_data = _http_get_json(session, url, {"date": ymd, "type": "IND", "response": "json"})
        if ind_data.get("stat") == "OK":
            price_table = _find_table(ind_data, "價格指數(臺灣證券交易所)")
            if not price_table:
                price_table = _find_table(ind_data, "價格指數")
            parsed_indices: list[dict[str, Any]] = []
            if price_table:
                for row in price_table.get("data", []):
                    if len(row) < 5:
                        continue
                    name = str(row[0]).strip()
                    close_val = _parse_float(row[1])
                    sign = _extract_sign(str(row[2]))
                    chg_pts = _parse_float(row[3])
                    chg_pct = _parse_float(row[4])
                    if close_val is None or chg_pct is None:
                        continue
                    signed_pts = (chg_pts or 0.0) * (sign if sign != 0 else 1.0)
                    signed_pct = abs(chg_pct) * sign if sign != 0 else chg_pct
                    if name == "發行量加權股價指數":
                        result["taiex_from_index"] = {
                            "close": round(close_val, 2),
                            "change": round(signed_pts, 2),
                            "change_pct": round(signed_pct, 2),
                        }
                    parsed_indices.append(
                        {"name": name, "close": round(close_val, 2), "change_pct": round(signed_pct, 2)}
                    )
            top, bottom = _filter_and_rank_sectors(parsed_indices)
            result["sectors_top"] = top
            result["sectors_bottom"] = bottom
    except Exception as exc:
        print(f"[警告] 無法取得 TWSE MI_INDEX (IND) ({target_date})：{exc}")

    time.sleep(0.25)

    # 2. 大盤統計資訊與漲跌證券數合計 (MS)
    stock_total_amt: float | None = None
    all_total_amt: float | None = None
    try:
        ms_data = _http_get_json(session, url, {"date": ymd, "type": "MS", "response": "json"})
        if ms_data.get("stat") == "OK":
            breadth_table = _find_table(ms_data, "漲跌證券數合計")
            if breadth_table:
                fields = [str(f) for f in breadth_table.get("fields", [])]
                # 優先取「股票」欄；若無則取「整體市場」欄
                col_idx = 2
                for i, f in enumerate(fields):
                    if "股票" in f:
                        col_idx = i
                        break
                up = limit_up = down = limit_down = flat = 0
                for row in breadth_table.get("data", []):
                    if len(row) <= col_idx:
                        continue
                    label = str(row[0]).strip()
                    cnt, lim = _parse_count_and_limit(row[col_idx])
                    if "上漲" in label:
                        up, limit_up = cnt, lim
                    elif "下跌" in label:
                        down, limit_down = cnt, lim
                    elif "持平" in label:
                        flat = cnt
                if up + down + flat > 0:
                    result["breadth"] = {
                        "up": up,
                        "limit_up": limit_up,
                        "down": down,
                        "limit_down": limit_down,
                        "flat": flat,
                        "valid": True,
                    }

            # 提取大盤統計資訊中的股票合計成交金額（作為電子類成交比重分母）
            stats_table = _find_table(ms_data, "大盤統計資訊")
            stock_total_amt = None
            all_total_amt = None
            elec_amt_ms = None
            if stats_table:
                for row in stats_table.get("data", []):
                    if len(row) < 2:
                        continue
                    label = str(row[0]).strip()
                    amt = _parse_float(row[1])
                    if amt is None or amt <= 0:
                        continue
                    if "證券合計" in label:
                        stock_total_amt = amt
                    elif "1.一般股票" in label and stock_total_amt is None:
                        stock_total_amt = amt
                    elif "總計" in label:
                        all_total_amt = amt
                    elif "電子工業" in label:
                        elec_amt_ms = amt
                denom_ms = stock_total_amt or all_total_amt
                if denom_ms and elec_amt_ms and denom_ms > 0:
                    result["electronics_ratio_pct"] = round(elec_amt_ms / denom_ms * 100, 1)
    except Exception as exc:
        print(f"[警告] 無法取得 TWSE MI_INDEX (MS) ({target_date})：{exc}")

    # 3. 透過 BFIAMU 取得「電子類指數」成交金額比重（優先採用 MI_INDEX 證券合計為分母，避免重複加總子類）
    try:
        bf_data = _http_get_json(
            session,
            "https://www.twse.com.tw/rwd/zh/afterTrading/BFIAMU",
            {"date": ymd, "response": "json"},
        )
        if bf_data.get("stat") == "OK":
            sub_excluded = {
                "半導體類指數",
                "電腦及週邊設備類指數",
                "光電類指數",
                "通信網路類指數",
                "電子零組件類指數",
                "電子通路類指數",
                "資訊服務類指數",
                "其他電子類指數",
                "化學類指數",
                "生技醫療類指數",
            }
            top_sum_amt = 0.0
            reported_total_amt = None
            elec_amt = None
            for row in bf_data.get("data", []):
                if len(row) < 3:
                    continue
                name = str(row[0]).strip()
                amt = _parse_float(row[2])
                if amt is None or amt <= 0:
                    continue
                if name in {"總計", "發行量加權股價指數"}:
                    reported_total_amt = amt
                    continue
                if name in {"電子類指數", "電子工業類指數"}:
                    elec_amt = amt
                elif "電子工業" in name and elec_amt is None:
                    elec_amt = amt
                if name.endswith("類指數") and name not in sub_excluded and "未含" not in name:
                    top_sum_amt += amt
            denom = stock_total_amt or reported_total_amt or all_total_amt or top_sum_amt
            if denom and denom > 0 and elec_amt and elec_amt <= denom:
                result["electronics_ratio_pct"] = round(elec_amt / denom * 100, 1)
    except Exception as exc:
        print(f"[提示] TWSE BFIAMU 成交比重未取得 ({target_date})：{exc}")

    return result


def _load_inst_cache() -> dict[str, dict[str, float]]:
    if not INST_CACHE_PATH.exists():
        return {}
    try:
        raw = json.loads(INST_CACHE_PATH.read_text(encoding="utf-8"))
        return raw if isinstance(raw, dict) else {}
    except Exception:
        return {}


def _save_inst_cache(cache: dict[str, dict[str, float]]) -> None:
    # 僅保留最近 60 個交易日快取，保持輕量
    trimmed_keys = sorted(cache.keys())[-60:]
    trimmed = {k: cache[k] for k in trimmed_keys}
    _atomic_write_json(INST_CACHE_PATH, trimmed)


def fetch_twse_bfi82u_day(session: requests.Session, iso_date: str) -> dict[str, float] | None:
    """抓取單日 TWSE 三大法人買賣金額統計（單位：億）。"""
    ymd = iso_date.replace("-", "")
    url = "https://www.twse.com.tw/rwd/zh/fund/BFI82U"
    try:
        data = _http_get_json(session, url, {"dayDate": ymd, "type": "day", "response": "json"})
    except Exception as exc:
        print(f"[警告] 無法取得 TWSE BFI82U ({iso_date})：{exc}")
        return None
    if data.get("stat") != "OK" or not data.get("data"):
        return None

    foreign = 0.0
    trust = 0.0
    dealer = 0.0
    total = None
    for row in data["data"]:
        if len(row) < 4:
            continue
        name = str(row[0]).strip()
        diff = _parse_float(row[3])
        if diff is None:
            continue
        val_b = diff / 1e8
        if "外資" in name:
            foreign += val_b
        elif "投信" in name:
            trust += val_b
        elif "自營商" in name:
            dealer += val_b
        elif name == "合計":
            total = val_b
    if total is None:
        total = foreign + trust + dealer
    return {
        "foreign": round(foreign, 2),
        "trust": round(trust, 2),
        "dealer": round(dealer, 2),
        "total": round(total, 2),
    }


def _compute_streak_label(series_oldest_to_newest: list[float]) -> str:
    """計算連續買賣超天數標籤，如 '連 3 買'、'轉賣'、'連 2 賣'。"""
    if not series_oldest_to_newest:
        return "無資料"
    latest = series_oldest_to_newest[-1]
    if abs(latest) < 0.005:
        return "持平"
    is_buy = latest > 0
    count = 0
    for val in reversed(series_oldest_to_newest):
        if is_buy and val > 0:
            count += 1
        elif (not is_buy) and val < 0:
            count += 1
        else:
            break
    if count == 1 and len(series_oldest_to_newest) >= 2:
        prev = series_oldest_to_newest[-2]
        if (is_buy and prev < 0) or ((not is_buy) and prev > 0):
            return "轉買" if is_buy else "轉賣"
    return f"連 {count} 買" if is_buy else f"連 {count} 賣"


def build_institutional_flows(
    session: requests.Session, trading_dates: list[str], target_date: str
) -> dict[str, Any]:
    """建構目標日三大法人買賣超、近 5 日累計與連續買賣天數。"""
    cache = _load_inst_cache()
    idx = trading_dates.index(target_date) if target_date in trading_dates else len(trading_dates) - 1
    window_dates = trading_dates[max(0, idx - 11) : idx + 1]

    updated = False
    for d in window_dates:
        if d not in cache:
            day_data = fetch_twse_bfi82u_day(session, d)
            if day_data:
                cache[d] = day_data
                updated = True
            time.sleep(0.25)
    if updated:
        _save_inst_cache(cache)

    valid_dates = [d for d in window_dates if d in cache]
    if target_date not in cache:
        return {
            "total_billion": None,
            "items": [
                {"key": "foreign", "name": "外資及陸資", "today_billion": None, "five_day_billion": None, "streak": "N/A"},
                {"key": "trust", "name": "投信", "today_billion": None, "five_day_billion": None, "streak": "N/A"},
                {"key": "dealer", "name": "自營商 (合計)", "today_billion": None, "five_day_billion": None, "streak": "N/A"},
            ],
        }

    last_5 = valid_dates[-5:]
    today = cache[target_date]
    items: list[dict[str, Any]] = []
    for key, label in (("foreign", "外資及陸資"), ("trust", "投信"), ("dealer", "自營商 (合計)")):
        five_sum = round(sum(cache[d][key] for d in last_5), 2)
        streak_series = [cache[d][key] for d in valid_dates]
        items.append(
            {
                "key": key,
                "name": label,
                "today_billion": round(today[key], 2),
                "five_day_billion": five_sum,
                "streak": _compute_streak_label(streak_series),
            }
        )
    return {
        "total_billion": round(today["total"], 2),
        "five_day_days": len(last_5),
        "items": items,
    }


# ==============================================================================
# 2. TPEx 櫃買中心抓取模組
# ==============================================================================

def fetch_tpex_summary(session: requests.Session, target_date: str, is_latest: bool) -> dict[str, Any]:
    """抓取櫃買指數（收盤、漲跌、高低區間）、成交金額（億）與上櫃漲跌家數。"""
    dt = datetime.strptime(target_date, "%Y-%m-%d").date()
    slash_date = dt.strftime("%Y/%m/%d")
    roc_slash = _iso_to_roc_slash(dt)

    out: dict[str, Any] = {
        "close": None,
        "change": None,
        "change_pct": None,
        "high": None,
        "low": None,
        "turnover_billion": None,
        "breadth": {"up": 0, "limit_up": 0, "down": 0, "limit_down": 0, "flat": 0, "valid": False},
    }

    # 來源 A1：新版 www.tpex.org.tw/www/zh-tw/afterTrading/otc
    try:
        data = _http_get_json(
            session,
            "https://www.tpex.org.tw/www/zh-tw/afterTrading/otc",
            {"date": slash_date, "response": "json"},
        )
        tables = data.get("tables", [])
        if tables:
            first_rows = tables[0].get("data", [])
            if first_rows:
                # 常見欄位：[日期, 開盤, 最高, 最低, 收盤, 漲跌, ...]
                for row in first_rows:
                    if len(row) >= 6:
                        row_date = _roc_to_iso(str(row[0]))
                        if row_date == target_date or len(first_rows) == 1:
                            out["high"] = _parse_float(row[2])
                            out["low"] = _parse_float(row[3])
                            out["close"] = _parse_float(row[4])
                            out["change"] = _parse_float(row[5])
                            break
    except Exception as exc:
        print(f"[提示] TPEx afterTrading/otc 未回傳資料 ({target_date})：{exc}")

    # 來源 A2：新版 www.tpex.org.tw/www/zh-tw/indexInfo/inx（補齊指數高低收與漲跌點數）
    if out["close"] is None or out["change"] is None:
        try:
            data = _http_get_json(
                session,
                "https://www.tpex.org.tw/www/zh-tw/indexInfo/inx",
                {"date": slash_date, "response": "json"},
            )
            for table in data.get("tables", []):
                t_rows = table.get("data", [])
                prev_close_val: float | None = None
                for row in t_rows:
                    if len(row) < 5:
                        continue
                    raw_d = str(row[0]).strip().replace("-", "/")
                    # 相容西元 YYYY/MM/DD 與民國 YYY/MM/DD
                    is_match = raw_d == slash_date or _roc_to_iso(raw_d) == target_date
                    nums = [_parse_float(c) for c in row[1:]]
                    # 欄位：[日期, 開市, 最高, 最低, 收市, 漲/跌]
                    if is_match:
                        if out["high"] is None and len(nums) >= 2 and nums[1] is not None:
                            out["high"] = nums[1]
                        if out["low"] is None and len(nums) >= 3 and nums[2] is not None:
                            out["low"] = nums[2]
                        if out["close"] is None and len(nums) >= 4 and nums[3] is not None:
                            out["close"] = nums[3]
                        if out["change"] is None and len(nums) >= 5 and nums[4] is not None:
                            out["change"] = nums[4]
                        elif out["change"] is None and out["close"] is not None and prev_close_val is not None:
                            out["change"] = round(out["close"] - prev_close_val, 2)
                        break
                    if len(nums) >= 4 and nums[3] is not None:
                        prev_close_val = nums[3]
        except Exception as exc:
            print(f"[提示] TPEx indexInfo/inx 未回傳資料 ({target_date})：{exc}")

    # 來源 B：TPEx dailyQuotes（上櫃成交金額與個股漲跌家數）
    try:
        qdata = _http_get_json(
            session,
            "https://www.tpex.org.tw/www/zh-tw/afterTrading/dailyQuotes",
            {"date": slash_date, "response": "json"},
        )
        tables = qdata.get("tables", [])
        if tables:
            t0 = tables[0]
            # 動態定位欄位索引（避免將成交股數誤認為成交金額）
            fields = [str(f) for f in t0.get("fields", [])]
            idx_code = 0
            idx_chg = 3
            idx_amt = 9
            for i, f in enumerate(fields):
                if "代號" in f:
                    idx_code = i
                elif f.strip() == "漲跌" or ("漲跌" in f and "幅" not in f and "價差" not in f):
                    idx_chg = i
                elif "成交金額" in f:
                    idx_amt = i

            # summary 可能含成交金額（元）
            summary_rows = t0.get("summary", [])
            for srow in summary_rows:
                joined = " ".join(str(x) for x in srow)
                m = re.search(r"([\d,]+)\s*$", joined)
                if "總計" in joined or "合計" in joined:
                    amt = _parse_float(srow[2]) if len(srow) >= 3 else (_parse_float(m.group(1)) if m else None)
                    if amt and amt > 1e8:
                        out["turnover_billion"] = round(amt / 1e8, 2)
            rows = t0.get("data", [])
            if rows and not out["breadth"]["valid"]:
                up = down = flat = 0
                sum_amt = 0.0
                for row in rows:
                    if len(row) <= max(idx_code, idx_chg):
                        continue
                    code = str(row[idx_code]).strip()
                    if not re.match(r"^\d{4}$", code):
                        continue
                    chg = _parse_float(row[idx_chg])
                    amt = _parse_float(row[idx_amt]) if len(row) > idx_amt else None
                    if amt is not None:
                        sum_amt += amt
                    if chg is None:
                        continue
                    if chg > 0:
                        up += 1
                    elif chg < 0:
                        down += 1
                    else:
                        flat += 1
                if up + down + flat > 0:
                    out["breadth"] = {
                        "up": up,
                        "limit_up": 0,
                        "down": down,
                        "limit_down": 0,
                        "flat": flat,
                        "valid": True,
                    }
                if out["turnover_billion"] is None and sum_amt > 1e8:
                    out["turnover_billion"] = round(sum_amt / 1e8, 2)
    except Exception as exc:
        print(f"[提示] TPEx dailyQuotes 未回傳資料 ({target_date})：{exc}")

    # 來源 C：TPEx highlight（補齊櫃買成交金額與漲跌家數）
    if out["turnover_billion"] is None or not out["breadth"]["valid"]:
        try:
            hdata = _http_get_json(
                session,
                "https://www.tpex.org.tw/www/zh-tw/afterTrading/highlight",
                {"date": slash_date, "response": "json"},
            )
            # 不同版本欄位以文字掃描最穩健
            raw_text = json.dumps(hdata, ensure_ascii=False)
            for table in hdata.get("tables", []):
                for row in table.get("data", []):
                    if len(row) >= 2 and ("成交金額" in str(row[0])):
                        amt = _parse_float(row[1])
                        if amt and out["turnover_billion"] is None:
                            out["turnover_billion"] = round(amt / 1e8, 2) if amt > 1e6 else round(amt, 2)
            _ = raw_text
        except Exception as exc:
            print(f"[提示] TPEx highlight 未回傳資料 ({target_date})：{exc}")

    # 來源 D：TPEx OpenAPI v1 備援（僅在抓最新交易日且前序來源缺漏時啟用）
    if is_latest and out["close"] is None:
        try:
            idx_list = _http_get_json(session, "https://www.tpex.org.tw/openapi/v1/tpex_index")
            if isinstance(idx_list, list) and idx_list:
                # 尋找日期相符的最後一筆
                matched = None
                for item in reversed(idx_list):
                    d_iso = _roc_to_iso(str(item.get("Date", "")))
                    if d_iso == target_date:
                        matched = item
                        break
                if matched:
                    out["high"] = _parse_float(matched.get("High"))
                    out["low"] = _parse_float(matched.get("Low"))
                    out["close"] = _parse_float(matched.get("Close"))
                    out["change"] = _parse_float(matched.get("Change"))
        except Exception as exc:
            print(f"[提示] TPEx OpenAPI tpex_index 備援失敗：{exc}")

    if is_latest and (out["turnover_billion"] is None or not out["breadth"]["valid"]):
        try:
            quotes = _http_get_json(session, "https://www.tpex.org.tw/openapi/v1/tpex_mainboard_quotes")
            if isinstance(quotes, list) and quotes:
                up = down = flat = 0
                total_amt = 0.0
                for item in quotes:
                    d_iso = _roc_to_iso(str(item.get("Date", "")))
                    if d_iso and d_iso != target_date:
                        continue
                    code = str(item.get("SecuritiesCompanyCode", "")).strip()
                    if not re.match(r"^\d{4}$", code):
                        continue
                    chg = _parse_float(item.get("Change"))
                    amt = _parse_float(item.get("TransactionAmount"))
                    if amt is not None:
                        total_amt += amt
                    if chg is None:
                        continue
                    if chg > 0:
                        up += 1
                    elif chg < 0:
                        down += 1
                    else:
                        flat += 1
                if not out["breadth"]["valid"] and (up + down + flat) > 0:
                    out["breadth"] = {
                        "up": up,
                        "limit_up": 0,
                        "down": down,
                        "limit_down": 0,
                        "flat": flat,
                        "valid": True,
                    }
                if out["turnover_billion"] is None and total_amt > 1e8:
                    out["turnover_billion"] = round(total_amt / 1e8, 2)
        except Exception as exc:
            print(f"[提示] TPEx OpenAPI quotes 備援失敗：{exc}")

    # 計算櫃買漲跌幅 %
    if out["close"] is not None and out["change"] is not None:
        prev_close = out["close"] - out["change"]
        if prev_close > 0:
            out["change_pct"] = round(out["change"] / prev_close * 100, 2)
        out["close"] = round(out["close"], 2)
        out["change"] = round(out["change"], 2)
    if out["high"] is not None:
        out["high"] = round(out["high"], 2)
    if out["low"] is not None:
        out["low"] = round(out["low"], 2)
    _ = roc_slash
    return out


# ==============================================================================
# 3. TAIFEX 期交所抓取模組（三大法人期貨淨未平倉 & 小台指散戶多空比）
# ==============================================================================

def _parse_taifex_inst_csv(csv_text: str) -> dict[str, dict[str, dict[str, int]]]:
    """解析期交所 futContractsDateDown CSV：{iso_date: {'TX': {'外資': net, ...}, 'MTX': {...}}}。"""
    by_date: dict[str, dict[str, dict[str, int]]] = {}
    reader = csv.DictReader(io.StringIO(csv_text))
    for row in reader:
        raw_date = (row.get("日期") or "").strip()
        iso_date = _roc_to_iso(raw_date)
        if not iso_date:
            continue
        product = (row.get("商品名稱") or "").strip()
        trader = (row.get("身份別") or "").strip()
        net_oi = _parse_int(row.get("多空未平倉口數淨額"))
        if net_oi is None:
            continue
        if product in {"臺股期貨", "台股期貨"}:
            pkey = "TX"
        elif product in {"小型臺指期貨", "小型台指期貨"}:
            pkey = "MTX"
        else:
            continue
        bucket = by_date.setdefault(iso_date, {}).setdefault(pkey, {})
        if "外資" in trader:
            bucket["外資"] = net_oi
        elif "投信" in trader:
            bucket["投信"] = net_oi
        elif "自營商" in trader:
            bucket["自營商"] = net_oi
    return by_date


def _parse_taifex_mtx_total_oi_csv(csv_text: str) -> dict[str, int]:
    """解析期交所小型臺指每日行情 CSV，加總一般交易時段全市場未平倉口數。"""
    totals: dict[str, int] = {}
    reader = csv.DictReader(io.StringIO(csv_text))
    for row in reader:
        iso_date = _roc_to_iso((row.get("交易日期") or row.get("日期") or "").strip())
        if not iso_date:
            continue
        contract = (row.get("契約") or "").strip()
        if contract and contract != "MTX":
            continue
        session_type = (row.get("交易時段") or "").strip()
        if session_type and "一般" not in session_type:
            continue
        oi = _parse_int(row.get("未沖銷契約數") or row.get("未平倉口數"))
        if oi is None:
            continue
        totals[iso_date] = totals.get(iso_date, 0) + oi
    return totals


def _describe_oi_delta(net_oi: int, delta_oi: int | None) -> str:
    if delta_oi is None:
        return ""
    if delta_oi == 0:
        return "持平"
    if net_oi < 0:
        return "空單回補" if delta_oi > 0 else "空單加碼"
    return "多單加碼" if delta_oi > 0 else "多單減碼"


def _describe_retail_ratio(ratio_pct: float) -> str:
    if ratio_pct >= 15:
        return "明顯偏多"
    if ratio_pct >= 5:
        return "中性偏多"
    if ratio_pct <= -15:
        return "明顯偏空"
    if ratio_pct <= -5:
        return "偏空避險"
    return "中性區間"


def fetch_taifex_futures(session: requests.Session, target_date: str) -> dict[str, Any]:
    """抓取台指期外資/投信淨未平倉、較前日變化與小台指散戶多空比。"""
    end_dt = datetime.strptime(target_date, "%Y-%m-%d").date()
    start_dt = end_dt - timedelta(days=12)
    start_q = start_dt.strftime("%Y/%m/%d")
    end_q = end_dt.strftime("%Y/%m/%d")

    inst_by_date: dict[str, dict[str, dict[str, int]]] = {}
    mtx_total_by_date: dict[str, int] = {}

    # 1. 三大法人期貨部位 (CSV)
    try:
        resp = session.post(
            "https://www.taifex.com.tw/cht/3/futContractsDateDown",
            data={
                "queryStartDate": start_q,
                "queryEndDate": end_q,
                "commodityId": "",
            },
            timeout=25,
        )
        resp.raise_for_status()
        inst_by_date = _parse_taifex_inst_csv(_decode_csv_bytes(resp.content))
    except Exception as exc:
        print(f"[警告] TAIFEX futContractsDateDown 抓取失敗：{exc}")

    # 備援：TAIFEX OpenAPI（最新一日）
    if target_date not in inst_by_date:
        try:
            data = _http_get_json(
                session,
                "https://openapi.taifex.com.tw/v1/MarketDataOfMajorInstitutionalTradersDetailsOfFuturesContractsBytheDate",
            )
            if isinstance(data, list):
                for row in data:
                    iso_d = _roc_to_iso(str(row.get("Date", "")))
                    if not iso_d:
                        continue
                    contract = str(row.get("ContractCode", "")).strip()
                    if contract in {"TX", "臺股期貨", "台股期貨"}:
                        pkey = "TX"
                    elif contract in {"MTX", "小型臺指期貨", "小型台指期貨"}:
                        pkey = "MTX"
                    else:
                        continue
                    trader = str(row.get("Item", "")).strip()
                    net_oi = _parse_int(row.get("OpenInterest(Net)") or row.get("NetOpenInterest"))
                    if net_oi is None:
                        continue
                    bucket = inst_by_date.setdefault(iso_d, {}).setdefault(pkey, {})
                    if "外資" in trader:
                        bucket["外資"] = net_oi
                    elif "投信" in trader:
                        bucket["投信"] = net_oi
                    elif "自營商" in trader:
                        bucket["自營商"] = net_oi
        except Exception as exc:
            print(f"[提示] TAIFEX OpenAPI 備援失敗：{exc}")

    # 備援：FinMind 免費公開多日歷史（避免 www.taifex.com.tw 403 導致較前日差額缺漏）
    if len(inst_by_date) < 2:
        fm_start = start_dt.strftime("%Y-%m-%d")
        fm_token = os.getenv("FINMIND_API_TOKEN", "").strip()
        for pkey in ("TX", "MTX"):
            try:
                params: dict[str, Any] = {
                    "dataset": "TaiwanFuturesInstitutionalInvestors",
                    "data_id": pkey,
                    "start_date": fm_start,
                }
                if fm_token:
                    params["token"] = fm_token
                fm_resp = _http_get_json(
                    session,
                    "https://api.finmindtrade.com/api/v4/data",
                    params=params,
                    timeout=20,
                )
                for r in (fm_resp.get("data", []) if isinstance(fm_resp, dict) else []):
                    iso_d = str(r.get("date", "")).strip()
                    if not iso_d or iso_d > target_date:
                        continue
                    trader = str(r.get("institutional_investors", "")).strip()
                    l_oi = _parse_int(r.get("long_open_interest_balance_volume"))
                    s_oi = _parse_int(r.get("short_open_interest_balance_volume"))
                    if l_oi is None or s_oi is None:
                        continue
                    bucket = inst_by_date.setdefault(iso_d, {}).setdefault(pkey, {})
                    if "外資" in trader:
                        bucket["外資"] = l_oi - s_oi
                    elif "投信" in trader:
                        bucket["投信"] = l_oi - s_oi
                    elif "自營商" in trader:
                        bucket["自營商"] = l_oi - s_oi
            except Exception as exc:
                print(f"[提示] FinMind 期貨法人序列 ({pkey}) 備援失敗：{exc}")

    time.sleep(0.25)

    # 2. 小台指全市場未平倉口數 (CSV)
    for taifex_url in (
        "https://www.taifex.com.tw/cht/3/futDataDown",
        "https://www.taifex.com.tw/cht/3/futDailyMarketReportDown",
    ):
        try:
            resp = session.post(
                taifex_url,
                data={
                    "down_type": "1",
                    "commodity_id": "MTX",
                    "queryStartDate": start_q,
                    "queryEndDate": end_q,
                },
                timeout=25,
            )
            resp.raise_for_status()
            parsed = _parse_taifex_mtx_total_oi_csv(_decode_csv_bytes(resp.content))
            if parsed:
                mtx_total_by_date = parsed
                break
        except Exception as exc:
            print(f"[提示] TAIFEX 小台指未平倉來源 ({taifex_url}) 嘗試失敗：{exc}")

    # 計算當日與前一日差異
    avail_dates = sorted(d for d in inst_by_date.keys() if d <= target_date)
    curr_d = target_date if target_date in inst_by_date else (avail_dates[-1] if avail_dates else None)
    prev_d = None
    if curr_d and curr_d in avail_dates:
        ci = avail_dates.index(curr_d)
        if ci > 0:
            prev_d = avail_dates[ci - 1]

    def _build_tx_entry(trader_key: str) -> dict[str, Any]:
        if not curr_d:
            return {"net_oi": None, "delta_oi": None, "note": ""}
        curr_oi = inst_by_date.get(curr_d, {}).get("TX", {}).get(trader_key)
        prev_oi = inst_by_date.get(prev_d, {}).get("TX", {}).get(trader_key) if prev_d else None
        if curr_oi is None:
            return {"net_oi": None, "delta_oi": None, "note": ""}
        delta = (curr_oi - prev_oi) if prev_oi is not None else None
        return {
            "net_oi": curr_oi,
            "delta_oi": delta,
            "note": _describe_oi_delta(curr_oi, delta),
        }

    def _calc_retail_ratio(d: str | None) -> float | None:
        if not d:
            return None
        mtx_inst = inst_by_date.get(d, {}).get("MTX", {})
        total_oi = mtx_total_by_date.get(d)
        if not mtx_inst or not total_oi or total_oi <= 0:
            return None
        inst_sum = mtx_inst.get("外資", 0) + mtx_inst.get("投信", 0) + mtx_inst.get("自營商", 0)
        return round((-inst_sum / total_oi) * 100, 2)

    curr_ratio = _calc_retail_ratio(curr_d)
    prev_ratio = _calc_retail_ratio(prev_d)
    delta_ratio = round(curr_ratio - prev_ratio, 2) if (curr_ratio is not None and prev_ratio is not None) else None

    return {
        "data_date": curr_d,
        "tx_foreign": _build_tx_entry("外資"),
        "tx_trust": _build_tx_entry("投信"),
        "mtx_retail_ratio": {
            "ratio_pct": curr_ratio,
            "delta_pct": delta_ratio,
            "note": _describe_retail_ratio(curr_ratio) if curr_ratio is not None else "",
        },
    }


# ==============================================================================
# 3B. TAIFEX 選擇權衍生品與波動率抓取模組（PCR / TXO 法人 / Max OI / VIX）
# ==============================================================================

def _describe_pcr(oi_ratio_pct: float | None) -> str:
    if oi_ratio_pct is None:
        return ""
    if oi_ratio_pct >= 120:
        return "偏多支撐強"
    if oi_ratio_pct >= 100:
        return "中性偏多"
    if oi_ratio_pct >= 80:
        return "中性震盪"
    if oi_ratio_pct >= 60:
        return "中性偏空"
    return "明顯偏空"


def _fetch_taifex_pcr(session: requests.Session, target_date: str) -> dict[str, Any]:
    """抓取 TAIFEX 台指選擇權 Put/Call Ratio（未平倉量比 % 與較前日增減）。"""
    empty: dict[str, Any] = {
        "data_date": None,
        "oi_ratio_pct": None,
        "delta_oi_ratio_pct": None,
        "vol_ratio_pct": None,
        "put_oi": None,
        "call_oi": None,
        "note": "",
    }
    try:
        rows = _http_get_json(session, "https://openapi.taifex.com.tw/v1/PutCallRatio", timeout=20)
        if not isinstance(rows, list) or not rows:
            return empty
        by_date: dict[str, dict[str, Any]] = {}
        for r in rows:
            iso_d = _roc_to_iso(str(r.get("Date", "")))
            if not iso_d or iso_d > target_date:
                continue
            oi_ratio = _parse_float(r.get("PutCallOIRatio%"))
            vol_ratio = _parse_float(r.get("PutCallVolumeRatio%"))
            if oi_ratio is None:
                continue
            by_date[iso_d] = {
                "oi_ratio_pct": round(oi_ratio, 2),
                "vol_ratio_pct": round(vol_ratio, 2) if vol_ratio is not None else None,
                "put_oi": _parse_int(r.get("PutOI")),
                "call_oi": _parse_int(r.get("CallOI")),
            }
        avail = sorted(by_date.keys())
        if not avail:
            return empty
        curr_d = target_date if target_date in by_date else avail[-1]
        ci = avail.index(curr_d)
        prev_d = avail[ci - 1] if ci > 0 else None
        curr = by_date[curr_d]
        delta = (
            round(curr["oi_ratio_pct"] - by_date[prev_d]["oi_ratio_pct"], 2)
            if prev_d
            else None
        )
        return {
            "data_date": curr_d,
            "oi_ratio_pct": curr["oi_ratio_pct"],
            "delta_oi_ratio_pct": delta,
            "vol_ratio_pct": curr["vol_ratio_pct"],
            "put_oi": curr["put_oi"],
            "call_oi": curr["call_oi"],
            "note": _describe_pcr(curr["oi_ratio_pct"]),
        }
    except Exception as exc:
        print(f"[警告] TAIFEX PutCallRatio 抓取失敗：{exc}")
        return empty


def _fetch_txo_institutional(session: requests.Session, target_date: str) -> dict[str, Any]:
    """抓取三大法人臺指選擇權（TXO）淨未平倉口數與契約金額（含較前日變化）。

    口徑說明（與 TAIFEX 官方總表 100% 一致）：
    - 買權（Call）做多看多、做空看空；賣權（Put）做多看空、做空看多。
    - 多空淨額 = 買權淨額（多−空） − 賣權淨額（多−空）。
    - 原始金額單位為「新台幣千元」，換算為「億元」除以 100,000。
    """
    end_dt = datetime.strptime(target_date, "%Y-%m-%d").date()
    start_q = (end_dt - timedelta(days=14)).strftime("%Y-%m-%d")

    # {iso_date: {key: {"net_oi", "net_val_k", "call_net_oi", "put_net_oi", "call_net_val_k", "put_net_val_k"}}}
    by_date: dict[str, dict[str, dict[str, int]]] = {}
    sources_used: list[str] = []

    # 1. FinMind 免費公開歷史序列（支援多日較前日差額計算與 backfill）
    try:
        params: dict[str, Any] = {
            "dataset": "TaiwanOptionInstitutionalInvestors",
            "data_id": "TXO",
            "start_date": start_q,
        }
        fm_token = os.getenv("FINMIND_API_TOKEN", "").strip()
        if fm_token:
            params["token"] = fm_token
        resp = _http_get_json(session, "https://api.finmindtrade.com/api/v4/data", params=params, timeout=20)
        fm_rows = resp.get("data", []) if isinstance(resp, dict) else []
        for r in fm_rows:
            iso_d = str(r.get("date", "")).strip()
            if not iso_d or iso_d > target_date:
                continue
            trader = str(r.get("institutional_investors", "")).strip()
            cp = str(r.get("call_put", "")).strip()
            if "外資" in trader:
                tkey = "foreign"
            elif "投信" in trader:
                tkey = "trust"
            elif "自營商" in trader:
                tkey = "dealer"
            else:
                continue
            l_oi = _parse_int(r.get("long_open_interest_balance_volume")) or 0
            s_oi = _parse_int(r.get("short_open_interest_balance_volume")) or 0
            l_val = _parse_int(r.get("long_open_interest_balance_amount")) or 0
            s_val = _parse_int(r.get("short_open_interest_balance_amount")) or 0
            net_oi = l_oi - s_oi
            net_val = l_val - s_val
            slot = by_date.setdefault(iso_d, {}).setdefault(
                tkey,
                {"net_oi": 0, "net_val_k": 0, "call_net_oi": 0, "put_net_oi": 0, "call_net_val_k": 0, "put_net_val_k": 0},
            )
            if "買" in cp or cp.upper() == "CALL":
                slot["call_net_oi"] = net_oi
                slot["call_net_val_k"] = net_val
            elif "賣" in cp or cp.upper() == "PUT":
                slot["put_net_oi"] = net_oi
                slot["put_net_val_k"] = net_val
            slot["net_oi"] = slot["call_net_oi"] - slot["put_net_oi"]
            slot["net_val_k"] = slot["call_net_val_k"] - slot["put_net_val_k"]
        if by_date:
            sources_used.append("FinMind")
    except Exception as exc:
        print(f"[提示] FinMind TXO 三大法人序列抓取失敗：{exc}")

    # 2. TAIFEX OpenAPI 官方最新日快照（權威校驗與備援）
    try:
        rows = _http_get_json(
            session,
            "https://openapi.taifex.com.tw/v1/MarketDataOfMajorInstitutionalTradersDetailsOfOptionsContractsBytheDate",
            timeout=20,
        )
        if isinstance(rows, list):
            taifex_added = False
            for r in rows:
                if str(r.get("ContractCode", "")).strip() not in {"臺指選擇權", "台指選擇權", "TXO"}:
                    continue
                iso_d = _roc_to_iso(str(r.get("Date", "")))
                if not iso_d or iso_d > target_date:
                    continue
                trader = str(r.get("Item", "")).strip()
                if "外資" in trader:
                    tkey = "foreign"
                elif "投信" in trader:
                    tkey = "trust"
                elif "自營商" in trader:
                    tkey = "dealer"
                else:
                    continue
                net_oi = _parse_int(r.get("OpenInterest(Net)"))
                net_val_k = _parse_int(r.get("ContractValueofOpenInterest(Net)(Thousands)"))
                if net_oi is None:
                    continue
                slot = by_date.setdefault(iso_d, {}).setdefault(
                    tkey,
                    {"net_oi": net_oi, "net_val_k": net_val_k or 0, "call_net_oi": None, "put_net_oi": None, "call_net_val_k": None, "put_net_val_k": None},
                )
                # 以 TAIFEX 官方總額覆寫，保留 FinMind 買賣權拆分細節
                slot["net_oi"] = net_oi
                if net_val_k is not None:
                    slot["net_val_k"] = net_val_k
                taifex_added = True
            if taifex_added:
                sources_used.insert(0, "TAIFEX")
    except Exception as exc:
        print(f"[提示] TAIFEX 三大法人選擇權 OpenAPI 抓取失敗：{exc}")

    avail = sorted(d for d in by_date.keys() if d <= target_date)
    curr_d = target_date if target_date in by_date else (avail[-1] if avail else None)
    prev_d = None
    if curr_d and curr_d in avail:
        ci = avail.index(curr_d)
        if ci > 0:
            prev_d = avail[ci - 1]

    name_map = {"foreign": "外資及陸資", "trust": "投信", "dealer": "自營商"}

    def _build_entry(tkey: str) -> dict[str, Any]:
        curr = by_date.get(curr_d, {}).get(tkey) if curr_d else None
        prev = by_date.get(prev_d, {}).get(tkey) if prev_d else None
        if not curr:
            return {
                "name": name_map[tkey],
                "net_oi": None,
                "delta_oi": None,
                "net_value_billion": None,
                "delta_value_billion": None,
                "call_net_oi": None,
                "put_net_oi": None,
                "note": "",
            }
        net_oi = curr["net_oi"]
        delta_oi = (net_oi - prev["net_oi"]) if prev else None
        net_val_b = round(curr["net_val_k"] / 100000, 2) if curr.get("net_val_k") is not None else None
        delta_val_b = (
            round((curr["net_val_k"] - prev["net_val_k"]) / 100000, 2)
            if (prev and curr.get("net_val_k") is not None and prev.get("net_val_k") is not None)
            else None
        )
        return {
            "name": name_map[tkey],
            "net_oi": net_oi,
            "delta_oi": delta_oi,
            "net_value_billion": net_val_b,
            "delta_value_billion": delta_val_b,
            "call_net_oi": curr.get("call_net_oi"),
            "put_net_oi": curr.get("put_net_oi"),
            "note": _describe_oi_delta(net_oi, delta_oi),
        }

    return {
        "data_date": curr_d,
        "source": "+".join(sources_used) if sources_used else None,
        "foreign": _build_entry("foreign"),
        "trust": _build_entry("trust"),
        "dealer": _build_entry("dealer"),
    }


def _fetch_txo_max_oi(session: requests.Session, target_date: str, is_latest: bool) -> dict[str, Any]:
    """抓取 TXO 近月與最近週選買權（壓力）/ 賣權（支撐）最大未平倉量履約價。"""
    empty: dict[str, Any] = {"data_date": None, "weekly": None, "monthly": None}
    try:
        rows = _http_get_json(session, "https://openapi.taifex.com.tw/v1/DailyMarketReportOpt", timeout=30)
        if not isinstance(rows, list) or not rows:
            return empty
        snap_dates = sorted(
            {
                iso
                for r in rows
                if r.get("Contract") == "TXO"
                for iso in [_roc_to_iso(str(r.get("Date", "")))]
                if iso
            }
        )
        if not snap_dates:
            return empty
        snap_date = snap_dates[-1]
        # 若為歷史 backfill 且 OpenAPI 最新快照日期不同，避免誤植日期
        if snap_date != target_date and not (is_latest and snap_date <= target_date):
            return empty

        by_contract: dict[str, dict[str, dict[float, int]]] = {}
        for r in rows:
            if r.get("Contract") != "TXO":
                continue
            if str(r.get("TradingSession", "")).strip() not in {"一般", ""}:
                continue
            c_code = str(r.get("ContractMonth(Week)", "")).strip()
            strike = _parse_float(r.get("StrikePrice"))
            oi = _parse_int(r.get("OpenInterest"))
            cp = str(r.get("CallPut", "")).strip()
            if not c_code or strike is None or oi is None or oi <= 0:
                continue
            side = "C" if ("買" in cp or cp.upper() == "CALL") else ("P" if ("賣" in cp or cp.upper() == "PUT") else "")
            if not side:
                continue
            by_contract.setdefault(c_code, {"C": {}, "P": {}})[side][strike] = oi

        def _pack_contract(code: str) -> dict[str, Any] | None:
            bucket = by_contract.get(code)
            if not bucket:
                return None
            max_c = max(bucket["C"].items(), key=lambda kv: kv[1]) if bucket["C"] else None
            max_p = max(bucket["P"].items(), key=lambda kv: kv[1]) if bucket["P"] else None
            if not max_c and not max_p:
                return None
            return {
                "contract": code,
                "call_strike": int(max_c[0]) if max_c and max_c[0].is_integer() else (max_c[0] if max_c else None),
                "call_oi": max_c[1] if max_c else None,
                "put_strike": int(max_p[0]) if max_p and max_p[0].is_integer() else (max_p[0] if max_p else None),
                "put_oi": max_p[1] if max_p else None,
            }

        monthly_codes = sorted(c for c in by_contract if re.match(r"^\d{6}$", c))
        weekly_codes = sorted(c for c in by_contract if re.match(r"^\d{6}[WF]\d+$", c))
        weekly_w_codes = [c for c in weekly_codes if "W" in c]

        chosen_monthly = _pack_contract(monthly_codes[0]) if monthly_codes else None
        # 優先取最近週三週選（W），若無則取最近週選（含週五 F）
        chosen_weekly = None
        for cand in (weekly_w_codes + [c for c in weekly_codes if c not in weekly_w_codes]):
            packed = _pack_contract(cand)
            if packed and ((packed.get("call_oi") or 0) + (packed.get("put_oi") or 0)) > 0:
                chosen_weekly = packed
                break

        return {
            "data_date": snap_date,
            "weekly": chosen_weekly,
            "monthly": chosen_monthly,
        }
    except Exception as exc:
        print(f"[警告] TAIFEX DailyMarketReportOpt 抓取失敗：{exc}")
        return empty


def _load_vix_cache() -> dict[str, float]:
    if not VIX_CACHE_PATH.exists():
        return {}
    try:
        raw = json.loads(VIX_CACHE_PATH.read_text(encoding="utf-8"))
        return raw if isinstance(raw, dict) else {}
    except Exception:
        return {}


def _save_vix_cache(cache: dict[str, float]) -> None:
    try:
        _atomic_write_json(VIX_CACHE_PATH, cache)
    except Exception:
        pass


def _fetch_taifex_vix(session: requests.Session, target_date: str) -> dict[str, Any]:
    """嘗試自官方公開端點取得臺指選擇權波動率指數（TAIFEX VIX）。

    若官方網站啟用防護（如 HTTP 403）或休市無資料，立即誠實回傳 null，絕不繞過防護或編造數據。
    """
    cache = _load_vix_cache()
    val: float | None = None
    data_date: str | None = None
    note = "官方 VIX 介面暫無法免驗證直連"

    try:
        ymd = target_date.replace("-", "")
        resp = session.get(
            f"https://www.taifex.com.tw/cht/7/getVixData?filesname={ymd}",
            timeout=12,
        )
        if resp.status_code == 200 and resp.content:
            text = _decode_csv_bytes(resp.content)
            # 解析最後一筆有效收盤 VIX 數值（通常位於文字檔尾段）
            nums = re.findall(r"(\d{1,2}\.\d{2})", text)
            if nums and "html" not in text.lower():
                candidate = float(nums[-1])
                if 5.0 <= candidate <= 150.0:
                    val = round(candidate, 2)
                    data_date = target_date
                    cache[target_date] = val
                    _save_vix_cache(cache)
                    note = "TAIFEX 官方收盤"
        elif resp.status_code == 403:
            note = "官方網頁目前限制程式直連 (HTTP 403)"
        else:
            note = f"官方介面暫無資料 (HTTP {resp.status_code})"
    except Exception:
        note = "官方 VIX 介面連線逾時或暫無回應"

    # 若當次未連上但本地快取已有該日紀錄，則沿用
    if val is None and target_date in cache:
        val = round(float(cache[target_date]), 2)
        data_date = target_date
        note = "本地快取紀錄"

    delta: float | None = None
    if val is not None and data_date:
        prior_dates = sorted(d for d in cache.keys() if d < data_date)
        if prior_dates:
            delta = round(val - float(cache[prior_dates[-1]]), 2)

    return {
        "close": val,
        "delta": delta,
        "data_date": data_date,
        "note": note,
    }


def fetch_taifex_options(session: requests.Session, target_date: str, is_latest: bool) -> dict[str, Any]:
    """整合台指選擇權 Put/Call Ratio、三大法人 TXO 淨部位、Max OI 履約價與 TAIFEX VIX。"""
    pcr = _fetch_taifex_pcr(session, target_date)
    time.sleep(0.2)
    txo_inst = _fetch_txo_institutional(session, target_date)
    time.sleep(0.2)
    max_oi = _fetch_txo_max_oi(session, target_date, is_latest=is_latest)
    vix = _fetch_taifex_vix(session, target_date)

    return {
        "data_date": pcr.get("data_date") or txo_inst.get("data_date") or max_oi.get("data_date"),
        "put_call_ratio": pcr,
        "txo_institutional": txo_inst,
        "max_oi": max_oi,
        "vix": vix,
    }


# ==============================================================================
# 3C. 國際主要股市、電子盤期貨與總經商品風向球抓取模組（Yahoo / yfinance）
# ==============================================================================

INTL_US_SPOT = [
    ("^GSPC", "標普 500"),
    ("^IXIC", "那斯達克"),
    ("^SOX", "費城半導體"),
]
INTL_US_FUTURES = [
    ("NQ=F", "小那斯達克期貨"),
    ("ES=F", "E-mini 標普 500 期貨"),
]
INTL_ASIA = [
    ("^KS11", "韓國 KOSPI"),
    ("^N225", "日經 225"),
    ("000300.SS", "滬深 300"),
]
MACRO_INDICATORS = [
    ("TWD=X", "美元兌新台幣", "元", 3),
    ("DX-Y.NYB", "美元指數", "", 2),
    ("^TNX", "美國 10 年期公債殖利率", "%", 3),
    ("^VIX", "美股恐慌指數 (VIX)", "", 2),
    ("CL=F", "西德州原油期貨", "美元", 2),
    ("GC=F", "黃金期貨", "美元", 1),
]


def _fetch_yahoo_quote(
    session: requests.Session,
    symbol: str,
    decimals: int = 2,
) -> dict[str, Any]:
    """抓取單一國際標的最新價、漲跌、漲跌幅%與交易日（優先 Yahoo Chart API，失敗備援 yfinance）。"""
    empty: dict[str, Any] = {
        "price": None,
        "change": None,
        "change_pct": None,
        "trade_date": None,
    }
    # 1. 高速穩定的 Yahoo Finance Chart JSON 公開端點
    try:
        encoded = requests.utils.quote(symbol, safe="")
        url = f"https://query1.finance.yahoo.com/v8/finance/chart/{encoded}?range=10d&interval=1d"
        data = _http_get_json(session, url, timeout=10, retries=1)
        result_list = (data or {}).get("chart", {}).get("result") or []
        if result_list:
            res = result_list[0]
            meta = res.get("meta") or {}
            timestamps = res.get("timestamp") or []
            closes = ((res.get("indicators") or {}).get("quote") or [{}])[0].get("close") or []
            valid_pairs = [
                (datetime.fromtimestamp(t, TAIPEI_TZ).strftime("%Y-%m-%d"), float(c))
                for t, c in zip(timestamps, closes)
                if c is not None
            ]
            if valid_pairs:
                last_date, last_close = valid_pairs[-1]
                prev_close = valid_pairs[-2][1] if len(valid_pairs) >= 2 else None
                if prev_close is None:
                    meta_prev = meta.get("previousClose") or meta.get("chartPreviousClose")
                    if meta_prev is not None:
                        prev_close = float(meta_prev)
                mkt_price = meta.get("regularMarketPrice")
                price = float(mkt_price) if mkt_price is not None else last_close
                if mkt_price is not None and len(valid_pairs) >= 2:
                    # 確認是否為收盤價同步值（幾乎相等），若是則用倒數第二根作前收價
                    base = prev_close if abs(price - last_close) <= max(1e-4, abs(last_close) * 0.0005) else last_close
                else:
                    base = prev_close
                chg = (price - base) if base is not None else None
                chg_pct = ((chg / base) * 100) if (chg is not None and base and base != 0) else None
                return {
                    "price": round(price, decimals),
                    "change": round(chg, decimals) if chg is not None else None,
                    "change_pct": round(chg_pct, 2) if chg_pct is not None else None,
                    "trade_date": last_date,
                }
    except Exception as exc:
        print(f"[提示] Yahoo Chart API ({symbol}) 失敗，嘗試 yfinance 備援：{exc}")

    # 2. yfinance 單檔備援
    try:
        import yfinance as yf

        hist = yf.Ticker(symbol).history(period="7d", interval="1d", auto_adjust=False)
        if hist is not None and not hist.empty and "Close" in hist:
            s = hist["Close"].dropna()
            if len(s) >= 1:
                price = float(s.iloc[-1])
                base = float(s.iloc[-2]) if len(s) >= 2 else None
                chg = (price - base) if base is not None else None
                chg_pct = ((chg / base) * 100) if (chg is not None and base and base != 0) else None
                tdate = s.index[-1].strftime("%Y-%m-%d")
                return {
                    "price": round(price, decimals),
                    "change": round(chg, decimals) if chg is not None else None,
                    "change_pct": round(chg_pct, 2) if chg_pct is not None else None,
                    "trade_date": tdate,
                }
    except Exception as exc:
        print(f"[提示] yfinance ({symbol}) 備援失敗：{exc}")

    return empty


def fetch_international_and_macro(session: requests.Session) -> tuple[dict[str, Any], dict[str, Any]]:
    """抓取國際主要股市、美股電子盤期貨，以及匯率／美債／恐慌指數／原物料指標。"""
    now_str = datetime.now(TAIPEI_TZ).strftime("%Y-%m-%d %H:%M TST")

    def _build_group(specs: list[tuple[str, str]]) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        for sym, name in specs:
            q = _fetch_yahoo_quote(session, sym, decimals=2)
            items.append({"symbol": sym, "name": name, **q})
            time.sleep(0.08)
        return items

    macro_items: list[dict[str, Any]] = []
    for sym, name, unit, dec in MACRO_INDICATORS:
        q = _fetch_yahoo_quote(session, sym, decimals=dec)
        macro_items.append({"symbol": sym, "name": name, "unit": unit, "decimals": dec, **q})
        time.sleep(0.08)

    international = {
        "updated_at": now_str,
        "us_spot": _build_group(INTL_US_SPOT),
        "us_futures": _build_group(INTL_US_FUTURES),
        "asia": _build_group(INTL_ASIA),
    }
    macro = {
        "updated_at": now_str,
        "items": macro_items,
    }
    return international, macro


# ==============================================================================
# 3D. 全球與台股 8 大核心指數近 10 年歷史日線抓取與增量更新模組
# ==============================================================================

INDEX_HISTORY_SPECS: list[dict[str, Any]] = [
    {"symbol": "^TWII", "name": "台灣加權", "full_name": "台灣加權指數", "region": "台股", "color": "#38BDF8", "decimals": 2, "source": "yahoo"},
    {"symbol": "^TWOII", "name": "台灣櫃買", "full_name": "台灣櫃買指數", "region": "台股", "color": "#FB7185", "decimals": 2, "source": "tpex"},
    {"symbol": "^GSPC", "name": "標普 500", "full_name": "標普 500 指數", "region": "美股", "color": "#FBBF24", "decimals": 2, "source": "yahoo"},
    {"symbol": "^IXIC", "name": "那斯達克", "full_name": "那斯達克綜合指數", "region": "美股", "color": "#A78BFA", "decimals": 2, "source": "yahoo"},
    {"symbol": "^SOX", "name": "費城半導體", "full_name": "費城半導體指數", "region": "美股", "color": "#34D399", "decimals": 2, "source": "yahoo"},
    {"symbol": "^KS11", "name": "韓國 KOSPI", "full_name": "韓國 KOSPI 指數", "region": "亞股", "color": "#F97316", "decimals": 2, "source": "yahoo"},
    {"symbol": "^N225", "name": "日經 225", "full_name": "日經 225 指數", "region": "亞股", "color": "#2DD4BF", "decimals": 2, "source": "yahoo"},
    {"symbol": "000300.SS", "name": "滬深 300", "full_name": "滬深 300 指數", "region": "亞股", "color": "#E879F9", "decimals": 2, "source": "csi300"},
]


def _round_ohlc_val(val: Any, decimals: int = 2) -> float | int | None:
    if val is None:
        return None
    try:
        num = float(val)
    except (TypeError, ValueError):
        return None
    if num != num or num <= 0:  # 過濾 NaN 與非正異常值
        return None
    rounded = round(num, decimals)
    if rounded == int(rounded):
        return int(rounded)
    return rounded


def _fetch_yahoo_history_series(
    session: requests.Session,
    symbol: str,
    start_date: str,
    incremental: bool = False,
    decimals: int = 2,
) -> tuple[dict[str, list[float | int]], str]:
    """抓取 Yahoo Finance 歷史日線高低收盤（失敗時自動退回 yfinance）。"""
    rows: dict[str, list[float | int]] = {}
    source_used = "YahooFinance"
    rng = "1mo" if incremental else "10y"

    # 1. 優先使用 Yahoo Chart API 公開端點
    try:
        encoded = requests.utils.quote(symbol, safe="")
        url = f"https://query1.finance.yahoo.com/v8/finance/chart/{encoded}?range={rng}&interval=1d"
        data = _http_get_json(session, url, timeout=15, retries=1)
        result_list = (data or {}).get("chart", {}).get("result") or []
        if result_list:
            res = result_list[0]
            timestamps = res.get("timestamp") or []
            quote = ((res.get("indicators") or {}).get("quote") or [{}])[0]
            highs = quote.get("high") or []
            lows = quote.get("low") or []
            closes = quote.get("close") or []
            for ts, h, l, c in zip(timestamps, highs, lows, closes):
                rc = _round_ohlc_val(c, decimals)
                if rc is None:
                    continue
                rh = _round_ohlc_val(h, decimals)
                rl = _round_ohlc_val(l, decimals)
                if rh is None:
                    rh = rc
                if rl is None:
                    rl = rc
                iso_d = datetime.fromtimestamp(ts, TAIPEI_TZ).strftime("%Y-%m-%d")
                if iso_d >= start_date:
                    rows[iso_d] = [rh, rl, rc]
            if rows:
                return rows, source_used
    except Exception as exc:
        print(f"  [提示] Yahoo Chart API ({symbol}) 歷史資料抓取失敗，改試 yfinance：{exc}")

    # 2. yfinance 備援
    try:
        import yfinance as yf

        period = "1mo" if incremental else "10y"
        hist = yf.Ticker(symbol).history(period=period, interval="1d", auto_adjust=False)
        if hist is not None and not hist.empty and "Close" in hist:
            for idx, r in hist.iterrows():
                rc = _round_ohlc_val(r.get("Close"), decimals)
                if rc is None:
                    continue
                rh = _round_ohlc_val(r.get("High"), decimals)
                rl = _round_ohlc_val(r.get("Low"), decimals)
                if rh is None:
                    rh = rc
                if rl is None:
                    rl = rc
                iso_d = idx.strftime("%Y-%m-%d")
                if iso_d >= start_date:
                    rows[iso_d] = [rh, rl, rc]
            if rows:
                return rows, "yfinance"
    except Exception as exc:
        print(f"  [提示] yfinance ({symbol}) 歷史備援失敗：{exc}")

    return rows, source_used


def _fetch_tpex_history_series(
    session: requests.Session,
    start_date: str,
    end_dt: date,
    decimals: int = 2,
) -> tuple[dict[str, list[float | int]], str]:
    """抓取台灣櫃買指數（^TWOII）歷史日線：優先 FinMind TPEx，備援 TPEx 官方月報。"""
    rows: dict[str, list[float | int]] = {}

    # 1. FinMind 公開資料集（免金鑰一次取得 10 年完整高低收盤）
    try:
        params: dict[str, str] = {
            "dataset": "TaiwanStockPrice",
            "data_id": "TPEx",
            "start_date": start_date,
        }
        fm_token = os.getenv("FINMIND_API_TOKEN", "").strip()
        if fm_token:
            params["token"] = fm_token
        data = _http_get_json(session, "https://api.finmindtrade.com/api/v4/data", params=params, timeout=20, retries=1)
        items = (data or {}).get("data") or []
        for item in items:
            iso_d = str(item.get("date", "")).strip()
            rc = _round_ohlc_val(item.get("close"), decimals)
            if not iso_d or rc is None or iso_d < start_date:
                continue
            rh = _round_ohlc_val(item.get("max"), decimals) or rc
            rl = _round_ohlc_val(item.get("min"), decimals) or rc
            rows[iso_d] = [rh, rl, rc]
        if rows:
            return rows, "FinMind-TPEx"
    except Exception as exc:
        print(f"  [提示] FinMind TPEx 歷史資料抓取失敗，改試 TPEx 官方月報：{exc}")

    # 2. TPEx 官方 indexInfo/inx 月報備援（增量模式通常僅需近 1~2 個月）
    try:
        start_dt = datetime.strptime(start_date, "%Y-%m-%d").date()
        cur = date(start_dt.year, start_dt.month, 1)
        end_m = date(end_dt.year, end_dt.month, 1)
        months: list[date] = []
        while cur <= end_m and len(months) < 6:
            months.append(cur)
            if cur.month == 12:
                cur = date(cur.year + 1, 1, 1)
            else:
                cur = date(cur.year, cur.month + 1, 1)
        if not months:
            months = [end_m]
        for m in months:
            data = _http_get_json(
                session,
                "https://www.tpex.org.tw/www/zh-tw/indexInfo/inx",
                {"date": m.strftime("%Y/%m/%d"), "response": "json"},
                timeout=15,
                retries=1,
            )
            for table in (data or {}).get("tables") or []:
                for row in table.get("data") or []:
                    if len(row) < 5:
                        continue
                    raw_d = str(row[0]).strip().replace("-", "/")
                    iso_d = raw_d.replace("/", "-") if (len(raw_d) == 10 and raw_d[:4].isdigit()) else _roc_to_iso(raw_d)
                    if not iso_d or iso_d < start_date:
                        continue
                    rh = _round_ohlc_val(_parse_float(row[2]), decimals)
                    rl = _round_ohlc_val(_parse_float(row[3]), decimals)
                    rc = _round_ohlc_val(_parse_float(row[4]), decimals)
                    if rc is not None:
                        rows[iso_d] = [rh or rc, rl or rc, rc]
            time.sleep(0.15)
        if rows:
            return rows, "TPEx-Official"
    except Exception as exc:
        print(f"  [提示] TPEx 官方月報備援失敗：{exc}")

    return rows, "TPEx-Fallback"


def _fetch_csi300_history_series(
    session: requests.Session,
    start_date: str,
    incremental: bool = False,
    decimals: int = 2,
) -> tuple[dict[str, list[float | int]], str]:
    """抓取滬深 300（000300.SS）歷史日線：優先騰訊財經分段日 K（穩定免限流），備援東方財富與 Yahoo。"""
    rows: dict[str, list[float | int]] = {}

    # 1. 騰訊財經公開日 K 線（單次上限 640 筆，依 2 年區間分段抓取可取得完整 10 年且極為穩定）
    try:
        start_dt = datetime.strptime(start_date, "%Y-%m-%d").date()
        end_dt = datetime.now(TAIPEI_TZ).date() + timedelta(days=2)
        windows: list[tuple[str, str]] = []
        cur = start_dt
        while cur <= end_dt:
            nxt = min(end_dt, date(cur.year + 2, cur.month, min(cur.day, 28)))
            windows.append((cur.strftime("%Y-%m-%d"), nxt.strftime("%Y-%m-%d")))
            if nxt >= end_dt:
                break
            cur = nxt + timedelta(days=1)
        for w_start, w_end in windows:
            url = f"https://web.ifzq.gtimg.cn/appstock/app/fqkline/get?param=sh000300,day,{w_start},{w_end},640,"
            resp = session.get(url, headers={"Accept": "application/json"}, timeout=15)
            resp.raise_for_status()
            payload = resp.json()
            day_rows = ((payload.get("data") or {}).get("sh000300") or {}).get("day") or []
            for item in day_rows:
                # 格式：[日期, 開盤, 收盤, 最高, 最低, 成交量]
                if not isinstance(item, list) or len(item) < 5:
                    continue
                iso_d = str(item[0]).strip()
                rc = _round_ohlc_val(item[2], decimals)
                if not iso_d or rc is None or iso_d < start_date:
                    continue
                rh = _round_ohlc_val(item[3], decimals) or rc
                rl = _round_ohlc_val(item[4], decimals) or rc
                rows[iso_d] = [rh, rl, rc]
            time.sleep(0.1)
        if rows:
            return rows, "Tencent-CSI300"
    except Exception as exc:
        print(f"  [提示] 騰訊財經滬深 300 歷史資料抓取失敗，改試東方財富備援：{exc}")

    # 2. 東方財富公開日 K 線備援
    try:
        beg = start_date.replace("-", "")
        url = "https://push2his.eastmoney.com/api/qt/stock/kline/get"
        params = {
            "secid": "1.000300",
            "fields1": "f1,f2,f3,f4,f5,f6",
            "fields2": "f51,f52,f53,f54,f55",
            "klt": "101",
            "fqt": "0",
            "beg": beg,
            "end": "20500101",
        }
        resp = session.get(
            url,
            params=params,
            headers={"Accept": "application/json", "Referer": "https://quote.eastmoney.com/"},
            timeout=15,
        )
        resp.raise_for_status()
        data = resp.json()
        klines = ((data or {}).get("data") or {}).get("klines") or []
        for line in klines:
            # 格式：日期,開盤,收盤,最高,最低
            parts = str(line).split(",")
            if len(parts) < 5:
                continue
            iso_d = parts[0].strip()
            rc = _round_ohlc_val(parts[2], decimals)
            if not iso_d or rc is None or iso_d < start_date:
                continue
            rh = _round_ohlc_val(parts[3], decimals) or rc
            rl = _round_ohlc_val(parts[4], decimals) or rc
            rows[iso_d] = [rh, rl, rc]
        if rows:
            return rows, "Eastmoney-CSI300"
    except Exception as exc:
        print(f"  [提示] 東方財富滬深 300 歷史資料抓取失敗，改試 Yahoo 備援：{exc}")

    # 3. Yahoo Chart API / yfinance 備援（至少可補齊最新收盤快照）
    return _fetch_yahoo_history_series(session, "000300.SS", start_date, incremental=incremental, decimals=decimals)


def _load_existing_indices_map() -> dict[str, dict[str, list[float | int]]]:
    """讀取既有 data/indices_history.json，還原為 {symbol: {date: [h, l, c]}}。"""
    result: dict[str, dict[str, list[float | int]]] = {}
    if not INDICES_HISTORY_PATH.exists():
        return result
    try:
        payload = json.loads(INDICES_HISTORY_PATH.read_text(encoding="utf-8"))
        shared_dates = payload.get("dates") or []
        for entry in payload.get("indices") or []:
            sym = entry.get("symbol")
            if not sym:
                continue
            hs = entry.get("h") or []
            ls = entry.get("l") or []
            cs = entry.get("c") or []
            date_map: dict[str, list[float | int]] = {}
            for iso_d, h, l, c in zip(shared_dates, hs, ls, cs):
                if c is None:
                    continue
                date_map[iso_d] = [h if h is not None else c, l if l is not None else c, c]
            result[sym] = date_map
    except Exception as exc:
        print(f"[提示] 讀取既有 indices_history.json 失敗，將重新建立：{exc}")
    return result


def update_indices_history(
    session: requests.Session,
    end_dt: date,
    force_rebuild: bool = False,
) -> Path | None:
    """抓取並增量更新 8 檔核心指數近 10 年歷史日線至 data/indices_history.json（精簡版）。"""
    cutoff_date = (end_dt - timedelta(days=3660)).strftime("%Y-%m-%d")
    existing_map = {} if force_rebuild else _load_existing_indices_map()
    merged_by_sym: dict[str, dict[str, list[float | int]]] = {}
    source_by_sym: dict[str, str] = {}

    print("正在更新 8 檔核心指數近 10 年歷史日線（data/indices_history.json）...")
    for spec in INDEX_HISTORY_SPECS:
        sym = spec["symbol"]
        name = spec["name"]
        dec = int(spec["decimals"])
        prev_rows = dict(existing_map.get(sym, {}))
        # 移除超過 10 年前的舊資料
        prev_rows = {d: v for d, v in prev_rows.items() if d >= cutoff_date}
        incremental = len(prev_rows) >= 200 and not force_rebuild
        if incremental:
            latest_existing = max(prev_rows.keys())
            fetch_start_dt = max(
                datetime.strptime(cutoff_date, "%Y-%m-%d").date(),
                datetime.strptime(latest_existing, "%Y-%m-%d").date() - timedelta(days=10),
            )
            fetch_start = fetch_start_dt.strftime("%Y-%m-%d")
        else:
            fetch_start = cutoff_date

        src_type = spec["source"]
        if src_type == "tpex":
            new_rows, src_label = _fetch_tpex_history_series(session, fetch_start, end_dt, decimals=dec)
        elif src_type == "csi300":
            new_rows, src_label = _fetch_csi300_history_series(session, fetch_start, incremental=incremental, decimals=dec)
        else:
            new_rows, src_label = _fetch_yahoo_history_series(session, sym, fetch_start, incremental=incremental, decimals=dec)

        prev_rows.update(new_rows)
        # 若為增量更新且舊檔中無來源紀錄，保留合理標籤
        merged_by_sym[sym] = prev_rows
        source_by_sym[sym] = src_label if new_rows else "cached"
        mode_tag = "增量" if incremental else "全量10Y"
        latest_d = max(prev_rows.keys()) if prev_rows else "-"
        print(f"  ↳ {name} ({sym}) [{mode_tag}/{source_by_sym[sym]}]: 新增/覆蓋 {len(new_rows)} 筆，合計 {len(prev_rows)} 筆（最新 {latest_d}）")
        time.sleep(0.1)

    # 聯集排序日期，若全空則不覆蓋
    all_dates_set: set[str] = set()
    for dmap in merged_by_sym.values():
        all_dates_set.update(dmap.keys())
    if not all_dates_set:
        print("[警告] 無法取得任何指數歷史日線，略過寫入 indices_history.json。")
        return None

    shared_dates = sorted(d for d in all_dates_set if d >= cutoff_date)
    indices_payload: list[dict[str, Any]] = []
    for spec in INDEX_HISTORY_SPECS:
        sym = spec["symbol"]
        dmap = merged_by_sym.get(sym, {})
        hs: list[float | int | None] = []
        ls: list[float | int | None] = []
        cs: list[float | int | None] = []
        valid_count = 0
        latest_d = None
        for d in shared_dates:
            val = dmap.get(d)
            if val is None:
                hs.append(None)
                ls.append(None)
                cs.append(None)
            else:
                hs.append(val[0])
                ls.append(val[1])
                cs.append(val[2])
                valid_count += 1
                latest_d = d
        indices_payload.append(
            {
                "symbol": sym,
                "name": spec["name"],
                "full_name": spec["full_name"],
                "region": spec["region"],
                "color": spec["color"],
                "decimals": spec["decimals"],
                "source": source_by_sym.get(sym, ""),
                "count": valid_count,
                "latest_date": latest_d,
                "h": hs,
                "l": ls,
                "c": cs,
            }
        )

    out_payload: dict[str, Any] = {
        "schema_version": "1.0",
        "updated_at": datetime.now(TAIPEI_TZ).strftime("%Y-%m-%d %H:%M TST"),
        "years": 10,
        "dates": shared_dates,
        "indices": indices_payload,
    }
    _atomic_write_json(INDICES_HISTORY_PATH, out_payload, compact=True)
    size_kb = INDICES_HISTORY_PATH.stat().st_size / 1024.0
    print(f"[完成] 已輸出 {INDICES_HISTORY_PATH.name}（聯集交易日 {len(shared_dates)} 天，檔案大小 {size_kb:.1f} KB）")
    return INDICES_HISTORY_PATH


# ==============================================================================
# 4. AI 盤後核心摘要生成（Gemini API + 本地規則降級備援）
# ==============================================================================

def _build_local_rule_summary(payload: dict[str, Any]) -> dict[str, Any]:
    """當未設定 GEMINI_API_KEY 或連線失敗時，依真實數據生成客觀簡潔的 3+3 摘要。"""
    taiex = payload.get("taiex", {})
    otc = payload.get("otc", {})
    vol = payload.get("volume", {})
    breadth = payload.get("breadth", {})
    inst = payload.get("institutional", {})
    futures = payload.get("futures", {})
    options = payload.get("options", {})
    intl = payload.get("international", {})
    macro = payload.get("macro", {})
    sectors = payload.get("sectors", {})

    close_v = taiex.get("close")
    chg_v = taiex.get("change")
    chg_pct = taiex.get("change_pct")
    twse_amt = vol.get("twse_billion")
    vs_ma20 = vol.get("vs_ma20_pct")

    if close_v is not None and chg_v is not None:
        direction = "收漲" if chg_v > 0 else ("收跌" if chg_v < 0 else "收平")
        vol_desc = (
            f"成交金額 {twse_amt:,.1f} 億元（較 20 日均量 {vs_ma20:+.1f}%）"
            if twse_amt is not None and vs_ma20 is not None
            else (f"成交金額 {twse_amt:,.1f} 億元" if twse_amt is not None else "量能數據更新中")
        )
        t1 = f"加權指數{direction} {abs(chg_v):,.2f} 點（{chg_pct:+.2f}%）收在 {close_v:,.2f} 點，上市{vol_desc}。"
    else:
        t1 = "加權指數與量能資料尚待交易所公告完整更新，請稍後重新整理。"

    f_item = next((x for x in inst.get("items", []) if x.get("key") == "foreign"), {})
    f_today = f_item.get("today_billion")
    tx_f = futures.get("tx_foreign", {})
    if f_today is not None:
        f_act = "買超" if f_today >= 0 else "賣超"
        fut_txt = (
            f"，台指期外資淨未平倉 {tx_f['net_oi']:+,} 口（較前日 {tx_f['delta_oi']:+,} 口）"
            if tx_f.get("net_oi") is not None and tx_f.get("delta_oi") is not None
            else ""
        )
        t2 = f"外資現貨{f_act} {abs(f_today):,.2f} 億元{fut_txt}，籌碼變化值得持續追蹤。"
    else:
        t2 = "三大法人現貨與期貨籌碼資料尚未完整公告，待官方更新後自動補齊。"

    up_cnt = breadth.get("up")
    ad_ratio = breadth.get("ad_ratio")
    otc_pct = otc.get("change_pct")
    if up_cnt is not None and ad_ratio is not None:
        otc_txt = f"櫃買指數 {otc_pct:+.2f}%，" if otc_pct is not None else ""
        t3 = f"{otc_txt}市場上漲 {up_cnt} 家、下跌 {breadth.get('down', 0)} 家（騰落比 {ad_ratio:.2f}），觀察中小型股延續性。"
    else:
        t3 = "盤面漲跌家數結構資料待更新，建議留意類股輪動節奏與量能是否延續。"

    top = sectors.get("top", [])
    bottom = sectors.get("bottom", [])
    top_names = "、".join(s["name"] for s in top[:2]) if top else "領漲族群"
    bot_names = "、".join(s["name"] for s in bottom[:2]) if bottom else "整理族群"

    pcr = options.get("put_call_ratio", {})
    max_w = (options.get("max_oi") or {}).get("weekly") or {}
    opt_desc = ""
    if pcr.get("oi_ratio_pct") is not None:
        opt_desc = f"選擇權 P/C Ratio {pcr['oi_ratio_pct']:.2f}%"
        if max_w.get("put_strike") and max_w.get("call_strike"):
            opt_desc += f"（週選支撐 {max_w['put_strike']}／壓力 {max_w['call_strike']}）"

    us_spot = [x for x in intl.get("us_spot", []) if x.get("change_pct") is not None]
    us_desc = "、".join(f"{x['name']} {x['change_pct']:+.2f}%" for x in us_spot[:3])
    twd = next((x for x in macro.get("items", []) if x.get("symbol") == "TWD=X" and x.get("price") is not None), None)
    tnx = next((x for x in macro.get("items", []) if x.get("symbol") == "^TNX" and x.get("price") is not None), None)
    macro_bits = []
    if twd:
        macro_bits.append(f"台幣 {twd['price']:.3f}")
    if tnx:
        macro_bits.append(f"美債 10Y {tnx['price']:.3f}%")

    w1 = (
        f"觀察加權指數能否穩守日內區間（{taiex['low']:,.0f}–{taiex['high']:,.0f}）"
        + (f"，並留意{opt_desc}。" if opt_desc else "，並配合量能變化確認方向。")
        if taiex.get("low") is not None and taiex.get("high") is not None
        else "觀察加權指數關鍵支撐壓力位置，以及成交金額相較 20 日均量之增減變化。"
    )
    if us_desc or macro_bits:
        parts = []
        if us_desc:
            parts.append(f"美股動向（{us_desc}）")
        if macro_bits:
            parts.append(f"匯債風向（{'、'.join(macro_bits)}）")
        w2 = f"留意{'與'.join(parts)}，評估外資資金動向與台股開盤情緒。"
    else:
        w2 = "留意美股科技股與費城半導體指數盤後表現，評估次一交易日台股開盤跳空與外資動向。"
    w3 = f"追蹤今日強勢的{top_names}續航力道，以及弱勢整理之{bot_names}是否出現止穩訊號。"

    elec_ratio = sectors.get("electronics_ratio_pct")
    top_note = (
        f"資金集中於{top_names}等類股，電子族群成交比重約 {elec_ratio:.1f}%。"
        if elec_ratio is not None
        else f"資金主要流向{top_names}等強勢類股，呈現結構性輪動。"
    )
    bot_note = f"{bot_names}等族群相對承壓整理，需觀察量縮止穩與買盤回流情況。"

    return {
        "source": "local-rule",
        "model": "rule-based-fallback",
        "takeaways": [t1, t2, t3],
        "watchlist": [w1, w2, w3],
        "top_sectors_note": top_note,
        "bottom_sectors_note": bot_note,
    }


def generate_ai_summary(payload: dict[str, Any], skip_ai: bool = False) -> dict[str, Any]:
    """呼叫 Google Gemini API 生成 3 點盤後核心摘要與 3 點明日觀察重點。"""
    if skip_ai:
        return _build_local_rule_summary(payload)

    api_key = os.getenv("GEMINI_API_KEY", "").strip()
    if not api_key:
        print("[提示] 未設定 GEMINI_API_KEY，改用本地規則摘要（設定 .env 後即可啟用 Gemini AI）。")
        return _build_local_rule_summary(payload)

    model_name = os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite").strip() or "gemini-3.5-flash-lite"

    # 僅傳遞純大盤公開統計數字給 Gemini
    facts = {
        "date": payload.get("date"),
        "taiex": payload.get("taiex"),
        "otc": payload.get("otc"),
        "volume": payload.get("volume"),
        "breadth": payload.get("breadth"),
        "institutional": payload.get("institutional"),
        "futures": payload.get("futures"),
        "options": payload.get("options"),
        "international": payload.get("international"),
        "macro": payload.get("macro"),
        "sectors_top": payload.get("sectors", {}).get("top", []),
        "sectors_bottom": payload.get("sectors", {}).get("bottom", []),
        "electronics_ratio_pct": payload.get("sectors", {}).get("electronics_ratio_pct"),
    }

    prompt = (
        "你是一位專業的台股盤後與全球總經市場統計分析師。"
        "請嚴格根據以下當日公開市場數據，用自然流暢的「台灣繁體中文」撰寫：\n"
        "1. takeaways：3 點「盤後核心摘要」（需整合台股指數與量能、三大法人與期貨選擇權籌碼結構、以及盤面廣度與海內外避險情緒）。\n"
        "2. watchlist：3 點「明日觀察重點」（需結合選擇權最大 OI 支撐壓力、美亞股與電子盤期貨動向、以及匯率／10 年期美債／VIX／原物料風向，僅作客觀指標追蹤）。\n"
        "3. top_sectors_note：1 句強勢族群簡評。\n"
        "4. bottom_sectors_note：1 句弱勢族群簡評。\n\n"
        "嚴格規則：\n"
        "- 所有數字必須完全來自下方資料，嚴禁自行編造。\n"
        "- 若某欄位為 null（例如官方 VIX 暫無免驗證資料），請如實略過或註明暫無公開資料，不可臆測。\n"
        "- 解讀變動方向時務必精確：delta_oi_ratio_pct 為正值代表 Put/Call Ratio 較前日「上升」，負值代表「下降」；勿寫反。\n"
        "- 注意「international」與「macro」代表最新可得國際盤報價，解讀時勿與台股歷史收盤混為同一時點。\n"
        "- 僅供客觀盤後資訊摘要，嚴禁給出個股買賣推薦或下單指令。\n\n"
        f"當日市場數據：\n{json.dumps(facts, ensure_ascii=False)}"
    )

    try:
        from google import genai
        from google.genai import types

        client = genai.Client(api_key=api_key)
        response = client.models.generate_content(
            model=model_name,
            contents=prompt,
            config=types.GenerateContentConfig(
                response_mime_type="application/json",
                response_json_schema=MarketSummaryAIResponse.model_json_schema(),
                temperature=0.3,
            ),
        )
        parsed = MarketSummaryAIResponse.model_validate_json(response.text)
        return {
            "source": "gemini",
            "model": model_name,
            "takeaways": parsed.takeaways,
            "watchlist": parsed.watchlist,
            "top_sectors_note": parsed.top_sectors_note,
            "bottom_sectors_note": parsed.bottom_sectors_note,
        }
    except Exception as exc:
        print(f"[警告] Gemini API 呼叫失敗，改用本地規則摘要：{exc}")
        fallback = _build_local_rule_summary(payload)
        fallback["fallback_reason"] = str(exc)[:200]
        return fallback


# ==============================================================================
# 5. 主流程組裝與寫檔
# ==============================================================================

def update_dates_manifest() -> None:
    """更新 data/index.json，供純靜態模式讀取日期清單。"""
    entries: list[dict[str, str]] = []
    for path in DATA_DIR.glob("????-??-??.json"):
        date_str = path.stem
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            weekday = str(data.get("weekday", "")).strip()
        except Exception:
            dt = datetime.strptime(date_str, "%Y-%m-%d").date()
            weekday = WEEKDAY_MAP[dt.weekday()]
        entries.append(
            {
                "date": date_str,
                "weekday": weekday,
                "label": f"{date_str} ({weekday}) 收盤",
            }
        )
    entries.sort(key=lambda x: x["date"], reverse=True)
    _atomic_write_json(
        DATA_DIR / "index.json",
        {
            "updated_at": datetime.now(TAIPEI_TZ).strftime("%Y-%m-%d %H:%M TST"),
            "latest": entries[0]["date"] if entries else None,
            "dates": entries,
        },
    )


def fetch_and_save_single_day(
    session: requests.Session,
    fmtqik_history: list[dict[str, Any]],
    target_date: str,
    is_latest: bool,
    skip_ai: bool = False,
) -> Path:
    """抓取指定交易日完整公開盤後數據、生成摘要並原子寫入 data/YYYY-MM-DD.json。"""
    print(f"正在抓取 {target_date} 台股盤後公開數據...")
    trading_dates = [r["date"] for r in fmtqik_history]
    hist_by_date = {r["date"]: r for r in fmtqik_history}
    today_fmtqik = hist_by_date.get(target_date, {})

    # 1. 加權指數區間與 MI_INDEX
    taiex_range = fetch_twse_taiex_range(session, target_date)
    time.sleep(0.25)
    mi_data = fetch_twse_mi_index(session, target_date)

    taiex_close = today_fmtqik.get("close")
    taiex_chg = today_fmtqik.get("change")
    taiex_chg_pct = None
    if mi_data["taiex_from_index"]:
        taiex_close = mi_data["taiex_from_index"]["close"]
        taiex_chg = mi_data["taiex_from_index"]["change"]
        taiex_chg_pct = mi_data["taiex_from_index"]["change_pct"]
    elif taiex_close is not None and taiex_chg is not None:
        prev_c = taiex_close - taiex_chg
        if prev_c > 0:
            taiex_chg_pct = round(taiex_chg / prev_c * 100, 2)

    # 2. 成交金額與較 20 日均量增減%
    twse_turnover = today_fmtqik.get("turnover_billion")
    ma20_turnover = None
    vs_ma20_pct = None
    if target_date in trading_dates:
        ti = trading_dates.index(target_date)
        # 使用不含當日之前 20 個交易日（或有幾日取幾日）計算基準均量
        prior_20 = fmtqik_history[max(0, ti - 20) : ti]
        if len(prior_20) >= 5 and twse_turnover is not None:
            ma20_turnover = round(sum(r["turnover_billion"] for r in prior_20) / len(prior_20), 2)
            if ma20_turnover > 0:
                vs_ma20_pct = round((twse_turnover - ma20_turnover) / ma20_turnover * 100, 1)

    # 3. 三大法人現貨買賣超（含近 5 日累計與連續天數）
    inst_data = build_institutional_flows(session, trading_dates, target_date)

    # 4. 櫃買中心數據
    tpex_data = fetch_tpex_summary(session, target_date, is_latest=is_latest)

    # 5. 上市櫃漲跌家數合併
    twse_b = mi_data["breadth"]
    tpex_b = tpex_data["breadth"]
    up_cnt = (twse_b["up"] if twse_b["valid"] else 0) + (tpex_b["up"] if tpex_b["valid"] else 0)
    flat_cnt = (twse_b["flat"] if twse_b["valid"] else 0) + (tpex_b["flat"] if tpex_b["valid"] else 0)
    down_cnt = (twse_b["down"] if twse_b["valid"] else 0) + (tpex_b["down"] if tpex_b["valid"] else 0)
    limit_up = twse_b["limit_up"] + tpex_b["limit_up"]
    limit_down = twse_b["limit_down"] + tpex_b["limit_down"]
    ad_ratio = round(up_cnt / down_cnt, 2) if down_cnt > 0 else None

    breadth_scope = "上市＋上櫃" if (twse_b["valid"] and tpex_b["valid"]) else ("僅上市" if twse_b["valid"] else "僅上櫃")
    if not twse_b["valid"] and not tpex_b["valid"]:
        breadth_scope = "尚無資料"

    # 6. 期交所期貨未平倉與小台指散戶多空比
    futures_data = fetch_taifex_futures(session, target_date)

    # 7. 台指選擇權衍生品與波動率（PCR、三大法人 TXO、Max OI、TAIFEX VIX）
    print("  ↳ 正在抓取選擇權衍生品指標（PCR / TXO 法人 / Max OI / VIX）...")
    options_data = fetch_taifex_options(session, target_date, is_latest=is_latest)

    # 8. 國際主要股市、電子盤期貨與總經風向球（僅於最新交易日抓取即時快照，避免歷史 backfill 混用）
    if is_latest:
        print("  ↳ 正在抓取國際股市、美股電子盤與匯率／美債／原物料...")
        international_data, macro_data = fetch_international_and_macro(session)
    else:
        international_data = {"updated_at": None, "us_spot": [], "us_futures": [], "asia": []}
        macro_data = {"updated_at": None, "items": []}

    dt = datetime.strptime(target_date, "%Y-%m-%d").date()
    weekday = WEEKDAY_MAP[dt.weekday()]
    updated_at = datetime.now(TAIPEI_TZ).strftime("%Y-%m-%d %H:%M TST")

    payload: dict[str, Any] = {
        "schema_version": "2.0",
        "date": target_date,
        "weekday": weekday,
        "updated_at": updated_at,
        "data_sources": ["TWSE", "TPEx", "TAIFEX", "FinMind", "YahooFinance"],
        "taiex": {
            "close": round(taiex_close, 2) if taiex_close is not None else None,
            "change": round(taiex_chg, 2) if taiex_chg is not None else None,
            "change_pct": round(taiex_chg_pct, 2) if taiex_chg_pct is not None else None,
            "open": taiex_range.get("open"),
            "high": taiex_range.get("high"),
            "low": taiex_range.get("low"),
        },
        "otc": {
            "close": tpex_data["close"],
            "change": tpex_data["change"],
            "change_pct": tpex_data["change_pct"],
            "high": tpex_data["high"],
            "low": tpex_data["low"],
        },
        "volume": {
            "twse_billion": round(twse_turnover, 2) if twse_turnover is not None else None,
            "twse_ma20_billion": ma20_turnover,
            "vs_ma20_pct": vs_ma20_pct,
            "tpex_billion": tpex_data["turnover_billion"],
        },
        "breadth": {
            "scope": breadth_scope,
            "up": up_cnt if (twse_b["valid"] or tpex_b["valid"]) else None,
            "flat": flat_cnt if (twse_b["valid"] or tpex_b["valid"]) else None,
            "down": down_cnt if (twse_b["valid"] or tpex_b["valid"]) else None,
            "limit_up": limit_up if (twse_b["valid"] or tpex_b["valid"]) else None,
            "limit_down": limit_down if (twse_b["valid"] or tpex_b["valid"]) else None,
            "ad_ratio": ad_ratio,
            "twse_up": twse_b["up"] if twse_b["valid"] else None,
            "twse_down": twse_b["down"] if twse_b["valid"] else None,
            "tpex_up": tpex_b["up"] if tpex_b["valid"] else None,
            "tpex_down": tpex_b["down"] if tpex_b["valid"] else None,
        },
        "institutional": inst_data,
        "futures": futures_data,
        "options": options_data,
        "international": international_data,
        "macro": macro_data,
        "sectors": {
            "top": mi_data["sectors_top"],
            "bottom": mi_data["sectors_bottom"],
            "electronics_ratio_pct": mi_data["electronics_ratio_pct"],
            "top_note": "",
            "bottom_note": "",
        },
    }

    ai_result = generate_ai_summary(payload, skip_ai=skip_ai)
    payload["sectors"]["top_note"] = ai_result.get("top_sectors_note", "")
    payload["sectors"]["bottom_note"] = ai_result.get("bottom_sectors_note", "")
    payload["ai_summary"] = {
        "source": ai_result.get("source"),
        "model": ai_result.get("model"),
        "takeaways": ai_result.get("takeaways", []),
        "watchlist": ai_result.get("watchlist", []),
    }

    out_path = DATA_DIR / f"{target_date}.json"
    _atomic_write_json(out_path, payload)
    update_dates_manifest()
    print(f"[完成] 已儲存 {out_path.name}（摘要來源：{ai_result.get('source')}）")
    return out_path


def main() -> int:
    _load_env()
    parser = argparse.ArgumentParser(description="抓取台股盤後公開數據並生成 AI 核心摘要")
    parser.add_argument("--date", help="指定交易日 YYYY-MM-DD（遇休市自動採用最近前交易日）")
    parser.add_argument("--skip-ai", action="store_true", help="跳過 Gemini API，使用本地規則摘要")
    parser.add_argument("--backfill", type=int, default=1, help="抓取最近 N 個交易日（預設 1，最多 10）")
    parser.add_argument("--skip-indices", action="store_true", help="跳過更新 8 檔核心指數近 10 年歷史日線")
    parser.add_argument("--rebuild-indices", action="store_true", help="強制重抓 8 檔核心指數完整近 10 年歷史日線")
    args = parser.parse_args()

    DATA_DIR.mkdir(parents=True, exist_ok=True)
    today_tw = datetime.now(TAIPEI_TZ).date()
    end_dt = today_tw
    if args.date:
        try:
            end_dt = datetime.strptime(args.date, "%Y-%m-%d").date()
        except ValueError:
            print("日期格式錯誤，請使用 YYYY-MM-DD。", file=sys.stderr)
            return 1

    session = _create_session()
    fmtqik_history = fetch_twse_fmtqik_history(session, end_dt)
    if not fmtqik_history:
        print("[錯誤] 無法從 TWSE 取得任何交易日歷史資料，請確認網路連線後重試。", file=sys.stderr)
        return 1

    available_dates = [r["date"] for r in fmtqik_history]
    count = max(1, min(10, args.backfill))
    target_dates = available_dates[-count:]
    latest_date = available_dates[-1]

    for d in target_dates:
        fetch_and_save_single_day(
            session=session,
            fmtqik_history=fmtqik_history,
            target_date=d,
            is_latest=(d == latest_date),
            skip_ai=args.skip_ai,
        )
        if len(target_dates) > 1:
            time.sleep(0.5)

    # 同步增量更新 8 檔核心指數近 10 年歷史日線（供 PWA「歷年趨勢與比較」分頁使用）
    if not args.skip_indices:
        try:
            update_indices_history(session, end_dt=end_dt, force_rebuild=args.rebuild_indices)
        except Exception as exc:
            print(f"[警告] 更新指數歷史日線時發生錯誤（不影響今日盤後總結產出）：{exc}")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
