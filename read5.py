"""5-day flow + price read, and the TRADE/HOLD column list.

Edit columns.json to move a name between TRADE and HOLD. The option-trades
feed is the current session only, so daily leans are persisted in latest.json
(and history/daily_lean.json when we can write it). Days without a saved lean
are marked building — never fabricated.

Day mark: bullish if that session's flow lean is >= 60, bearish if <= 40,
else mixed.

Overall: Bullish only if at least 3 of the last 5 sessions are bullish, the
latest close is above the 20-day SMA, and the 5-day change is positive.
Bearish is the mirror (3+ bearish days, close below the 20-day SMA, negative
5-day change). Otherwise Mixed, or Building if fewer than 3 sessions have
flow data. The 50-day SMA is shown but is not part of the overall gate.
"""
import json
import os
import datetime as dt

HERE = os.path.dirname(os.path.abspath(__file__))
COLUMNS_PATH = os.path.join(HERE, "columns.json")
HISTORY_PATH = os.path.join(HERE, "history", "daily_lean.json")
OHLC_CACHE = os.path.join(HERE, "data", "ohlc_cache.json")

DAY_BULL = 60.0
DAY_BEAR = 40.0
KEEP_DAYS = 15
MIN_FLOW_DAYS = 3
MIN_SIDE_DAYS = 3

DEFAULT_COLUMNS = {
    "TRADE": "QQQ GOOGL MSFT AAPL AMD NVDA MU AMZN META TSLA AVGO CRWD NBIS PLTR SHOP".split(),
    "HOLD": "BRK.B KO PEP WMT JPM SCHW LUV DAL WEC DUK SO".split(),
}


def load_columns(tickers=None):
    raw = dict(DEFAULT_COLUMNS)
    if os.path.exists(COLUMNS_PATH):
        try:
            file_raw = json.load(open(COLUMNS_PATH))
            raw = {k: v for k, v in file_raw.items() if not str(k).startswith("_")}
        except (OSError, json.JSONDecodeError, TypeError):
            pass
    trade, hold = [], []
    seen = set()
    for tk in raw.get("TRADE") or []:
        if tk not in seen:
            trade.append(tk)
            seen.add(tk)
    for tk in raw.get("HOLD") or []:
        if tk not in seen:
            hold.append(tk)
            seen.add(tk)
    if tickers:
        for tk in tickers:
            if tk not in seen:
                trade.append(tk)
                seen.add(tk)
        trade = [tk for tk in trade if tk in set(tickers)]
        hold = [tk for tk in hold if tk in set(tickers)]
    return {"TRADE": trade, "HOLD": hold}


def session_days(end, n, is_trading_day):
    days = []
    d = end
    while len(days) < n:
        if is_trading_day(d):
            days.append(d)
        d -= dt.timedelta(days=1)
        if (end - d).days > 30:
            break
    days.reverse()
    return days


def mark_from_lean(lean):
    if lean is None:
        return "building"
    if lean >= DAY_BULL:
        return "bull"
    if lean <= DAY_BEAR:
        return "bear"
    return "mixed"


def _load_json(path):
    if not os.path.exists(path):
        return None
    try:
        return json.load(open(path))
    except (OSError, json.JSONDecodeError):
        return None


def load_history(latest_path=None):
    """Merge seed file then previous latest.json (published history wins)."""
    hist = {}
    seed = _load_json(HISTORY_PATH) or {}
    for day, tks in (seed.get("days") or {}).items():
        hist[day] = dict(tks)
    if latest_path is None:
        latest_path = os.path.join(HERE, "latest.json")
    prev = _load_json(latest_path) or {}
    for day, tks in (prev.get("flow_history") or {}).items():
        hist[day] = dict(tks)
    return hist


def update_history(hist, day, tickers, keep_days=None):
    """Write today's leans into hist and drop dates older than the keep window."""
    key = f"{day:%Y-%m-%d}"
    today = {}
    for tk, o in (tickers or {}).items():
        if o.get("lean") is None:
            continue
        rec = {"lean": o["lean"]}
        if o.get("n") is not None:
            rec["n"] = o["n"]
        today[tk] = rec
    if today:
        hist[key] = today
    if keep_days:
        keep = {f"{d:%Y-%m-%d}" for d in keep_days}
        for d in list(hist):
            if d not in keep:
                del hist[d]
    return hist


def save_history_file(hist):
    os.makedirs(os.path.dirname(HISTORY_PATH), exist_ok=True)
    payload = {
        "source": "Session flow lean persisted from the live feed. Days not listed were not observed.",
        "days": hist,
    }
    tmp = HISTORY_PATH + ".tmp"
    with open(tmp, "w") as f:
        json.dump(payload, f, indent=2)
        f.write("\n")
    os.replace(tmp, HISTORY_PATH)


def parse_ohlc(data):
    rows = data.get("data") if isinstance(data, dict) else data
    if not isinstance(rows, list):
        return []
    bars = []
    for r in rows:
        mt = (r.get("market_time") or "r")
        if mt not in ("r", "rth", "regular", ""):
            continue
        try:
            d = dt.date.fromisoformat(str(r.get("date")))
            c = float(r.get("close"))
        except (TypeError, ValueError):
            continue
        if c <= 0:
            continue
        bars.append({"date": f"{d:%Y-%m-%d}", "close": c})
    bars.sort(key=lambda b: b["date"])
    # One bar per date; last write wins (prefer later rows after sort? we want
    # the last occurrence in API order if duplicates). Rebuild uniquely.
    uniq = {}
    for b in bars:
        uniq[b["date"]] = b
    return [uniq[k] for k in sorted(uniq)]


def load_ohlc_cache(day):
    c = _load_json(OHLC_CACHE) or {}
    if c.get("asof") == f"{day:%Y-%m-%d}" and isinstance(c.get("bars"), dict):
        return c["bars"]
    return {}


def save_ohlc_cache(day, bars):
    os.makedirs(os.path.dirname(OHLC_CACHE), exist_ok=True)
    tmp = OHLC_CACHE + ".tmp"
    with open(tmp, "w") as f:
        json.dump({"asof": f"{day:%Y-%m-%d}", "bars": bars}, f)
    os.replace(tmp, OHLC_CACHE)


def fetch_ohlc(tickers, day, api, api_symbol, cache=None, save=True, errors=None):
    """One /stock/{sym}/ohlc/1d call per ticker missing from today's cache."""
    bars = dict(cache or load_ohlc_cache(day))
    for tk in tickers:
        if tk in bars and bars[tk]:
            continue
        try:
            status, data = api("stock/" + api_symbol(tk) + "/ohlc/1d", timeframe="3M")
            if status != 200:
                if errors is not None:
                    errors.append(f"ohlc {tk}: HTTP {status}")
                continue
            bars[tk] = parse_ohlc(data)
        except Exception as e:
            if errors is not None:
                errors.append(f"ohlc {tk}: {str(e)[:80]}")
    if save:
        try:
            save_ohlc_cache(day, bars)
        except OSError:
            pass
    return bars


def price_stats(bars, day):
    """5-day % change and close vs 20- and 50-day SMAs from daily closes."""
    if not bars:
        return {}
    # Use the latest bar on or before `day`.
    key = f"{day:%Y-%m-%d}"
    seq = [b for b in bars if b["date"] <= key]
    if not seq:
        return {}
    close = seq[-1]["close"]
    out = {"close": round(close, 2), "close_date": seq[-1]["date"]}
    if len(seq) >= 6:
        prev = seq[-6]["close"]
        if prev:
            out["chg5"] = round(100 * (close / prev - 1), 1)
    for n, name in ((20, "sma20"), (50, "sma50")):
        if len(seq) >= n:
            avg = sum(b["close"] for b in seq[-n:]) / n
            out[name] = round(avg, 2)
            out["vs" + name[3:]] = "above" if close > avg else "below" if close < avg else "at"
    return out


def overall(marks, price):
    """marks is a list of day codes including 'building'."""
    flow = [m for m in marks if m != "building"]
    if len(flow) < MIN_FLOW_DAYS:
        return "Building"
    n_bull = sum(1 for m in flow if m == "bull")
    n_bear = sum(1 for m in flow if m == "bear")
    chg = (price or {}).get("chg5")
    vs20 = (price or {}).get("vs20")
    if n_bull >= MIN_SIDE_DAYS and vs20 == "above" and chg is not None and chg > 0:
        return "Bullish"
    if n_bear >= MIN_SIDE_DAYS and vs20 == "below" and chg is not None and chg < 0:
        return "Bearish"
    return "Mixed"


def build_read5(tk, day, hist, bars, is_trading_day, n=5):
    days = session_days(day, n, is_trading_day)
    row = []
    for d in days:
        rec = (hist.get(f"{d:%Y-%m-%d}") or {}).get(tk)
        lean = rec.get("lean") if rec else None
        mark = mark_from_lean(lean) if rec else "building"
        item = {"date": f"{d:%Y-%m-%d}", "wd": d.strftime("%a"), "mark": mark}
        if rec and lean is not None:
            item["lean"] = lean
        row.append(item)
    price = price_stats(bars or [], day)
    over = overall([x["mark"] for x in row], price)
    out = {"days": row, "overall": over}
    out.update(price)
    return out


def attach(tickers, day, is_trading_day, api, api_symbol, errors=None, save=True):
    """Mutate ticker dicts with read5; return (columns, flow_history)."""
    cols = load_columns(list(tickers))
    keep = session_days(day, KEEP_DAYS, is_trading_day)
    hist = load_history()
    hist = update_history(hist, day, tickers, keep_days=keep)
    if save:
        try:
            save_history_file(hist)
        except OSError:
            pass
    bars = fetch_ohlc(list(tickers), day, api, api_symbol, errors=errors, save=save)
    for tk, o in tickers.items():
        o["read5"] = build_read5(tk, day, hist, bars.get(tk) or [], is_trading_day)
    return cols, hist
