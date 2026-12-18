# -*- coding: utf-8 -*-
"""2026-12-18 推播減量的自我檢查（盤中警示合併＋跨天記住已跌破＋黃燈不即時推；排程恢復只寫 log）。

改了 intraday_alert.py 的 plan_round／build_digest／main，或 local_runner.py 的 _send 之後跑：
  py -3 -X utf8 notify_reduce_selftest.py
不連網、不推播（telegram_notify 換成假的，另設 STOCK_DRY_RUN=1 當保險）、狀態檔與紀錄全部放暫存資料夾；
最後一項比對正式的 data/intraday_state.json、intraday_alert.log、notifications_local.jsonl、local_runner.log 沒被碰到。
測試用的股票代號、名稱都是虛構的（公開倉庫）。
--dir 資料夾：改測另一個資料夾裡的 intraday_alert.py／local_runner.py（換上之前先測暫存副本用）。
"""
from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import os
import sys
import tempfile
import types
from pathlib import Path

os.environ["STOCK_DRY_RUN"] = "1"          # 保險：萬一假的沒換到，也只會印、不會推

HERE = Path(__file__).resolve().parent
MOD_DIR = HERE
if "--dir" in sys.argv:
    MOD_DIR = Path(sys.argv[sys.argv.index("--dir") + 1]).resolve()

PROD = [HERE / "data" / n for n in ("intraday_state.json", "intraday_alert.log",
                                    "notifications_local.jsonl", "local_runner.log")]


def _fp(p: Path):
    return (p.stat().st_mtime_ns, p.stat().st_size) if p.exists() else None


BEFORE = {p: _fp(p) for p in PROD}
RESULTS = []


def check(name, cond, extra=""):
    RESULTS.append(bool(cond))
    print(("  ✅ " if cond else "  ❌ ") + name + ("" if cond else f"\n      → {extra}"))


# ---- 假的 telegram_notify：記下來、不推
SENT = []
fake_tn = types.ModuleType("telegram_notify")
fake_tn.send = lambda title, body, silent=False: SENT.append((title, body, silent)) or True
sys.modules["telegram_notify"] = fake_tn

# 真的 _guess_priority（只讀函式，不送）
_spec = importlib.util.spec_from_file_location("_real_tn", HERE / "telegram_notify.py")
real_tn = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(real_tn)

for p in (str(HERE), str(MOD_DIR)):          # holdings.py 等共用模組從專案資料夾拿
    if p in sys.path:
        sys.path.remove(p)
    sys.path.insert(0, p)


def load(name):
    spec = importlib.util.spec_from_file_location(f"{name}_under_test", MOD_DIR / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod             # dataclass 要在 sys.modules 找得到自己的模組
    cwd = os.getcwd()
    with contextlib.redirect_stdout(io.StringIO()):
        spec.loader.exec_module(mod)
    os.chdir(cwd)
    return mod


TMP = Path(tempfile.mkdtemp(prefix="notify_reduce_"))
ia = load("intraday_alert")
ia.STATE_FILE = TMP / "intraday_state.json"
ia.LOG_FILE = TMP / "intraday_alert.log"
ia.PORTFOLIO_FILE = TMP / "portfolio.csv"
ia.PORTFOLIO_FILE.write_text(
    "code,name,market,shares,cost,category,hold_type,stop_loss\n"
    "Z001,甲乙測試,TSE,1000,100,測試,core,80\n"
    "Z002,丙丁測試,TSE,1000,100,測試,core,80\n"
    "Z003,戊己測試,TSE,1000,100,測試,core,80\n"
    "Z004,庚辛測試,TSE,0,0,測試,income,\n", encoding="utf-8")


def stk(code, price, stop=80.0):
    return {"code": code, "name": {"Z001": "甲乙測試", "Z002": "丙丁測試", "Z003": "戊己測試"}.get(code, "壬癸測試"),
            "price": price, "stop": stop, "tier": "未啟動", "fixed_stop": stop, "trail_stop": 0.0}


def day_state(state, today):
    """跟 main() 換日同一個寫法"""
    if state.get("date") != today:
        state = {"date": today, "alerted": [], "stop_notified": state.get("stop_notified", {})}
    return state


TAIEX = {"last": 100.0, "chg_pct": -0.5, "yclose": 100.5}
MA = {"ma5": 101.0, "ma10": 99.0}           # 跌破 5MA（🟡 大盤類，照推）

print("① 盤中警示：同一輪合併成一則、黃燈不推")
held = ia.held_codes()
check("讀得到持股（股數 0 的預留列不算）", held == {"Z001", "Z002", "Z003"}, held)
st = day_state({}, "2026-12-21")
stocks = [stk("Z001", 70), stk("Z002", 82), stk("Z003", 83.5)]     # 跌破／橘燈 +2.5%／黃燈 +4.4%
alerts = ia.check_conditions(TAIEX, MA, None, stocks)
push, quiet = ia.plan_round(alerts, stocks, st, held, "2026-12-21")
check("要推：跌破、橘燈、跌破 5MA（3 項）", sorted(k for k, *_ in push) == ["near_stop_orange_Z002", "stop_Z001", "taiex_break_5ma"],
      [k for k, *_ in push])
check("黃燈只記錄、不推", [k for k, *_ in quiet] == ["near_stop_yellow_Z003"] and "晨間摘要" in quiet[0][3], quiet)
title, body = ia.build_digest(push)
check("合併成一則：標題用最嚴重的燈號＋項數", title == "🔴 盤中警示（3 項）", title)
check("內文一行一項、紅燈排最前面", len(body.splitlines()) == 3 and body.splitlines()[0].startswith("⛔"), body)
check("合併後 Pushover 優先度仍是 1（跟原本每則一樣）",
      all(real_tn._guess_priority(t, body) == 1 for t in ("🔴 盤中警示（3 項）", "🟠 盤中警示（2 項）", "🟡 盤中警示")))
push2, quiet2 = ia.plan_round(alerts, stocks, st, held, "2026-12-21")
check("同一天下一輪同樣事件：不推也不重複記", not push2 and not quiet2, (push2, quiet2))

print("② 跌破停損跨天記住")
st = day_state(st, "2026-12-22")
stocks = [stk("Z001", 69), stk("Z002", 79)]                       # Z001 昨天推過、Z002 新跌破
alerts = ia.check_conditions(None, None, None, stocks)
push, quiet = ia.plan_round(alerts, stocks, st, held, "2026-12-22")
check("隔天：昨天推過的不再推、新跌破照推", [k for k, *_ in push] == ["stop_Z002"]
      and [k for k, *_ in quiet] == ["stop_Z001"] and "2026-12-21" in quiet[0][3], (push, quiet))
st = day_state(st, "2026-12-23")
stocks = [stk("Z001", 81), stk("Z002", 79)]                       # Z001 站回停損之上
push, quiet = ia.plan_round(ia.check_conditions(None, None, None, stocks), stocks, st, held, "2026-12-23")
check("站回停損之上 → 忘記（Z001 從記憶拿掉）", "Z001" not in st["stop_notified"] and "Z002" in st["stop_notified"],
      st["stop_notified"])
st = day_state(st, "2026-12-24")
stocks = [stk("Z001", 78), stk("Z002", 79, stop=79.5)]            # Z001 再跌破；Z002 停損價改了
push, quiet = ia.plan_round(ia.check_conditions(None, None, None, stocks), stocks, st, held, "2026-12-24")
check("站回後再跌破 → 重新推；停損價改了 → 重新推", sorted(k for k, *_ in push) == ["stop_Z001", "stop_Z002"], push)
push, quiet = ia.plan_round([], [], st, {"Z001"}, "2026-12-24")
check("賣掉了（不在持股）→ 忘記", list(st["stop_notified"]) == ["Z001"], st["stop_notified"])
push, quiet = ia.plan_round([], [], st, None, "2026-12-24")
check("持股讀不到（None）→ 不亂清記憶", list(st["stop_notified"]) == ["Z001"], st["stop_notified"])

print("③ 同一天盤中站回又跌破：當天不重推、隔天也不重推")
st = day_state({}, "2026-12-28")
s_dn = [stk("Z001", 70)]
ia.plan_round(ia.check_conditions(None, None, None, s_dn), s_dn, st, held, "2026-12-28")
s_up = [stk("Z001", 85)]
ia.plan_round(ia.check_conditions(None, None, None, s_up), s_up, st, held, "2026-12-28")
p3, q3 = ia.plan_round(ia.check_conditions(None, None, None, s_dn), s_dn, st, held, "2026-12-28")
st = day_state(st, "2026-12-29")
p4, q4 = ia.plan_round(ia.check_conditions(None, None, None, s_dn), s_dn, st, held, "2026-12-29")
check("當天第二次跌破不推（跟以前一樣一天一次），隔天也不推", not p3 and not p4 and [k for k, *_ in q4] == ["stop_Z001"],
      (p3, p4, q4))

print("③-2 中間有平日沒看到（電腦沒開／出國）→ 可能站回又跌破，當新的跌破照推")
st = day_state({}, "2026-12-18")
p, _ = ia.plan_round(ia.check_conditions(None, None, None, s_dn), s_dn, st, held, "2026-12-18")
check("12/18（五）跌破 → 推 1 則", [k for k, *_ in p] == ["stop_Z001"], p)
st_gap = json.loads(json.dumps(st))                 # 另一條路：電腦關到 2027-01-04 才開
st = day_state(st, "2026-12-21")
p, q = ia.plan_round(ia.check_conditions(None, None, None, s_dn), s_dn, st, held, "2026-12-21")
check("隔週一（中間只有週末）還在停損下 → 不推", not p and [k for k, *_ in q] == ["stop_Z001"], (p, q))
check("last_seen 更新成今天、since 保留第一次推的日子",
      st["stop_notified"]["Z001"].get("last_seen") == "2026-12-21" and st["stop_notified"]["Z001"]["since"] == "2026-12-18",
      st["stop_notified"])
st_gap = day_state(st_gap, "2027-01-04")             # 審查員實測的情境：關機期間漲到 95 又跌回 75
s_75 = [stk("Z001", 75)]
p, q = ia.plan_round(ia.check_conditions(None, None, None, s_75), s_75, st_gap, held, "2027-01-04")
check("12/18 推過、電腦關到 2027-01-04 才開、還在停損下 → 照推（不吞）", [k for k, *_ in p] == ["stop_Z001"], (p, q))
check("照推之後記憶從今天重算", st_gap["stop_notified"]["Z001"] == {"stop": 80.0, "since": "2027-01-04", "last_seen": "2027-01-04"},
      st_gap["stop_notified"])
st = day_state(st, "2026-12-23")                     # 12/22（二）沒跑
p, _ = ia.plan_round(ia.check_conditions(None, None, None, s_dn), s_dn, st, held, "2026-12-23")
check("只漏看一個平日（12/22 沒跑）→ 照推", [k for k, *_ in p] == ["stop_Z001"], p)
st = {"date": "2026-12-21", "alerted": [], "stop_notified": {"Z001": {"stop": 80.0, "since": "2026-12-18"}}}
p, _ = ia.plan_round(ia.check_conditions(None, None, None, s_dn), s_dn, st, held, "2026-12-21")
check("舊格式記憶（只有 since、沒有 last_seen）：since 是前一個平日 → 不推", not p, p)
st = {"date": "2027-01-04", "alerted": [], "stop_notified": {"Z001": {"stop": 80.0, "since": "2026-12-30", "last_seen": "2026-12-31"}}}
p, _ = ia.plan_round(ia.check_conditions(None, None, None, s_dn), s_dn, st, held, "2027-01-04")
check("平日休市（2027-01-01 元旦）也算漏看 → 照推一次（寧可多推）", [k for k, *_ in p] == ["stop_Z001"], p)
st = {"date": "2026-12-21", "alerted": ["stop_Z001"],
      "stop_notified": {"Z001": {"stop": 80.0, "since": "2026-12-14", "last_seen": "2026-12-18"}}}
ia.plan_round(ia.check_conditions(None, None, None, s_dn), s_dn, st, held, "2026-12-21")
check("同一天後面幾輪也會更新 last_seen", st["stop_notified"]["Z001"]["last_seen"] == "2026-12-21", st["stop_notified"])

print("④ 狀態壞掉 → 寧可多推")
for bad in ("壞掉的字串", {"Z001": "not-a-dict"}, {"Z001": {"stop": "x"}}, {"Z001": {}},
            {"Z001": {"stop": 80.0, "since": "亂寫", "last_seen": "亂寫"}}, {"Z001": {"stop": 80.0}}):
    label = f"記憶是 {bad!r} → 照推"
    st = {"date": "2026-12-30", "alerted": [], "stop_notified": bad}
    p5, _ = ia.plan_round(ia.check_conditions(None, None, None, s_dn), s_dn, st, held, "2026-12-30")
    check(label, [k for k, *_ in p5] == ["stop_Z001"], p5)
st = {"date": "2026-12-30", "alerted": "壞掉", "stop_notified": {}}
p5, _ = ia.plan_round(ia.check_conditions(None, None, None, s_dn), s_dn, st, held, "2026-12-30")
check("alerted 不是清單 → 重設、照推", [k for k, *_ in p5] == ["stop_Z001"], p5)
ia.STATE_FILE.write_text("{壞掉的 json", encoding="utf-8")
check("狀態檔讀不到 → 當作沒推過", ia.load_state() == {"date": "", "alerted": []})

print("⑤ 太長要截斷")
many = [(f"stop_Q{i:03d}", "🔴", f"⛔ 虛構測試股{i:03d} Q{i:03d} 跌破停損 80.00（現 70.00）") for i in range(60)]
t, b = ia.build_digest(many + [("taiex_break_5ma", "🟡", "TAIEX 跌破 5MA（現 100 < 5MA 101）")])
lines = b.splitlines()
shown = len(lines) - 1
check("內文不超過 Pushover 上限 1024 字", len(b) <= 1024, len(b))
check("最後一行寫「另 N 項見儀表板」且數字對", lines[-1] == f"…另 {61 - shown} 項見儀表板", lines[-1])
check("標題寫全部項數", t == "🔴 盤中警示（61 項）", t)
t1, b1 = ia.build_digest([("near_stop_orange_Z002", "🟠", "🟠 注意：丙丁測試 Z002 距停損 +2.50%\n停損 80.00（現 82.00）— 開始準備")])
check("只有一項：標題、內文跟以前一模一樣", t1 == "🟠 盤中警示" and b1.count("\n") == 1, (t1, b1))

print("⑥ main() 整輪跑一次（假報價、假推播）")
from datetime import date as _date
_PREV = ia._prev_weekday(_date.today()).isoformat()     # 昨天（前一個平日）推過、一直看著它
ia.STATE_FILE.write_text(json.dumps({"date": "2000-01-01", "alerted": ["stop_Z001"],
                                     "stop_notified": {"Z001": {"stop": 80.0, "since": "2000-01-03",
                                                                "last_seen": _PREV}}}),
                         encoding="utf-8")
toasts = []
ia.send_toast = lambda title, msg: toasts.append((title, msg))
ia.twse_session = lambda: None
ia.fetch_taiex_live = lambda s: {"last": 95.0, "chg_pct": -3.1, "yclose": 98.0}
ia.compute_taiex_ma = lambda: {"ma5": 101.0, "ma10": 99.0}
ia.fetch_nq_futures = lambda: None
ia.fetch_portfolio_prices = lambda s: [stk("Z001", 70), stk("Z002", 79), stk("Z003", 83.5)]
_argv = sys.argv
sys.argv = ["intraday_alert.py", "--force"]
ia.main()
first = list(toasts)
ia.main()
sys.argv = _argv
saved = json.loads(ia.STATE_FILE.read_text(encoding="utf-8"))
check("整輪只送一則（大跌、跌破 5MA／10MA、新跌破 Z002 合併）；Z001 跨天不重推", len(first) == 1
      and first[0][0] == "🔴 盤中警示（4 項）" and "Z001" not in first[0][1] and "Z002" in first[0][1], first)
check("同一天再跑一輪：不再送", len(toasts) == 1, toasts)
check("換日後記憶留著、今天推過的寫進 alerted", set(saved["stop_notified"]) == {"Z001", "Z002"}
      and "stop_Z002" in saved["alerted"] and "near_stop_yellow_Z003" in saved["alerted"], saved)
check("存檔的記憶有 last_seen＝今天（明天才知道是連續看著的）",
      saved["stop_notified"]["Z001"].get("last_seen") == _date.today().isoformat()
      and saved["stop_notified"]["Z002"].get("last_seen") == _date.today().isoformat(), saved["stop_notified"])
logtxt = ia.LOG_FILE.read_text(encoding="utf-8")
check("log 有每一項（含不推的黃燈、已推過的 Z001）", "（不推播：黃燈只進晨間摘要）🟡 預警：戊己測試" in logtxt
      and "（不推播：2000-01-03 起已推過" in logtxt and "⛔ 丙丁測試 Z002" in logtxt, logtxt)
check("沒有暫存檔留下", not (TMP / "intraday_state.json.tmp").exists())

print("⑦ 排程器：「✅ 已恢復」只寫 log、失敗照推")
lr = load("local_runner")
lr.LOG_FILE = TMP / "local_runner.log"
SENT.clear()
lr._send("✅ 台股排程恢復：虛構工作", "「虛構工作」09:20 重跑成功，已恢復正常，不用處理。", silent=True)
check("恢復通知沒有送出去", not SENT, SENT)
check("恢復通知寫進 log", "只記錄、不推播：✅ 台股排程恢復：虛構工作" in lr.LOG_FILE.read_text(encoding="utf-8"))


class _J:
    label, alert_silent = "虛構工作", False


js = {"alerted": "2026-12-21"}
lr.alert_job_recovered(_J(), js)
check("alert_job_recovered：照樣清掉失敗紀錄，但不送", "alerted" not in js and not SENT, (js, SENT))
lr._send("⚠️ 台股排程失敗：虛構工作", "出錯了\n排程會自動再試；恢復正常時會再推「✅ 已恢復」。\n\n細節")
check("失敗通知照推", len(SENT) == 1 and SENT[0][0] == "⚠️ 台股排程失敗：虛構工作", SENT)
check("失敗通知不再說「會再推✅已恢復」", SENT and "會再推「✅ 已恢復」" not in SENT[0][1]
      and lr.RECOVER_NOTE_NEW in SENT[0][1], SENT)
src = [ln for ln in (MOD_DIR / "local_runner.py").read_text(encoding="utf-8").splitlines()
       if not ln.lstrip().startswith("#")]          # 註解裡提到的不算
src = "\n".join(src)
check("local_runner 裡每一句「會再推✅已恢復」都會被換掉（沒有別的寫法漏網）",
      src.count("會再推「✅ 已恢復」") == src.count(lr.RECOVER_NOTE_OLD), src.count("會再推「✅ 已恢復」"))

print("⑧ 沒碰到正式檔")
after = {p: _fp(p) for p in PROD}
check("正式的狀態檔、紀錄、通知檔都沒被改", after == BEFORE,
      {p.name: (BEFORE[p], after[p]) for p in PROD if BEFORE[p] != after[p]})

ok = all(RESULTS)
print(f"\n{'全部通過' if ok else '有沒過的'}：{sum(RESULTS)}/{len(RESULTS)}")
sys.exit(0 if ok else 1)
