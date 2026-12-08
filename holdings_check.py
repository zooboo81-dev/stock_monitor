r"""
持倉對帳提醒（2026-12-02 新增）：券商對帳單有新買賣、系統持倉（portfolio.csv）沒跟上 → 推播提醒。

起因：台新交割憑單每天晚上自動補進 data\trades\broker_statement.csv，但那支程式只補對帳單、不改 portfolio.csv；
      買進如果沒傳截圖給 bot、也沒手改，系統持倉就一直少算（盤中停損警示、晨間摘要、戰情室都跟著錯），
      只有剛好打開戰情室「對帳單與已實現」才看得到 ⚠️。

比對規則（跟戰情室 wealth-hub\statement.py 的 reconcile() 同一套，改一邊要改另一邊）：
  - 台新：broker_statement.csv 先進先出算到最後一天，每檔剩下的股數與成本（股名當鍵）。
  - 永豐：最新一份核對有過的月對帳單庫存 sinopac_holdings.csv（代號當鍵）。賣光那個月庫存是 0 筆，所以月份要看 sinopac_check.json。
  - portfolio.csv 每一檔（股數、成本都 > 0）：股數要等於「台新＋永豐」，成本差不超過 max(200 元, 0.1%)。
  - 對帳單上有、portfolio.csv 沒有的也算不一致。

推播：同一組不一致只推一次（狀態記在 data\trades\holdings_check_state.json，不進版控）；
      改好之後再出現新的不一致才會再推。不一致不算「工作失敗」；讀不懂檔案才算失敗（由本機準時跑推「失敗」）。
沒有對帳單檔（例如排程試跑的沙盒）→ 直接正常結束。

2026-12-08 起：比對之前先跑 holdings_autoapply.py——永豐有新的月對帳單就自動把 portfolio.csv 改好並 commit
（規則與保險寫在那支的檔頭；它不動的，照舊由這裡推不一致提醒）。

用法：
  py -3 -X utf8 holdings_check.py              檢查，有新的不一致就推播
  py -3 -X utf8 holdings_check.py --dry        只印結果，不推播、不寫狀態
  py -3 -X utf8 holdings_check.py --selftest   用假資料測規則（不讀真的檔）
排程：local_runner.py 工作 holdings_check（每天 08:40、21:50；台新憑單同步 21:30、永豐 08:20／21:10 之後）。
"""
from __future__ import annotations

import json
import os
import sys
from collections import defaultdict, deque
from datetime import datetime
from pathlib import Path

for _s in ("stdout", "stderr"):          # pythonw 沒有 stdout
    if getattr(sys, _s) is None:
        setattr(sys, _s, open(os.devnull, "w", encoding="utf-8"))

import pandas as pd

ROOT = Path(__file__).resolve().parent
TRADES = ROOT / "data" / "trades"
STATEMENT = TRADES / "broker_statement.csv"
SINO_HOLDINGS = TRADES / "sinopac_holdings.csv"
SINO_CHECK = TRADES / "sinopac_check.json"
STATE = TRADES / "holdings_check_state.json"
TITLE = "📒 系統持倉沒跟上對帳單"

# 同日處理順序：先入庫，再出庫，憑單缺漏最後收尾（同 wealth-hub statement.py）
_DAY_ORDER = {"配股": 0, "集保轉入": 0, "買進": 1, "券賣": 1, "賣出": 2, "券買": 2, "憑單缺漏": 3}


# ---------------------------------------------------------------- 計算（純函式）
def tssco_end(tx: pd.DataFrame) -> pd.DataFrame:
    """台新憑單先進先出 → 期末持股 name,shares,cost（只看現股多單；融券不影響持股）。"""
    t = tx.copy()
    t["date"] = pd.to_datetime(t["date"])
    t["_o"] = t["side"].map(_DAY_ORDER).fillna(2)
    t = t.sort_values(["date", "_o"], kind="stable")
    lots: dict[str, deque] = defaultdict(deque)
    for r in t.itertuples(index=False):
        n = int(r.shares)
        if r.side == "買進":
            lots[r.name].append([n, -float(r.net) / n if n else 0.0])
        elif r.side in ("集保轉入", "配股"):
            lots[r.name].append([n, 0.0])
        elif r.side in ("賣出", "憑單缺漏"):
            q = lots[r.name]
            while n and q:
                k = min(n, q[0][0])
                q[0][0] -= k
                n -= k
                if q[0][0] == 0:
                    q.popleft()
    rows = [{"name": k, "shares": sum(l[0] for l in q), "cost": round(sum(l[0] * l[1] for l in q))}
            for k, q in lots.items() if sum(l[0] for l in q) > 0]
    return pd.DataFrame(rows, columns=["name", "shares", "cost"])


def sinopac_latest(holdings: pd.DataFrame, check: dict) -> tuple[pd.DataFrame, str]:
    """永豐最新一份核對有過的月對帳單現股庫存 → (code,name,shares,cost, 'YYYYMM')。"""
    sts = [s for s in (check or {}).get("statements", []) if isinstance(s, dict) and s.get("ok") and s.get("ym")]
    empty = pd.DataFrame(columns=["code", "name", "shares", "cost"])
    if not sts:
        return empty, ""
    ym = max(str(s["ym"]) for s in sts)
    return sinopac_at(holdings, ym), ym


def sinopac_at(holdings: pd.DataFrame, ym: str) -> pd.DataFrame:
    """永豐某一個月份（'YYYYMM'）那份月對帳單的現股庫存 → code,name,shares,cost（那個月賣光＝0 筆）。"""
    empty = pd.DataFrame(columns=["code", "name", "shares", "cost"])
    if holdings is None or holdings.empty:
        return empty
    h = holdings[(holdings["ym"].astype(str) == ym) & (holdings["kind"].astype(str) == "現股")]
    out = pd.DataFrame({"code": h["code"].astype(str).str.strip(), "name": h["name"].astype(str),
                        "shares": pd.to_numeric(h["shares"], errors="coerce").fillna(0).astype(int),
                        "cost": pd.to_numeric(h["cost"], errors="coerce").fillna(0).round().astype(int)})
    out = out.groupby("code", as_index=False).agg(name=("name", "first"), shares=("shares", "sum"),
                                                  cost=("cost", "sum"))
    return out[out["shares"] > 0].reset_index(drop=True)


def reconcile(pf: pd.DataFrame, end: pd.DataFrame, sino: pd.DataFrame) -> list[dict]:
    """回傳每一檔的比對結果：name, broker, pf_shares, led_shares, pf_cost, led_cost, ok。"""
    e = {r.name: r for r in end.itertuples(index=False)}
    s = {r.code: r for r in sino.itertuples(index=False)}
    out, used_t, used_s = [], set(), set()
    for r in pf.itertuples(index=False):
        name, code = str(r.name), str(r.code).strip()
        sh, cost, src = 0, 0, []
        if name in e:
            sh += int(e[name].shares); cost += int(e[name].cost); src.append("台新"); used_t.add(name)
        if code in s:
            sh += int(s[code].shares); cost += int(s[code].cost); src.append("永豐"); used_s.add(code)
        pf_sh = int(round(float(r.shares_n)))
        pf_cost = round(float(r.shares_n) * float(r.cost_n))
        ok = sh == pf_sh and abs(cost - pf_cost) <= max(200, pf_cost * 0.001)
        out.append({"name": name, "broker": "＋".join(src) or "—", "pf_shares": pf_sh, "led_shares": sh,
                    "pf_cost": pf_cost, "led_cost": cost, "ok": ok})
    for name, r in e.items():
        if name not in used_t:
            out.append({"name": name, "broker": "台新", "pf_shares": 0, "led_shares": int(r.shares),
                        "pf_cost": 0, "led_cost": int(r.cost), "ok": False})
    for code, r in s.items():
        if code not in used_s:
            out.append({"name": str(r.name), "broker": "永豐", "pf_shares": 0, "led_shares": int(r.shares),
                        "pf_cost": 0, "led_cost": int(r.cost), "ok": False})
    return out


def signature(bad: list[dict]) -> str:
    """同一組不一致只推一次：用（股名、兩邊股數、兩邊成本）當指紋。"""
    return "|".join(sorted(f"{b['name']}:{b['pf_shares']}:{b['led_shares']}:{b['pf_cost']}:{b['led_cost']}"
                           for b in bad))


def last_trade(tx: pd.DataFrame, name: str) -> str:
    """台新那檔最近一筆成交（給推播一句「最近一筆 11/20 買進 3,000 股」）。"""
    t = tx[(tx["name"] == name) & tx["side"].isin(["買進", "賣出"])]
    if t.empty:
        return ""
    r = t.sort_values("date", kind="stable").iloc[-1]
    d = pd.Timestamp(r["date"])
    return f"最近一筆 {d.month}/{d.day} {r['side']} {int(r['shares']):,} 股"


def message(bad: list[dict], tx: pd.DataFrame, sino_ym: str) -> str:
    lines = []
    for b in bad:
        if b["pf_shares"] != b["led_shares"]:
            what = f"系統 {b['pf_shares']:,} 股、對帳單 {b['led_shares']:,} 股"
        else:
            what = f"股數對、成本差 {b['pf_cost'] - b['led_cost']:+,} 元"
        extra = last_trade(tx, b["name"]) if "台新" in b["broker"] else ""
        if "永豐" in b["broker"] and sino_ym:
            extra = (extra + "；" if extra else "") + f"永豐依 {sino_ym[:4]}-{sino_ym[4:]} 月對帳單"
        lines.append(f"・{b['name']}（{b['broker']}）：{what}" + (f"（{extra}）" if extra else ""))
    return ("\n".join(lines) + "\n\n停損警示、晨間摘要、戰情室都用系統持倉，沒改會跟著錯。"
            "明細在戰情室「對帳單與已實現」→ 持倉對帳。把這則訊息給 Claude 看就能改。"
            "\n（永豐只有當月有成交才寄月對帳單：這個月在永豐買賣的，要等下個月初才對得上。）")


# ---------------------------------------------------------------- 讀檔＋推播
def _read_state() -> dict:
    try:
        v = json.loads(STATE.read_text(encoding="utf-8"))
        return v if isinstance(v, dict) else {}
    except (OSError, ValueError):
        return {}


def run(dry: bool = False) -> int:
    if not STATEMENT.exists():
        print("沒有台新對帳單檔（沙盒或還沒同步過）→ 跳過")
        return 0
    # 永豐有新的月對帳單 → 先自動把系統持倉改好（規則在 holdings_autoapply.py），再照常比對。
    # 自動更新自己出錯不擋後面的比對與提醒，但這次工作算失敗（由本機準時跑推「沒跑成」）。
    auto_rc = 0
    try:
        import holdings_autoapply
        holdings_autoapply.run(dry=dry)
    except Exception:
        import traceback
        print("⚠️ 自動更新持倉出錯（後面的比對照常做）：")
        traceback.print_exc(file=sys.stdout)
        auto_rc = 1
    import holdings
    pf = holdings.load_positions()
    tx = pd.read_csv(STATEMENT, dtype={"name": str})
    sino_h = pd.read_csv(SINO_HOLDINGS, dtype=str) if SINO_HOLDINGS.exists() else pd.DataFrame()
    try:
        check = json.loads(SINO_CHECK.read_text(encoding="utf-8")) if SINO_CHECK.exists() else {}
    except ValueError:
        check = {}
    sino, ym = sinopac_latest(sino_h, check)
    res = reconcile(pf, tssco_end(tx), sino)
    bad = [r for r in res if not r["ok"]]
    print(f"持倉對帳：{len(res) - len(bad)}/{len(res)} 一致（台新憑單到 {tx['date'].max()}；永豐 {ym or '無'}）")
    for b in bad:
        print(f"  ⚠️ {b['name']}（{b['broker']}）系統 {b['pf_shares']:,} 股／{b['pf_cost']:,} 元 vs "
              f"對帳單 {b['led_shares']:,} 股／{b['led_cost']:,} 元")
    if dry:
        return auto_rc
    st = _read_state()
    sig = signature(bad)
    now = datetime.now().isoformat(timespec="seconds")
    if not bad:
        if st.get("sig"):
            print("先前的不一致已經改好")
        STATE.write_text(json.dumps({"sig": "", "checked_at": now}, ensure_ascii=False, indent=1), encoding="utf-8")
        return auto_rc
    if sig == st.get("sig"):
        print("同一組不一致已經推過，不重複推")
        st["checked_at"] = now
        STATE.write_text(json.dumps(st, ensure_ascii=False, indent=1), encoding="utf-8")
        return auto_rc
    import telegram_notify
    telegram_notify.send(TITLE, message(bad, tx, ym))
    STATE.write_text(json.dumps({"sig": sig, "pushed_at": now, "checked_at": now}, ensure_ascii=False, indent=1),
                     encoding="utf-8")
    print("已推播")
    return auto_rc


# ---------------------------------------------------------------- 自我測試（假資料，名稱都是虛構的）
def selftest() -> int:
    fails, n = [], [0]

    def eq(label, got, want):
        n[0] += 1
        if got != want:
            fails.append(f"{label}：得到 {got!r}，應該 {want!r}")

    cols = ["date", "name", "side", "shares", "net"]
    tx = pd.DataFrame([
        ["2026-01-05", "甲電子", "買進", 2000, -200300],
        ["2026-01-06", "甲電子", "買進", 1000, -110100],
        ["2026-02-01", "甲電子", "賣出", 1500, 160000],      # 先進先出：第一批剩 500
        ["2026-03-01", "乙科技", "買進", 1000, -50070],
        ["2026-03-01", "乙科技", "賣出", 1000, 52000],       # 當沖：同日先買後賣
        ["2026-04-01", "丙材料", "集保轉入", 50, 0],
        ["2026-04-02", "丙材料", "配股", 10, 0],
        ["2026-05-01", "丁航運", "買進", 400, -40040],
        ["2026-06-01", "丁航運", "憑單缺漏", 400, 0],         # 有買沒有賣出憑單 → 移出
        ["2026-06-02", "戊生技", "賣出", 1000, 30000],       # 找不到買進 → 不影響持股
    ], columns=cols)
    end = tssco_end(tx).set_index("name")
    eq("甲電子剩下股數", int(end.loc["甲電子", "shares"]), 1500)
    eq("甲電子成本（500 股第一批＋1000 股第二批）", int(end.loc["甲電子", "cost"]), round(500 * 100.15 + 110100))
    eq("當沖不留持股", "乙科技" in end.index, False)
    eq("集保轉入＋配股 0 成本", (int(end.loc["丙材料", "shares"]), int(end.loc["丙材料", "cost"])), (60, 0))
    eq("憑單缺漏移出", "丁航運" in end.index, False)
    eq("找不到買進的賣出", "戊生技" in end.index, False)

    hold = pd.DataFrame([
        ["202601", "現股", "9901", "己ETF", "3000", "30000"],
        ["202602", "現股", "9901", "己ETF", "5000", "50000"],
        ["202602", "融資", "9902", "庚半導", "1000", "9999"],
    ], columns=["ym", "kind", "code", "name", "shares", "cost"])
    chk = {"statements": [{"ym": "202601", "ok": True}, {"ym": "202602", "ok": True}, {"ym": "202603", "ok": False}]}
    sino, ym = sinopac_latest(hold, chk)
    eq("永豐取最新一份核對有過的", ym, "202602")
    eq("永豐只算現股", list(sino["code"]), ["9901"])
    sold, ym2 = sinopac_latest(hold, {"statements": chk["statements"] + [{"ym": "202604", "ok": True}]})
    eq("賣光那個月庫存 0 筆 → 不可以退回舊月份", (len(sold), ym2), (0, "202604"))
    eq("沒有對帳單", sinopac_latest(hold, {})[1], "")

    def pf(rows):
        d = pd.DataFrame(rows, columns=["code", "name", "shares_n", "cost_n"])
        return d

    good = pf([["9801", "甲電子", 1500, round(int(end.loc["甲電子", "cost"]) / 1500, 2)],
               ["9802", "丙材料", 60, 0.01], ["9901", "己ETF", 5000, 10.0]])
    res = reconcile(good, tssco_end(tx), sino)
    eq("全部一致", [r["ok"] for r in res], [True, True, True])
    eq("券商欄", [r["broker"] for r in res], ["台新", "台新", "永豐"])

    short = pf([["9801", "甲電子", 1000, 100.0], ["9802", "丙材料", 60, 0.01], ["9901", "己ETF", 5000, 10.0]])
    bad = [r for r in reconcile(short, tssco_end(tx), sino) if not r["ok"]]
    eq("少股數抓得到", [(b["name"], b["pf_shares"], b["led_shares"]) for b in bad], [("甲電子", 1000, 1500)])
    miss = [r for r in reconcile(pf([["9801", "甲電子", 1500, round(int(end.loc["甲電子", "cost"]) / 1500, 2)]]),
                                 tssco_end(tx), sino) if not r["ok"]]
    eq("對帳單有、持倉沒有也抓", sorted(b["name"] for b in miss), ["丙材料", "己ETF"])
    both = reconcile(pf([["9901", "己ETF", 6000, 10.0]]),
                     pd.DataFrame([["己ETF", 1000, 10000]], columns=["name", "shares", "cost"]), sino)
    eq("同一檔兩家加總", (both[0]["broker"], both[0]["led_shares"], both[0]["ok"]), ("台新＋永豐", 6000, True))
    cost_off = reconcile(pf([["9901", "己ETF", 5000, 10.5]]), tssco_end(tx.iloc[:0]), sino)
    eq("成本差超過容許也算不一致", cost_off[0]["ok"], False)
    eq("指紋不受順序影響", signature(bad + miss), signature(miss + bad))
    msg = message(bad, tx, ym)
    eq("推播寫出最近一筆", "最近一筆 2/1 賣出 1,500 股" in msg, True)

    if fails:
        print("❌ 自我測試失敗：")
        for f in fails:
            print("  - " + f)
        return 1
    print(f"✅ 自我測試全部通過（{n[0]} 項）")
    return 0


if __name__ == "__main__":
    os.chdir(ROOT)
    sys.path.insert(0, str(ROOT))
    if "--selftest" in sys.argv:
        sys.exit(selftest())
    sys.exit(run(dry="--dry" in sys.argv))
