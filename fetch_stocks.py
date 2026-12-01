import json
import os
import re
import time
import urllib3
from datetime import datetime, timedelta, timezone
import requests
import pandas as pd
import yfinance as yf

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

TW_TZ = timezone(timedelta(hours=8))
DATA_FILE = "data.json"
MAX_HISTORY_DAYS = 5

# 經典動能突破門檻 (TW / US 專用)
MIN_GAIN_PCT = 8.5
MIN_VOL_RATIO = 1.8

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Accept": "application/json, text/plain, */*",
    "Referer": "https://www.twse.com.tw/"
}


def load_existing_data():
    if os.path.exists(DATA_FILE):
        try:
            with open(DATA_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
                for key in ["TW", "US", "RS"]:
                    if key not in data or not isinstance(data[key], list):
                        data[key] = []
                return data
        except Exception as e:
            print(f"[Warn] 讀取舊有 data.json 失敗，將建立新檔: {e}")
    return {"TW": [], "US": [], "RS": [], "lastUpdated": ""}


def parse_float(val_str):
    if val_str is None:
        return None
    s = str(val_str).replace(",", "").replace("+", "").strip()
    if s in ["", "--", "---", "N/A", "X"]:
        return None
    try:
        return float(s)
    except ValueError:
        return None


def fetch_twse_by_date(target_dt):
    """
    向證交所 MI_INDEX 抓取指定日期之已結算盤後總表，並嚴格核對回傳日期戳記
    """
    now_tw = datetime.now(TW_TZ)
    # 嚴格防呆：若目標為今日，必須在台灣時間 14:35 盤後結算完成後才允許抓取今日
    if target_dt.date() == now_tw.date():
        if now_tw.hour < 14 or (now_tw.hour == 14 and now_tw.minute < 35):
            print(f"[Info] 目前時間 {now_tw.strftime('%H:%M')} 尚未達 14:35 盤後結算，跳過今日 ({target_dt.strftime('%Y-%m-%d')})。")
            return None

    date_str = target_dt.strftime("%Y%m%d")
    display_date = target_dt.strftime("%Y-%m-%d")
    url = f"https://www.twse.com.tw/rwd/zh/afterTrading/MI_INDEX?response=json&date={date_str}&type=ALLBUT0999"

    try:
        resp = requests.get(url, headers=HEADERS, timeout=15, verify=False)
        if resp.status_code != 200:
            return None
        payload = resp.json()
        if payload.get("stat") != "OK":
            return None

        # 【關鍵防呆】核對證交所回傳的實際資料日期是否與請求日期完全一致
        returned_date = str(payload.get("date", "")).strip()
        if returned_date != date_str:
            print(f"[Warn] 證交所回傳日期 ({returned_date}) 與請求日期 ({date_str}) 不符，拒絕寫入重複舊價。")
            return None

        index_close = None
        index_change = None
        index_pct = None
        tables = payload.get("tables", [])
        for tbl in tables:
            title = tbl.get("title", "")
            if "價格指數" in title or "大盤統計資訊" in title:
                for row in tbl.get("data", []):
                    if len(row) >= 5 and "發行量加權股價指數" in str(row[0]):
                        index_close = parse_float(row[1])
                        sign = -1 if "-" in str(row[2]) else 1
                        diff_val = parse_float(row[3])
                        pct_val = parse_float(row[4])
                        if diff_val is not None:
                            index_change = round(sign * abs(diff_val), 2)
                        if pct_val is not None:
                            index_pct = round(sign * abs(pct_val), 2)
                        break

        stocks = {}
        for tbl in tables:
            fields = tbl.get("fields", [])
            if "證券代號" in fields and "收盤價" in fields:
                idx_code = fields.index("證券代號")
                idx_name = fields.index("證券名稱")
                idx_vol = fields.index("成交股數")
                idx_close = fields.index("收盤價")
                idx_sign = fields.index("漲跌(+/-)") if "漲跌(+/-)" in fields else -1
                idx_diff = fields.index("漲跌價差") if "漲跌價差" in fields else -1

                for row in tbl.get("data", []):
                    code = str(row[idx_code]).strip()
                    # 嚴格限定 4 碼純上市普通股 (排除 00xx ETF、權證、上櫃、興櫃)
                    if not re.match(r"^[1-9]\d{3}$", code):
                        continue
                    close_p = parse_float(row[idx_close])
                    vol_shares = parse_float(row[idx_vol])
                    if close_p is None or close_p <= 0 or vol_shares is None:
                        continue

                    diff_p = parse_float(row[idx_diff]) if idx_diff >= 0 else 0.0
                    if diff_p is None:
                        diff_p = 0.0
                    if idx_sign >= 0 and "-" in str(row[idx_sign]):
                        diff_p = -abs(diff_p)

                    prev_close = close_p - diff_p
                    pct = round((diff_p / prev_close) * 100, 2) if prev_close > 0 else 0.0
                    vol_lots = int(vol_shares // 1000)

                    stocks[code] = {
                        "code": code,
                        "name": str(row[idx_name]).strip(),
                        "close": round(close_p, 2),
                        "change": round(diff_p, 2),
                        "changePct": pct,
                        "volumeLots": vol_lots
                    }

        if len(stocks) > 500:
            print(f"[Info] 成功取得證交所 {display_date} 官方已結算總表，共 {len(stocks)} 檔純上市股票。")
            return {
                "date": display_date,
                "indexClose": index_close or 0.0,
                "indexChange": index_change or 0.0,
                "indexPct": index_pct or 0.0,
                "stocks": stocks
            }
    except Exception as e:
        print(f"[Warn] 探測 {display_date} 證交所資料異常: {e}")

    return None


def calculate_fundamental_valuation(ticker_symbol, current_price):
    """
    專供【潛力股】使用的財報 EPS 量化估值引擎 (PE Band 15~22x + PEG 成長檢驗)
    """
    try:
        tk = yf.Ticker(ticker_symbol)
        info = tk.info or {}
        forward_eps = info.get("forwardEps") or info.get("trailingEps")
        earnings_growth = info.get("earningsQuarterlyGrowth") or info.get("earningsGrowth")

        if not forward_eps or forward_eps <= 0:
            return None

        pe_ratio = round(current_price / forward_eps, 1)
        fair_low = round(forward_eps * 15.0, 1)
        fair_high = round(forward_eps * 22.0, 1)

        growth_pct = round(earnings_growth * 100, 1) if earnings_growth and earnings_growth > 0 else 18.0
        peg_ratio = round(pe_ratio / growth_pct, 2) if growth_pct > 0 else 9.99

        if pe_ratio <= 22.0 and peg_ratio <= 1.0:
            grade = "S (低估高成長)"
            verdict = f"動態 PE {pe_ratio}x 處於合理價值區，PEG {peg_ratio} 具安全邊際"
        elif pe_ratio <= 28.0 and peg_ratio <= 1.35:
            grade = "A (合理成長區)"
            verdict = f"動態 PE {pe_ratio}x 尚在成長軌道，可沿頸線回踩佈局"
        else:
            grade = "C (高估值過熱)"
            verdict = f"動態 PE 偏高 ({pe_ratio}x / PEG {peg_ratio})，不符合低估值安全邊際"

        return {
            "forwardEps": round(forward_eps, 2),
            "peRatio": pe_ratio,
            "pegRatio": peg_ratio,
            "fairValueRange": f"{fair_low} ~ {fair_high} 元 (15~22x PE)",
            "grade": grade,
            "verdict": verdict
        }
    except Exception:
        return None


def evaluate_tw_momentum(stock_info, trade_date):
    """
    🇹🇼 台股經典突破策略 (純技術面：日漲幅 >= 8.5%、放量 >= 1.8倍、均線多頭、斐波38.2%回踩 + 停利測幅)
    """
    code = stock_info["code"]
    ticker_str = f"{code}.TW"
    try:
        df = yf.Ticker(ticker_str).history(period="3mo")
        if df is None or len(df) < 22:
            return None

        hist = df[df.index.strftime("%Y-%m-%d") < trade_date]
        if len(hist) < 20:
            return None

        close_p = stock_info["close"]
        vol_lots = stock_info["volumeLots"]
        avg_vol_5 = (hist["Volume"].tail(5).mean()) / 1000.0
        if avg_vol_5 <= 0:
            return None
        vol_ratio = round(vol_lots / avg_vol_5, 2)
        if vol_ratio < MIN_VOL_RATIO:
            return None

        ma5 = hist["Close"].tail(5).mean()
        ma10 = hist["Close"].tail(10).mean()
        ma20 = hist["Close"].tail(20).mean()
        ma20_prev = hist["Close"].iloc[-21:-1].mean()

        if not (close_p > ma5 and ma5 > ma10 and ma10 > ma20 and ma20 >= ma20_prev):
            return None

        box_high = round(float(hist["High"].tail(20).max()), 2)
        box_low = round(float(hist["Low"].tail(20).min()), 2)
        if close_p <= box_high:
            return None

        swing_range = max(close_p - box_low, close_p * 0.08)
        fib_382 = round(close_p - swing_range * 0.382, 1)
        fib_618 = round(close_p - swing_range * 0.618, 1)
        entry_low = round(fib_382 * 0.99, 1)
        entry_high = round(fib_382 * 1.02, 1)

        tp1 = round(close_p + swing_range * 0.382, 1)
        tp2 = round(box_high + (box_high - box_low), 1)

        return {
            "code": code,
            "name": stock_info["name"],
            "market": "上市 (TWSE)",
            "close": close_p,
            "changePct": stock_info["changePct"],
            "volumeLots": vol_lots,
            "volRatio": vol_ratio,
            "maStructure": "5MA > 10MA > 20MA 強勢多頭排列，20MA 向上",
            "breakoutDetail": f"20 交易日箱型動能突破 (平台 {box_low} ~ {box_high})",
            "entryZone": f"{entry_low} ~ {entry_high} (核心 {fib_382})",
            "entryLow": entry_low,
            "entryHigh": entry_high,
            "stopLoss": fib_618,
            "targetPrice": f"第一停利 {tp1} 元 / 第二停利 {tp2} 元 (或跌破 5MA 移動停利)",
            "score": min(100, int(85 + vol_ratio * 3)),
            "forbidReason": f"剛大漲 ≥8.5% 嚴禁追高；若跌破斐波 61.8% ({fib_618}) 結構失效嚴禁抄底"
        }
    except Exception:
        return None


def evaluate_rs_potential(stock_info, trade_date):
    """
    🔥 潛力股策略 (100% 純上市 TWSE × 財報 EPS / PE Band / PEG 雙重驗證 × 提前佈局)
    """
    code = stock_info["code"]
    ticker_str = f"{code}.TW"
    try:
        close_p = stock_info["close"]
        val = calculate_fundamental_valuation(ticker_str, close_p)
        if not val or val["peRatio"] > 28.0 or val["pegRatio"] > 1.35:
            return None

        df = yf.Ticker(ticker_str).history(period="3mo")
        if df is None or len(df) < 22:
            return None

        hist = df[df.index.strftime("%Y-%m-%d") < trade_date]
        if len(hist) < 20:
            return None

        vol_lots = stock_info["volumeLots"]
        avg_vol_5 = (hist["Volume"].tail(5).mean()) / 1000.0
        if avg_vol_5 <= 0:
            return None
        vol_ratio = round(vol_lots / avg_vol_5, 2)
        if vol_ratio < 1.3:
            return None

        ma20 = hist["Close"].tail(20).mean()
        ma60 = hist["Close"].tail(60).mean() if len(hist) >= 60 else ma20
        if not (close_p > ma20 and close_p >= ma60):
            return None

        box_high = round(float(hist["High"].tail(20).max()), 2)
        box_low = round(float(hist["Low"].tail(20).min()), 2)
        if close_p < box_high * 0.99:
            return None

        entry_low = round(box_high * 0.985, 1)
        entry_high = round(box_high * 1.015, 1)
        stop_loss = round(box_high * 0.95, 1)
        tp1 = round(val["forwardEps"] * 22.0, 1)
        tp2 = round(max(tp1 * 1.12, box_high + (box_high - box_low)), 1)

        return {
            "code": code,
            "name": stock_info["name"],
            "market": "上市 (TWSE)",
            "close": close_p,
            "changePct": stock_info["changePct"],
            "volumeLots": vol_lots,
            "volRatio": vol_ratio,
            "valuation": val,
            "maStructure": "守穩月線 (20MA) 與季線 (60MA)，相對大盤抗跌領先發動",
            "breakoutDetail": f"提前突破 20 日頸線壓力 {box_high} 元 (量增 {vol_ratio} 倍)",
            "entryZone": f"{entry_low} ~ {entry_high} (頸線 {box_high})",
            "entryLow": entry_low,
            "entryHigh": entry_high,
            "stopLoss": stop_loss,
            "targetPrice": f"合理估值目標 {tp1} 元 / 波段延伸 {tp2} 元",
            "score": 95 if val["grade"].startswith("S") else 88,
            "forbidReason": f"若跌破突破頸線下緣 {stop_loss} 元代表假突破，嚴格停損離場"
        }
    except Exception:
        return None


def process_tw_day(twse_data):
    t_date = twse_data["date"]
    stocks = twse_data["stocks"]

    # 1. 台股經典突破
    tw_pool = [s for s in stocks.values() if s["changePct"] >= MIN_GAIN_PCT and s["volumeLots"] >= 1500]
    tw_pool.sort(key=lambda x: x["volumeLots"], reverse=True)
    tw_candidates = []
    for s in tw_pool[:30]:
        res = evaluate_tw_momentum(s, t_date)
        if res:
            tw_candidates.append(res)
        if len(tw_candidates) >= 5:
            break

    tw_record = {
        "date": t_date,
        "indexName": "臺灣加權指數",
        "indexClose": twse_data["indexClose"],
        "indexChange": twse_data["indexChange"],
        "indexPct": twse_data["indexPct"],
        "statusText": f"{'+' if twse_data['indexPct'] >= 0 else ''}{twse_data['indexPct']}%",
        "volumeText": "證交所盤後結算",
        "candidates": tw_candidates
    }

    # 2. 潛力股
    rs_pool = [s for s in stocks.values() if 3.0 <= s["changePct"] < MIN_GAIN_PCT and s["volumeLots"] >= 1200]
    rs_pool.sort(key=lambda x: (x["changePct"] * (x["volumeLots"] ** 0.3)), reverse=True)
    rs_candidates = []
    for s in rs_pool[:35]:
        res = evaluate_rs_potential(s, t_date)
        if res:
            rs_candidates.append(res)
        if len(rs_candidates) >= 5:
            break

    rs_record = {
        "date": t_date,
        "indexName": "臺灣加權指數 (純上市潛力股)",
