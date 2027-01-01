"""
每日盤後大盤總結 — 訊息排版與 LINE / Telegram 推播模組 (notifier.py)
====================================================================

隱私與安全規範：
1. 僅推播純大盤公開統計數據與 AI 盤後摘要，嚴禁包含任何個人庫存、損益或下單資訊。
2. 所有 Token / 金鑰一律由環境變數或同目錄 `.env` 讀取，嚴禁寫死或於日誌中印出。
3. 支援 `NOTIFY_TEST_MODE=true` 測試模式，在不對外發送的前提下完整預覽排版結果。
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any

import requests
from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"


def load_local_env() -> None:
    """依序從本資料夾及上層目錄載入 `.env`（相對路徑，優先權由近至遠，不覆蓋既有系統環境變數）。"""
    for candidate in (
        BASE_DIR / ".env",
        BASE_DIR.parent / ".env",
        BASE_DIR.parent.parent / ".env",
    ):
        if candidate.exists():
            load_dotenv(candidate, override=False)


def _is_truthy(value: str | None, default: bool = False) -> bool:
    if value is None or value.strip() == "":
        return default
    return value.strip().lower() in {"1", "true", "yes", "on", "y"}


def _fmt_signed(val: float | None, decimals: int = 2, suffix: str = "") -> str:
    if val is None:
        return "N/A"
    sign = "+" if val > 0 else ""
    return f"{sign}{val:,.{decimals}f}{suffix}"


def format_market_message(payload: dict[str, Any]) -> str:
    """將單日盤後 JSON 整理為適合手機 LINE / Telegram 閱讀的純文字訊息。"""
    date_str = payload.get("date", "未知日期")
    weekday = payload.get("weekday", "")
    header_date = f"{date_str} ({weekday})" if weekday else date_str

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
    ai = payload.get("ai_summary", {})

    lines: list[str] = [
        f"📊 【台股盤後大盤總結】{header_date}",
        "━━━━━━━━━━━━━━━━━━",
    ]

    # 大盤核心
    taiex_close = f"{taiex['close']:,.2f}" if taiex.get("close") is not None else "N/A"
    taiex_chg = (
        f"{_fmt_signed(taiex.get('change'), 2)} ({_fmt_signed(taiex.get('change_pct'), 2, '%')})"
        if taiex.get("change") is not None
        else "N/A"
    )
    lines.append(f"• 加權指數：{taiex_close}｜{taiex_chg}")
    if taiex.get("low") is not None and taiex.get("high") is not None:
        lines.append(f"  區間：{taiex['low']:,.2f} – {taiex['high']:,.2f}")

    otc_close = f"{otc['close']:,.2f}" if otc.get("close") is not None else "N/A"
    otc_chg = (
        f"{_fmt_signed(otc.get('change'), 2)} ({_fmt_signed(otc.get('change_pct'), 2, '%')})"
        if otc.get("change") is not None
        else "N/A"
    )
    lines.append(f"• 櫃買指數：{otc_close}｜{otc_chg}")

    twse_amt = f"{vol['twse_billion']:,.1f} 億" if vol.get("twse_billion") is not None else "N/A"
    vol_delta = (
        f"（較20日均量 {_fmt_signed(vol.get('vs_ma20_pct'), 1, '%')}）"
        if vol.get("vs_ma20_pct") is not None
        else ""
    )
    tpex_amt = f"{vol['tpex_billion']:,.1f} 億" if vol.get("tpex_billion") is not None else "N/A"
    lines.append(f"• 成交金額：上市 {twse_amt}{vol_delta}｜櫃買 {tpex_amt}")

    ad_ratio = f"{breadth['ad_ratio']:.2f}" if breadth.get("ad_ratio") is not None else "N/A"
    lines.append(
        f"• 漲跌家數：漲 {breadth.get('up', 'N/A')} / 平 {breadth.get('flat', 'N/A')} / 跌 {breadth.get('down', 'N/A')}（騰落比 {ad_ratio}）"
    )

    # 法人與期貨
    lines.append("")
    lines.append("🏦 法人籌碼與期貨")
    total_inst = inst.get("total_billion")
    lines.append(f"• 三大法人合計：{_fmt_signed(total_inst, 2, ' 億')}")
    for row in inst.get("items", []):
        name = row.get("name", "")
        today_val = _fmt_signed(row.get("today_billion"), 2, " 億")
        five_val = _fmt_signed(row.get("five_day_billion"), 2, " 億")
        streak = row.get("streak", "")
        lines.append(f"  - {name}：{today_val}（5日 {five_val}｜{streak}）")

    tx_f = futures.get("tx_foreign", {})
    tx_t = futures.get("tx_trust", {})
    mtx_r = futures.get("mtx_retail_ratio", {})
    if tx_f.get("net_oi") is not None:
        lines.append(
            f"• 外資台指期淨OI：{tx_f['net_oi']:+,} 口（較前日 {_fmt_signed(tx_f.get('delta_oi'), 0)}）"
        )
    if tx_t.get("net_oi") is not None:
        lines.append(
            f"• 投信台指期淨OI：{tx_t['net_oi']:+,} 口（較前日 {_fmt_signed(tx_t.get('delta_oi'), 0)}）"
        )
    if mtx_r.get("ratio_pct") is not None:
        lines.append(
            f"• 小台散戶多空比：{_fmt_signed(mtx_r.get('ratio_pct'), 2, '%')}（較前日 {_fmt_signed(mtx_r.get('delta_pct'), 2, '%')}）"
        )

    # 選擇權關鍵指標（精簡手機排版）
    pcr = options.get("put_call_ratio", {})
    txo_inst = options.get("txo_institutional", {})
    max_oi = options.get("max_oi", {})
    tw_vix = options.get("vix", {})
    opt_lines: list[str] = []
    if pcr.get("oi_ratio_pct") is not None:
        delta_txt = f"（{_fmt_signed(pcr.get('delta_oi_ratio_pct'), 2, '%')}）" if pcr.get("delta_oi_ratio_pct") is not None else ""
        opt_lines.append(f"• P/C Ratio：{pcr['oi_ratio_pct']:.2f}%{delta_txt}")
    txo_f = txo_inst.get("foreign", {})
    txo_d = txo_inst.get("dealer", {})
    if txo_f.get("net_oi") is not None or txo_d.get("net_oi") is not None:
        f_txt = f"外資 {txo_f['net_oi']:+,}口({_fmt_signed(txo_f.get('net_value_billion'), 2, '億')})" if txo_f.get("net_oi") is not None else "外資 N/A"
        d_txt = f"自營 {txo_d['net_oi']:+,}口({_fmt_signed(txo_d.get('net_value_billion'), 2, '億')})" if txo_d.get("net_oi") is not None else "自營 N/A"
        opt_lines.append(f"• TXO法人：{f_txt}｜{d_txt}")
    max_w = max_oi.get("weekly") or {}
    if max_w.get("put_strike") and max_w.get("call_strike"):
        opt_lines.append(f"• 週選({max_w.get('contract', '')}) MaxOI：支撐 {max_w['put_strike']:,}／壓力 {max_w['call_strike']:,}")
    if tw_vix.get("close") is not None:
        v_delta = f"（{_fmt_signed(tw_vix.get('delta'), 2)}）" if tw_vix.get("delta") is not None else ""
        opt_lines.append(f"• 台指 VIX：{tw_vix['close']:.2f}{v_delta}")
    if opt_lines:
        lines.append("")
        lines.append("🎯 台指選擇權結構")
        lines.extend(opt_lines)

    # 國際股市與總經風向（精簡手機排版）
    us_spot = [x for x in intl.get("us_spot", []) if x.get("change_pct") is not None]
    us_fut = [x for x in intl.get("us_futures", []) if x.get("change_pct") is not None]
    asia = [x for x in intl.get("asia", []) if x.get("change_pct") is not None]
    macro_items = macro.get("items", [])
    twd = next((x for x in macro_items if x.get("symbol") == "TWD=X" and x.get("price") is not None), None)
    tnx = next((x for x in macro_items if x.get("symbol") == "^TNX" and x.get("price") is not None), None)
    us_vix = next((x for x in macro_items if x.get("symbol") == "^VIX" and x.get("price") is not None), None)
    global_lines: list[str] = []
    if us_spot:
        global_lines.append(
            "• 美股：" + "｜".join(f"{x['name'].replace('標普 500','S&P').replace('那斯達克','NQ').replace('費城半導體','費半')} {_fmt_signed(x.get('change_pct'), 2, '%')}" for x in us_spot)
        )
    if us_fut:
        global_lines.append(
            "• 電子盤：" + "｜".join(f"{x['name'].replace('小那斯達克期貨','小那').replace('E-mini 標普 500 期貨','小標')} {_fmt_signed(x.get('change_pct'), 2, '%')}" for x in us_fut)
        )
    if asia:
        global_lines.append(
            "• 亞股：" + "｜".join(f"{x['name'].replace('韓國 KOSPI','韓股').replace('日經 225','日經')} {_fmt_signed(x.get('change_pct'), 2, '%')}" for x in asia)
        )
    fx_bits: list[str] = []
    if twd:
        fx_bits.append(f"台幣 {twd['price']:.3f} ({_fmt_signed(twd.get('change_pct'), 2, '%')})")
    if tnx:
        fx_bits.append(f"美債10Y {tnx['price']:.3f}%")
    if us_vix:
        fx_bits.append(f"VIX {us_vix['price']:.2f}")
    if fx_bits:
        global_lines.append("• 匯債：" + "｜".join(fx_bits))
    if global_lines:
        lines.append("")
        lines.append("🌏 國際股市與匯債")
        lines.extend(global_lines)

    # 類股
    top_sectors = sectors.get("top", [])
    bottom_sectors = sectors.get("bottom", [])
    if top_sectors or bottom_sectors:
        lines.append("")
        if top_sectors:
            top_txt = "、".join(
                f"{s.get('name', '')} {_fmt_signed(s.get('change_pct'), 2, '%')}"
                for s in top_sectors[:4]
            )
            lines.append(f"🔥 強勢族群：{top_txt}")
        if bottom_sectors:
            bot_txt = "、".join(
                f"{s.get('name', '')} {_fmt_signed(s.get('change_pct'), 2, '%')}"
                for s in bottom_sectors[:4]
            )
            lines.append(f"❄️ 弱勢族群：{bot_txt}")

    # AI 核心摘要
    takeaways = ai.get("takeaways", [])
    watchlist = ai.get("watchlist", [])
    if takeaways:
        lines.append("")
        lines.append("💡 盤後核心摘要")
        for idx, item in enumerate(takeaways[:3], start=1):
            lines.append(f"{idx}. {item}")

    if watchlist:
        lines.append("")
        lines.append("👀 明日觀察重點")
        for idx, item in enumerate(watchlist[:3], start=1):
            lines.append(f"{idx}. {item}")

    updated_at = payload.get("updated_at", "")
    lines.append("")
    lines.append(f"⏱ 更新時間：{updated_at}")
    lines.append("※ 本訊息僅供公開盤後市場資訊參考，不含任何個股推薦或下單建議。")
    return "\n".join(lines)


def send_telegram(message: str, token: str, chat_id: str, timeout: int = 15) -> dict[str, Any]:
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    resp = requests.post(
        url,
        json={
            "chat_id": chat_id,
            "text": message,
            "disable_web_page_preview": True,
        },
        timeout=timeout,
    )
    ok = resp.status_code == 200 and resp.json().get("ok", False)
    return {
        "channel": "telegram",
        "ok": ok,
        "status_code": resp.status_code,
        "detail": "發送成功" if ok else f"發送失敗 (HTTP {resp.status_code})",
    }


def send_line_messaging(
    message: str, channel_access_token: str, target_id: str, timeout: int = 15
) -> dict[str, Any]:
    url = "https://api.line.me/v2/bot/message/push"
    resp = requests.post(
        url,
        headers={
            "Authorization": f"Bearer {channel_access_token}",
            "Content-Type": "application/json",
        },
        json={
            "to": target_id,
            "messages": [{"type": "text", "text": message[:4900]}],
        },
        timeout=timeout,
    )
    ok = 200 <= resp.status_code < 300
    return {
        "channel": "line_messaging",
        "ok": ok,
        "status_code": resp.status_code,
        "detail": "發送成功" if ok else f"發送失敗 (HTTP {resp.status_code})",
    }


def send_line_notify(
    message: str, notify_token: str, endpoint: str, timeout: int = 15
) -> dict[str, Any]:
    resp = requests.post(
        endpoint,
        headers={"Authorization": f"Bearer {notify_token}"},
        data={"message": "\n" + message},
        timeout=timeout,
    )
    ok = 200 <= resp.status_code < 300
    return {
        "channel": "line_notify",
        "ok": ok,
        "status_code": resp.status_code,
        "detail": "發送成功" if ok else f"發送失敗 (HTTP {resp.status_code})",
    }


def dispatch_summary_notification(
    payload: dict[str, Any], force_test_mode: bool | None = None
) -> dict[str, Any]:
    """依 `.env` 設定推播盤後摘要至 Telegram / LINE，或於測試模式回傳預覽。"""
    load_local_env()
    message = format_market_message(payload)

    env_test_mode = _is_truthy(os.getenv("NOTIFY_TEST_MODE"), default=True)
    test_mode = env_test_mode if force_test_mode is None else force_test_mode

    tg_token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    tg_chat_id = os.getenv("TELEGRAM_CHAT_ID", "").strip()
    line_access_token = os.getenv("LINE_CHANNEL_ACCESS_TOKEN", "").strip()
    line_target_id = (
        os.getenv("LINE_TARGET_USER_ID", "").strip()
        or os.getenv("LINE_USER_ID", "").strip()
    )
    line_notify_token = os.getenv("LINE_NOTIFY_TOKEN", "").strip()
    line_notify_endpoint = (
        os.getenv("LINE_NOTIFY_ENDPOINT", "https://notify-api.line.me/api/notify").strip()
        or "https://notify-api.line.me/api/notify"
    )

    configured_channels: list[str] = []
    if tg_token and tg_chat_id:
        configured_channels.append("telegram")
    if line_access_token and line_target_id:
        configured_channels.append("line_messaging")
    if line_notify_token:
        configured_channels.append("line_notify")

    if test_mode or not configured_channels:
        reason = (
            "目前為測試模式 (NOTIFY_TEST_MODE=true)，未實際對外發送。"
            if test_mode
            else "尚未在 .env 設定 Telegram 或 LINE 推播金鑰，已自動切換為預覽模式。"
        )
        return {
            "ok": True,
            "test_mode": True,
            "date": payload.get("date"),
            "configured_channels": configured_channels,
            "results": [],
            "notice": reason,
            "preview": message,
        }

    results: list[dict[str, Any]] = []
    if tg_token and tg_chat_id:
        try:
            results.append(send_telegram(message, tg_token, tg_chat_id))
        except Exception as exc:
            results.append({"channel": "telegram", "ok": False, "detail": f"連線例外：{exc}"})

    if line_access_token and line_target_id:
        try:
            results.append(send_line_messaging(message, line_access_token, line_target_id))
        except Exception as exc:
            results.append({"channel": "line_messaging", "ok": False, "detail": f"連線例外：{exc}"})

    if line_notify_token:
        try:
            results.append(send_line_notify(message, line_notify_token, line_notify_endpoint))
        except Exception as exc:
            results.append({"channel": "line_notify", "ok": False, "detail": f"連線例外：{exc}"})

    all_ok = all(r.get("ok", False) for r in results)
    any_ok = any(r.get("ok", False) for r in results)
    return {
        "ok": any_ok,
        "all_ok": all_ok,
        "test_mode": False,
        "date": payload.get("date"),
        "configured_channels": configured_channels,
        "results": results,
        "preview": message,
    }


def _find_latest_json() -> Path | None:
    files = sorted(
        p for p in DATA_DIR.glob("????-??-??.json") if p.is_file()
    )
    return files[-1] if files else None


def main() -> int:
    parser = argparse.ArgumentParser(description="盤後大盤總結推播工具 (LINE / Telegram)")
    parser.add_argument("--date", help="指定交易日 YYYY-MM-DD（預設最新一筆）")
    parser.add_argument("--test", action="store_true", help="強制以測試模式預覽排版文字")
    parser.add_argument("--send", action="store_true", help="強制依 .env 金鑰實際發送（忽略預設測試旗標）")
    args = parser.parse_args()

    target = DATA_DIR / f"{args.date}.json" if args.date else _find_latest_json()
    if not target or not target.exists():
        print("找不到可用的盤後資料檔，請先執行 fetch_market_summary.py。", file=sys.stderr)
        return 1

    payload = json.loads(target.read_text(encoding="utf-8"))
    force_test: bool | None = True if args.test else (False if args.send else None)
    result = dispatch_summary_notification(payload, force_test_mode=force_test)

    if result.get("test_mode"):
        print(f"【測試預覽模式】{result.get('notice', '')}")
        print("-" * 40)
        print(result["preview"])
        print("-" * 40)
        return 0

    for item in result.get("results", []):
        status = "成功" if item.get("ok") else "失敗"
        print(f"[{item.get('channel')}] {status}：{item.get('detail')}")
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
