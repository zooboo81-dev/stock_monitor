"""盤中即時警示 — 每 5 分鐘執行（9:00-13:35）

警示條件（觸發即彈 Windows Toast）：
  1. 加權指數單日跌幅 ≤ -2%
  2. TAIEX 跌破 5 日均線
  3. TAIEX 跌破 10 日均線
  4. 美股 NQ 期貨夜盤 ≤ -2%
  5. 持股盤中跌破停損

同一警示一天只跳一次（避免疲勞轟炸）。

2026-12-18 推播減量（老闆拍板「合併去重＋減少內容」；盤中警示本身保留）：
  a. 同一輪掃描的新事件合併成「一則」推播：標題用這輪最嚴重的燈號，內文一行一項，
     太長就截斷寫「另 N 項見儀表板」（每一項都還是完整寫進 data/intraday_alert.log）。
  b. 跌破停損跨天記住（intraday_state.json 的 stop_notified）：推過的隔天起不再推；
     站回停損之上、停損價改了、或賣掉了才忘記（之後再跌破會重新推）。新跌破照推。
     狀態檔壞掉／讀不到 → 當作沒推過，照推（寧可多推、不要漏推）。
     只有「每個平日都有親眼看到它還在停損下」才算同一次跌破：上次看到（last_seen）不是今天
     或前一個平日（電腦沒開、抓不到價、平日休市）→ 中間可能站回又跌破，當新的跌破照推。
  c. 黃燈（距停損 3～5%）不即時推，只寫 log；改由晨間摘要列出。橘燈、紅燈、大盤類照舊即時推。
"""
from __future__ import annotations

import json
import os
import sys
from datetime import date, datetime, time, timedelta
from pathlib import Path

# pythonw 排程可能沒 stdout
for _s in ("stdout", "stderr"):
    if getattr(sys, _s) is None:
        setattr(sys, _s, open(os.devnull, "w", encoding="utf-8"))

os.chdir(Path(__file__).resolve().parent)

try:
    import truststore
    truststore.inject_into_ssl()
except ImportError:
    pass

import pandas as pd
import requests
import yfinance as yf

PORTFOLIO_FILE = Path("portfolio.csv")
STATE_FILE = Path("data/intraday_state.json")
LOG_FILE = Path("data/intraday_alert.log")
STATE_FILE.parent.mkdir(exist_ok=True)


def is_trading_hours() -> bool:
    """週一-五 09:00-13:35 為盤中"""
    n = datetime.now()
    if n.weekday() >= 5:
        return False
    return time(9, 0) <= n.time() <= time(13, 35)


def load_state() -> dict:
    """載入今日已警示記錄"""
    if not STATE_FILE.exists():
        return {"date": "", "alerted": []}
    try:
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {"date": "", "alerted": []}


def save_state(state: dict) -> None:
    text = json.dumps(state, ensure_ascii=False)
    tmp = STATE_FILE.with_name(STATE_FILE.name + ".tmp")
    try:
        tmp.write_text(text, encoding="utf-8")
        os.replace(tmp, STATE_FILE)            # 先寫暫存再換上：寫到一半當掉也不會留下半個檔
    except OSError:
        STATE_FILE.write_text(text, encoding="utf-8")


def log(msg: str) -> None:
    line = f"{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}  {msg}\n"
    with open(LOG_FILE, "a", encoding="utf-8") as f:
        f.write(line)


def twse_session() -> requests.Session:
    s = requests.Session()
    s.headers.update({
        "User-Agent": "Mozilla/5.0",
        "Referer": "https://mis.twse.com.tw/stock/index.jsp",
    })
    try:
        s.get("https://mis.twse.com.tw/stock/index.jsp", timeout=5)
    except Exception:
        pass
    return s


def fetch_taiex_live(session: requests.Session) -> dict | None:
    """TWSE MIS - 加權指數即時"""
    url = "https://mis.twse.com.tw/stock/api/getStockInfo.jsp?ex_ch=tse_t00.tw&json=1&delay=0"
    try:
        r = session.get(url, timeout=8)
        data = r.json().get("msgArray", [])
        if not data:
            return None
        d = data[0]
        last = float(d.get("z") or 0)
        y = float(d.get("y") or 0)
        if not last or not y:
            return None
        return {"last": last, "chg_pct": (last - y) / y * 100, "yclose": y}
    except Exception:
        return None


def compute_taiex_ma() -> dict | None:
    """計算 TAIEX 5MA / 10MA（從昨日往前數）"""
    try:
        h = yf.Ticker("^TWII").history(period="30d", auto_adjust=False).dropna(subset=["Close"])
        if len(h) < 10:
            return None
        # 不含今日（用最近 5/10 個歷史日）
        closes = h["Close"].iloc[-10:].tolist()
        ma5 = sum(closes[-5:]) / 5
        ma10 = sum(closes) / 10
        return {"ma5": float(ma5), "ma10": float(ma10)}
    except Exception:
        return None


def fetch_nq_futures() -> dict | None:
    """Nasdaq 期貨即時"""
    try:
        h = yf.Ticker("NQ=F").history(period="5d", auto_adjust=False).dropna(subset=["Close"])
        if len(h) < 2:
            return None
        last = float(h["Close"].iloc[-1])
        prev = float(h["Close"].iloc[-2])
        return {"last": last, "chg_pct": (last - prev) / prev * 100}
    except Exception:
        return None


def fetch_portfolio_prices(session: requests.Session) -> list[dict]:
    """讀持倉 + 抓即時報價，並套用 Trailing Stop（取較高的停損）"""
    if not PORTFOLIO_FILE.exists():
        return []
    df = pd.read_csv(PORTFOLIO_FILE, dtype={"code": str})
    codes = df["code"].tolist()
    if not codes:
        return []
    # 分塊抓
    quotes = {}
    for i in range(0, len(codes), 40):
        sub = codes[i: i + 40]
        ex_ch = "|".join([f"tse_{c}.tw" for c in sub] + [f"otc_{c}.tw" for c in sub])
        url = f"https://mis.twse.com.tw/stock/api/getStockInfo.jsp?ex_ch={ex_ch}&json=1&delay=0"
        try:
            r = session.get(url, timeout=10)
            for d in r.json().get("msgArray", []):
                code = d.get("c")
                if not code or code in quotes:
                    continue
                try:
                    z = d.get("z")
                    px = float(z) if z not in (None, "-", "") else float(d.get("y") or 0)
                    h = d.get("h")
                    today_high = float(h) if h and h not in ("-", "") else px
                    if px > 0:
                        quotes[code] = {"price": px, "today_high": today_high}
                except Exception:
                    continue
        except Exception:
            continue

    # 載入 trailing state 並更新 peak
    try:
        from trailing_stop import compute_trail_stop, effective_stop, load_state, save_state
        state = load_state()
    except Exception:
        state = {}
        compute_trail_stop = effective_stop = save_state = None

    today_iso = datetime.now().strftime("%Y-%m-%d")
    out = []
    for _, r in df.iterrows():
        # 7/14 修：跳過 shares=0 的 placeholder（income 定存區未買標的）
        try:
            if int(r.get("shares", 0) or 0) <= 0:
                continue
        except (ValueError, TypeError):
            continue
        # 跳過 cost=0（避免 trailing_stop 除以零）
        try:
            entry = float(r["cost"])
            if not entry > 0:      # 成本 0 或空白（NaN）都跳過
                continue
        except (ValueError, TypeError):
            continue
        code = r["code"]
        q = quotes.get(code)
        if not q:
            continue
        px = q["price"]
        today_high = q["today_high"]
        sl_str = str(r.get("stop_loss", ""))
        try:
            fixed_sl = float(sl_str)
        except ValueError:
            fixed_sl = 0.0

        # 更新 peak
        if compute_trail_stop and state is not None:
            if code not in state:
                state[code] = {"entry": entry, "peak": max(entry, today_high),
                               "peak_date": today_iso, "first_seen": today_iso}
            elif today_high > state[code]["peak"]:
                state[code]["peak"] = today_high
                state[code]["peak_date"] = today_iso

            trail_stop, tier = compute_trail_stop(entry, state[code]["peak"])
            eff_stop = effective_stop(fixed_sl, trail_stop)
            out.append({"code": code, "name": r["name"], "price": px,
                        "stop": eff_stop, "tier": tier,
                        "fixed_stop": fixed_sl, "trail_stop": trail_stop})
        else:
            out.append({"code": code, "name": r["name"], "price": px, "stop": fixed_sl,
                        "tier": "未啟動", "fixed_stop": fixed_sl, "trail_stop": 0.0})

    # 寫回 state
    if save_state and state:
        try:
            save_state(state)
        except Exception:
            pass
    return out


def check_conditions(
    taiex: dict | None,
    taiex_ma: dict | None,
    nq: dict | None,
    stocks: list[dict],
) -> list[tuple[str, str, str]]:
    """回傳 [(alert_key, level, message)]"""
    alerts = []
    if taiex:
        if taiex["chg_pct"] <= -2:
            alerts.append((
                f"taiex_drop_{int(abs(taiex['chg_pct']))}",
                "🔴", f"加權指數 {taiex['chg_pct']:+.2f}% 大跌（收 {taiex['last']:,.0f}）"
            ))
        if taiex_ma:
            if taiex["last"] < taiex_ma["ma5"]:
                alerts.append((
                    "taiex_break_5ma", "🟡",
                    f"TAIEX 跌破 5MA（現 {taiex['last']:,.0f} < 5MA {taiex_ma['ma5']:,.0f}）"
                ))
            if taiex["last"] < taiex_ma["ma10"]:
                alerts.append((
                    "taiex_break_10ma", "🔴",
                    f"TAIEX 跌破 10MA（現 {taiex['last']:,.0f} < 10MA {taiex_ma['ma10']:,.0f}）— 短線轉弱"
                ))
    if nq and nq["chg_pct"] <= -2:
        alerts.append((
            "nq_drop", "🔴",
            f"Nasdaq 期貨 {nq['chg_pct']:+.2f}%（{nq['last']:,.0f}）— 美股弱勢"
        ))
    for s in stocks:
        # 沒設停損（空白／0）而且移動停利還沒啟動 → 沒有停損可比，跳過（以前停損寫 0 會除以 0，整支當掉）
        if not s["stop"] > 0:
            continue
        dist_pct = (s["price"] - s["stop"]) / s["stop"] * 100
        tier = s.get("tier", "未啟動")
        tier_label = f"［{tier}］" if tier != "未啟動" else ""
        if s["price"] <= s["stop"]:
            # 已跌破
            alerts.append((
                f"stop_{s['code']}", "🔴",
                f"⛔ {s['name']} {s['code']} 跌破停損 {s['stop']:.2f}{tier_label}（現 {s['price']:.2f}）"
            ))
        elif dist_pct < 1.0:
            # 距停損 < 1% 緊急預警（紅燈）
            alerts.append((
                f"near_stop_red_{s['code']}", "🔴",
                f"🔴 緊急：{s['name']} {s['code']} 距停損 {dist_pct:+.2f}%{tier_label}\n停損 {s['stop']:.2f}（現 {s['price']:.2f}）— 隨時可能觸發"
            ))
        elif dist_pct < 3.0:
            # 距停損 < 3% 橘燈
            alerts.append((
                f"near_stop_orange_{s['code']}", "🟠",
                f"🟠 注意：{s['name']} {s['code']} 距停損 {dist_pct:+.2f}%{tier_label}\n停損 {s['stop']:.2f}（現 {s['price']:.2f}）— 開始準備"
            ))
        elif dist_pct < 5.0:
            # 距停損 < 5% 黃燈（早期預警）
            alerts.append((
                f"near_stop_yellow_{s['code']}", "🟡",
                f"🟡 預警：{s['name']} {s['code']} 距停損 {dist_pct:+.2f}%{tier_label}\n停損 {s['stop']:.2f}（現 {s['price']:.2f}）— 留意走勢"
            ))
    return alerts


# ---------------------------------------------------------------- 2026-12-18 推播減量
LEVEL_RANK = {"🔴": 3, "🟠": 2, "🟡": 1}
PUSH_BODY_MAX = 900          # Pushover 內文上限 1024 字，留一點給「另 N 項」那行
QUIET_PREFIXES = ("near_stop_yellow_",)   # 只寫 log、不即時推（晨間摘要會列）


def held_codes() -> set | None:
    """目前真的有持股（股數 > 0）的代號；讀不到 → None（這時不清「已推過」的記憶，寧可少清）"""
    try:
        if not PORTFOLIO_FILE.exists():
            return None
        from holdings import load_positions
        df = load_positions(PORTFOLIO_FILE, active_only=False)
        return {str(c) for c, n in zip(df["code"], df["shares_n"]) if n > 0}
    except Exception:
        return None


def _same_stop(prev, stop: float) -> bool:
    """記憶裡的停損價跟現在一樣？記憶格式不對一律當「不一樣」→ 照推（寧可多推）"""
    try:
        return isinstance(prev, dict) and abs(float(prev["stop"]) - float(stop)) < 0.005
    except Exception:
        return False


def _prev_weekday(d: date) -> date:
    d -= timedelta(days=1)
    while d.weekday() >= 5:
        d -= timedelta(days=1)
    return d


def _seen_continuously(prev, today: str) -> bool:
    """上次親眼看到它還在停損下（last_seen；舊記憶沒有就用 since）是今天或前一個平日？
    中間隔了沒看到的平日（電腦沒開、出國、抓不到價、平日休市）→ 那段時間可能站回又跌破，
    回 False＝當新的跌破照推（寧可多推、不要漏推）。日期看不懂也回 False。"""
    try:
        seen = date.fromisoformat(str(prev.get("last_seen") or prev["since"]))
        t = date.fromisoformat(today)
    except Exception:
        return False
    return seen == t or seen == _prev_weekday(t)


def plan_round(alerts: list, stocks: list, state: dict, held: set | None,
               today: str) -> tuple[list, list]:
    """決定這一輪哪些事件要推、哪些只記錄。會更新 state 的 alerted 與 stop_notified。
    回傳 (to_push, quiet)：to_push＝[(key, level, msg)]；quiet＝[(key, level, msg, 為什麼不推)]"""
    if not isinstance(state.get("alerted"), list):
        state["alerted"] = []
    memo = state.get("stop_notified")
    if not isinstance(memo, dict):
        memo = {}
    state["stop_notified"] = memo
    stops = {}
    for s in stocks:
        code = str(s["code"])
        stops[code] = s["stop"]
        # 站回停損之上 → 忘記「已推過」（之後再跌破要重新推）
        if code in memo and s["stop"] > 0 and s["price"] > s["stop"]:
            memo.pop(code, None)
    if held is not None:
        for code in list(memo):
            if code not in held:          # 賣掉了
                memo.pop(code, None)

    to_push, quiet = [], []
    for key, level, msg in alerts:
        is_stop = key.startswith("stop_")
        code = key[len("stop_"):] if is_stop else ""
        stop = round(float(stops.get(code, 0) or 0), 2) if is_stop else 0.0
        if key in state["alerted"]:
            # 今天已處理過；跌破停損的要確保記憶還在（盤中站回又跌破的情況），並記下「今天還看到它在停損下」
            if is_stop:
                if _same_stop(memo.get(code), stop):
                    memo[code]["last_seen"] = today
                else:
                    memo[code] = {"stop": stop, "since": today, "last_seen": today}
            continue
        state["alerted"].append(key)
        if key.startswith(QUIET_PREFIXES):
            quiet.append((key, level, msg, "黃燈只進晨間摘要"))
            continue
        if is_stop:
            prev = memo.get(code)
            if _same_stop(prev, stop) and _seen_continuously(prev, today):
                prev["last_seen"] = today
                quiet.append((key, level, msg, f"{prev.get('since', '之前')} 起已推過、還沒站回停損"))
                continue
            # 新跌破／停損價改了／中間有平日沒看到（可能站回又跌破）→ 照推，記憶從今天重算
            memo[code] = {"stop": stop, "since": today, "last_seen": today}
        to_push.append((key, level, msg))
    return to_push, quiet


def build_digest(items: list) -> tuple[str, str]:
    """同一輪的事件合併成一則：(標題, 內文)。標題燈號＝這輪最嚴重的；最嚴重的排前面"""
    items = sorted(items, key=lambda a: -LEVEL_RANK.get(a[1], 0))
    worst = items[0][1]
    if len(items) == 1:
        return f"{worst} 盤中警示", items[0][2]
    n = len(items)
    lines, used = [], 0
    for i, (_k, _lv, msg) in enumerate(items):
        line = msg.replace("\n", "，")
        if lines and used + len(line) + 1 > PUSH_BODY_MAX:
            lines.append(f"…另 {n - i} 項見儀表板")
            break
        lines.append(line)
        used += len(line) + 1
    return f"{worst} 盤中警示（{n} 項）", "\n".join(lines)


def send_toast(title: str, msg: str) -> None:
    """同時送 Windows Toast + Telegram"""
    # Windows Toast
    try:
        from winotify import Notification, audio
        toast = Notification(
            app_id="盤中警示", title=title, msg=msg, duration="long",
        )
        toast.set_audio(audio.Default, loop=False)
        toast.show()
    except Exception:
        pass
    # Telegram 推播
    try:
        import telegram_notify
        telegram_notify.send(title, msg)
    except Exception:
        pass


def main():
    import sys as _sys
    # 7/14 新增：--force 參數 = 忽略交易時段（收盤後也能檢查）
    force = "--force" in _sys.argv
    if not is_trading_hours() and not force:
        return

    today = date.today().isoformat()
    state = load_state()
    if not isinstance(state, dict):
        state = {}
    if state.get("date") != today:
        # 換日：「今天推過哪些」歸零；「跌破停損已推過」的記憶要留著（見檔頭 b）
        state = {"date": today, "alerted": [], "stop_notified": state.get("stop_notified", {})}

    session = twse_session()
    taiex = fetch_taiex_live(session)
    taiex_ma = compute_taiex_ma()
    nq = fetch_nq_futures()
    stocks = fetch_portfolio_prices(session)

    alerts = check_conditions(taiex, taiex_ma, nq, stocks)
    to_push, quiet = plan_round(alerts, stocks, state, held_codes(), today)

    for _key, _level, msg, why in quiet:
        log(f"（不推播：{why}）{msg}")
    if to_push:
        title, body = build_digest(to_push)
        send_toast(title, body)
        for _key, _level, msg in to_push:
            log(msg)

    save_state(state)

    # 限制 log 大小
    if LOG_FILE.exists():
        lines = LOG_FILE.read_text(encoding="utf-8").splitlines()
        if len(lines) > 500:
            LOG_FILE.write_text("\n".join(lines[-500:]) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
