r"""
永豐月對帳單 → 自動更新系統持倉（portfolio.csv）。由 holdings_check.py 每次開跑時先呼叫（不是獨立排程）。

起因：永豐的買賣只會出現在下個月初的月對帳單；對帳單同步只存對帳單、不改 portfolio.csv，
      以前要等「持倉對帳提醒」推播後手動改。現在新的一份對帳單進來就自動改。

規則（寧可不改，也不要改錯）：
  1. 只在「有比上次處理過的更新的一份、而且核對有過的永豐月對帳單」時動作，每一份只處理一次
     （處理到哪一份記在 data\trades\holdings_autoapply_state.json，不進版控）。
     第一次跑（沒有紀錄）只記下目前最新那一份，不改任何東西。
  2. 只看「這一份跟上次處理的那一份相比，庫存有變」的代號。
  3. 那個代號的系統持倉要剛好等於「台新憑單算出來的＋上一份永豐對帳單」（股數相同、成本差在容許內）才改；
     對不上＝可能已經手動改過或傳過截圖 → 不動它，交給原本的不一致提醒。
     系統持倉已經等於「台新＋這一份」＝早就跟上了 → 什麼都不做、也不提。
  4. 改成「台新憑單算出來的＋這一份永豐對帳單」：股數、均價；股數變多時停損＝均價 ×0.75（同截圖入帳的慣例）；
     賣光就拿掉那一列（定存區 income 的列留著、股數改 0，同截圖入帳的慣例）；
     全新的代號加一列（類別「待分類」；查不到上市／上櫃就不加）。
     對帳單上那個代號有「現股」以外的庫存（零股、融資…）→ 不自動改（持倉對帳只算現股，自動改會少算）。
  5. 動手前的保險：portfolio.csv 有還沒 commit 的手動修改、資料夾在合併中、不在 main、檔案格式重寫後不一樣、
     有成交截圖的提案還在等回覆（那份提案回 OK 時會整份蓋回去）→ 這次不動，下次再試。
     寫之前先用同一套對帳規則驗一次改完的結果，不過就不寫。
  6. 寫完自己 commit（用「本機準時跑」的身分，下一輪排程同步時會推上 GitHub），再推播一則「已更新」。

用法：
  py -3 -X utf8 holdings_autoapply.py --dry        只印會怎麼改，不寫任何檔
  py -3 -X utf8 holdings_autoapply.py --selftest   用假資料測規則（不讀寫真的檔）
"""
from __future__ import annotations

import csv
import hashlib
import io
import json
import os
import subprocess
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path

for _s in ("stdout", "stderr"):          # pythonw 沒有 stdout
    if getattr(sys, _s) is None:
        setattr(sys, _s, open(os.devnull, "w", encoding="utf-8"))

import pandas as pd

ROOT = Path(__file__).resolve().parent
TRADES = ROOT / "data" / "trades"
PORTFOLIO = ROOT / "portfolio.csv"
STATEMENT = TRADES / "broker_statement.csv"
SINO_HOLDINGS = TRADES / "sinopac_holdings.csv"
SINO_CHECK = TRADES / "sinopac_check.json"
QUOTES = TRADES / "tw_quotes.json"
STATE = TRADES / "holdings_autoapply_state.json"

FIELDS = ["code", "name", "market", "shares", "cost", "category", "stop_loss", "entry_date", "hold_type"]
STOP_RATIO = 0.75
NEW_CATEGORY = "待分類"
NEW_HOLD_TYPE = "core"
TITLE = "📒 已依永豐對帳單更新持倉"
RUNNER_NAME = "本機準時跑"                       # 跟 local_runner.py 同一個身分：排程同步才會代推
RUNNER_EMAIL = "local-runner@stock-monitor.local"
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


# ---------------------------------------------------------------- 小工具
def _num(x) -> float:
    import holdings
    return holdings.to_num(x)


def _fmt_price(v: float) -> str:
    s = f"{v:.2f}".rstrip("0").rstrip(".")
    return s or "0"


def _stop_of(avg: float) -> str:
    s = round(avg * STOP_RATIO)
    return str(s) if s > 0 else _fmt_price(round(avg * STOP_RATIO, 2))


def _cost_ok(a: float, b: float) -> bool:
    """成本容許差：同 holdings_check.reconcile()。"""
    return abs(a - b) <= max(200, abs(a) * 0.001)


def parse_portfolio(raw: bytes) -> tuple[list[dict], str]:
    """把 portfolio.csv 的原始內容拆成一列一列（全部當字串）。
    照原樣寫回去如果跟原檔不是一模一樣（多了欄位、引號、編碼怪）→ 丟 ValueError，自動更新就不碰這個檔。"""
    text = raw.decode("utf-8")           # 有 BOM 或不是 UTF-8 → 重寫後會不一樣／這裡就丟例外
    eol = "\r\n" if "\r\n" in text else "\n"
    rd = csv.DictReader(io.StringIO(text, newline=""))
    if rd.fieldnames != FIELDS:
        raise ValueError(f"欄位跟預期不一樣：{rd.fieldnames}")
    rows = []
    for r in rd:
        if None in r or any(v is None for v in r.values()):
            raise ValueError("有一列的欄位數不對")
        rows.append({k: r[k] for k in FIELDS})
    if dump_portfolio(rows, eol) != raw:
        raise ValueError("照原樣重寫後跟原檔不一樣")
    return rows, eol


def dump_portfolio(rows: list[dict], eol: str) -> bytes:
    buf = io.StringIO(newline="")
    w = csv.DictWriter(buf, fieldnames=FIELDS, lineterminator=eol)
    w.writeheader()
    for r in rows:
        w.writerow({k: r.get(k, "") for k in FIELDS})
    return buf.getvalue().encode("utf-8")


def _replace(src: Path, dst: Path) -> None:
    """換檔；目的檔剛好被別的程式開著會失敗 → 重試幾次。"""
    for i in range(8):
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            if i == 7:
                raise
            time.sleep(0.5)


# ---------------------------------------------------------------- 規則（純函式）
def plan(rows: list[dict], end: pd.DataFrame, prev: pd.DataFrame, new: pd.DataFrame, market_of,
         blocked=frozenset()) -> tuple:
    """rows＝portfolio.csv 每一列；end＝台新憑單期末（name,shares,cost）；
    prev／new＝上次處理的／這次的永豐庫存（code,name,shares,cost）；market_of(code) → 'TSE'／'OTC'／None；
    blocked＝對帳單上有「現股」以外庫存的代號（不自動改）。
    回傳 (改完的 rows, 改了什麼 list[str], 沒改的 list[str], 動到的代號 list[str])。不改傳進來的 rows。"""
    rows = [dict(r) for r in rows]
    e = {str(r.name): (int(r.shares), int(r.cost)) for r in end.itertuples(index=False)}
    p = {str(r.code): (str(r.name), int(r.shares), int(r.cost)) for r in prev.itertuples(index=False)}
    n = {str(r.code): (str(r.name), int(r.shares), int(r.cost)) for r in new.itertuples(index=False)}
    done, skipped, touched = [], [], []
    for code in sorted(set(p) | set(n)):
        sname = (n.get(code) or p.get(code))[0]
        ps, pc = p.get(code, ("", 0, 0))[1:]
        ns, nc = n.get(code, ("", 0, 0))[1:]
        if (ps, pc) == (ns, nc):
            continue
        idx = [i for i, r in enumerate(rows) if str(r["code"]).strip() == code]
        label = f"{sname} {code}"
        if len(idx) > 1:
            skipped.append(f"{label}：系統持倉有 {len(idx)} 列同代號，沒自動改")
            continue
        row = rows[idx[0]] if idx else None
        name = str(row["name"]) if row else sname
        ts, tc = e.get(name, (0, 0))
        pf_sh_f = _num(row["shares"]) if row else 0.0
        pf_cost = round(pf_sh_f * _num(row["cost"])) if row else 0
        sh, cost = ts + ns, tc + nc
        if pf_sh_f == sh and _cost_ok(pf_cost, cost):
            continue                                    # 系統持倉早就跟上這一份了（手動改過、或只差幾塊錢）
        if code in blocked:
            skipped.append(f"{label}：對帳單上有零股或融資之類的庫存，沒自動改")
            continue
        if pf_sh_f != int(pf_sh_f) or int(pf_sh_f) != ts + ps or not _cost_ok(pf_cost, tc + pc):
            skipped.append(f"{label}：系統持倉 {pf_sh_f:,.0f} 股跟上一份對帳單（{ts + ps:,} 股）對不上，"
                           f"可能已經手動改過，沒自動改")
            continue
        pf_sh = int(pf_sh_f)
        if sh == 0:
            if row is None:
                continue
            if str(row["hold_type"]).strip() == "income":      # 定存區：留著當預留列
                row["shares"], row["cost"] = "0", "0"
                done.append(f"{label}：{pf_sh:,} 股 → 賣光，回到定存區預留列（0 股）")
            else:
                rows.pop(idx[0])
                done.append(f"{label}：{pf_sh:,} 股 → 賣光，已從持倉拿掉")
            touched.append(code)
            continue
        avg = round(cost / sh, 2)
        if avg <= 0:
            skipped.append(f"{label}：對帳單成本是 0，沒自動改")
            continue
        if row is not None:
            row["shares"], row["cost"] = str(sh), _fmt_price(avg)
            if sh > pf_sh:
                row["stop_loss"] = _stop_of(avg)
            stop_txt = f"，停損 {row['stop_loss']}" if str(row["stop_loss"]).strip() else ""
            done.append(f"{label}：{pf_sh:,} → {sh:,} 股，均價 {_fmt_price(avg)}{stop_txt}")
        else:
            mk = market_of(code)
            if mk not in ("TSE", "OTC"):
                skipped.append(f"{label}：新代號查不到是上市還是上櫃，沒自動加")
                continue
            new_row = {"code": code, "name": sname, "market": mk, "shares": str(sh), "cost": _fmt_price(avg),
                       "category": NEW_CATEGORY, "stop_loss": _stop_of(avg), "entry_date": "",
                       "hold_type": NEW_HOLD_TYPE}
            at = next((i for i, r in enumerate(rows) if _num(r["shares"]) <= 0), len(rows))   # 排在預留列前面
            rows.insert(at, new_row)
            done.append(f"{label}：新持股 {sh:,} 股，均價 {_fmt_price(avg)}，停損 {new_row['stop_loss']}"
                        f"（類別先記「{NEW_CATEGORY}」）")
        touched.append(code)
    return rows, done, skipped, touched


def other_kinds(holdings: pd.DataFrame, yms) -> frozenset:
    """這幾份對帳單裡，有「現股」以外庫存（零股、融資…）的代號。"""
    if holdings is None or holdings.empty:
        return frozenset()
    h = holdings[holdings["ym"].astype(str).isin([str(y) for y in yms]) & (holdings["kind"].astype(str) != "現股")]
    return frozenset(h["code"].astype(str).str.strip())


def pick(check: dict, applied: str) -> tuple[str, str]:
    """回傳 (要做什麼, 最新一份的月份)：'none' 沒有對帳單、'init' 第一次只記錄、'same' 沒有更新的、'apply' 要處理。"""
    yms = sorted(str(s["ym"]) for s in (check or {}).get("statements", [])
                 if isinstance(s, dict) and s.get("ok") and s.get("ym"))
    if not yms:
        return "none", ""
    latest = yms[-1]
    if not applied:
        return "init", latest
    if latest <= applied:
        return "same", latest
    return "apply", latest


# ---------------------------------------------------------------- git（只碰 portfolio.csv）
def _git(root: Path, *args) -> tuple[int, str]:
    try:
        r = subprocess.run(["git", *args], cwd=root, capture_output=True, text=True, encoding="utf-8",
                           errors="replace", timeout=60, creationflags=NO_WINDOW,
                           env=dict(os.environ, GIT_TERMINAL_PROMPT="0", GCM_INTERACTIVE="Never"))
        return r.returncode, ((r.stdout or "") + (r.stderr or "")).strip()
    except Exception as ex:                                   # 沒裝 git、逾時
        return 125, str(ex)


def repo_block(root: Path) -> str:
    """現在不適合動 portfolio.csv 的原因；空字串＝可以。資料夾不是 git 倉庫的根目錄（例如排程試跑的沙盒）也算不適合。"""
    gd = root / ".git"
    if not gd.exists():
        return "這個資料夾不是 git 倉庫"
    if any((gd / x).exists() for x in ("rebase-merge", "rebase-apply", "MERGE_HEAD", "CHERRY_PICK_HEAD",
                                       "REVERT_HEAD", "index.lock")):
        return "資料夾裡有做到一半的 git 動作"
    rc, br = _git(root, "rev-parse", "--abbrev-ref", "HEAD")
    if rc != 0 or br != "main":
        return f"目前不在 main 分支（{br[:40]}）"
    rc, out = _git(root, "status", "--porcelain", "--", "portfolio.csv")
    if rc != 0:
        return f"git 讀不到狀態（{out[:60]}）"
    if out.strip():
        return "portfolio.csv 有還沒 commit 的修改"
    pending = root / "data" / "telegram_intake_pending.json"     # 截圖入帳的提案：回 OK 時會把提案當時的整份持倉寫回去
    if pending.exists():
        try:
            if json.loads(pending.read_text(encoding="utf-8")) is not None:
                return "有成交截圖的提案還在等回覆（回 OK 或取消之後才會自動改）"
        except (OSError, ValueError):
            return "截圖提案檔讀不懂"
    return ""


def commit(root: Path, n: int) -> str:
    """只 commit portfolio.csv。回傳空字串＝成功，否則是原因。"""
    rc, out = _git(root, "-c", f"user.name={RUNNER_NAME}", "-c", f"user.email={RUNNER_EMAIL}",
                   "commit", "-m", f"持倉自動更新：依永豐月對帳單（{n} 檔）", "--", "portfolio.csv")
    return "" if rc == 0 else out[-200:]


# ---------------------------------------------------------------- 主流程
def _read_json(p: Path) -> dict:
    try:
        v = json.loads(p.read_text(encoding="utf-8"))
        return v if isinstance(v, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_state(ym: str, note: str) -> None:
    tmp = STATE.with_suffix(".tmp")
    tmp.write_text(json.dumps({"_說明": "永豐月對帳單自動更新持倉：處理到哪一份（holdings_autoapply.py 寫的）",
                               "sinopac_ym": ym, "at": datetime.now().isoformat(timespec="seconds"),
                               "note": note}, ensure_ascii=False, indent=1), encoding="utf-8")
    _replace(tmp, STATE)


def _market_of(code: str):
    q = _read_json(QUOTES).get("quotes")
    m = (q or {}).get(code) if isinstance(q, dict) else None
    return m.get("market") if isinstance(m, dict) else None


def verify(new_bytes: bytes, end: pd.DataFrame, sino_new: pd.DataFrame, touched: list[str]) -> list[str]:
    """把改完的內容用持倉對帳的同一套規則驗一次：動到的代號都要對得上。回傳對不上的名稱。"""
    import holdings
    import holdings_check as hc
    fd, tmp = tempfile.mkstemp(suffix=".csv")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(new_bytes)
        pf = holdings.load_positions(tmp)
    finally:
        try:
            os.unlink(tmp)
        except OSError:
            pass
    names = {str(r.code): str(r.name) for r in sino_new.itertuples(index=False)}
    names.update({str(r.code).strip(): str(r.name) for r in pf.itertuples(index=False)})
    want = {names.get(c, c) for c in touched}
    res = hc.reconcile(pf, end, sino_new)
    bad = [r["name"] for r in res if not r["ok"] and r["name"] in want]
    codes_left = set(pf["code"].astype(str).str.strip())
    new_codes = set(sino_new["code"].astype(str))
    bad += [c for c in touched if c in new_codes and c not in codes_left]
    return bad


def run(dry: bool = False) -> int:
    """回傳 0＝正常（包含「這次不動」）。出例外由呼叫的人處理。"""
    import holdings_check as hc
    if not STATEMENT.exists() or not SINO_CHECK.exists() or not PORTFOLIO.exists():
        return 0                                               # 沙盒或還沒同步過
    check = _read_json(SINO_CHECK)
    st = _read_json(STATE)
    applied = str(st.get("sinopac_ym") or "")
    what, latest = pick(check, applied)
    if what in ("none", "same"):
        return 0
    tag = f"{latest[:4]}-{latest[4:]}"
    if what == "init":
        print(f"自動更新持倉：第一次跑，記下目前最新的永豐對帳單 {tag}，不改持倉")
        if not dry:
            _save_state(latest, "第一次：只記錄")
        return 0

    print(f"自動更新持倉：永豐有新的月對帳單 {tag}（上次處理到 {applied[:4]}-{applied[4:]}）")
    block = repo_block(ROOT)
    if block:
        print(f"  這次先不動：{block}（下次再試）")
        return 0
    raw = PORTFOLIO.read_bytes()
    try:
        rows, eol = parse_portfolio(raw)
    except (ValueError, UnicodeDecodeError) as ex:
        print(f"  這次先不動：portfolio.csv {ex}（下次再試）")
        return 0
    sino_h = pd.read_csv(SINO_HOLDINGS, dtype=str) if SINO_HOLDINGS.exists() else pd.DataFrame()
    ok_yms = {str(s["ym"]) for s in check.get("statements", []) if isinstance(s, dict) and s.get("ok")}
    if applied not in ok_yms:
        print(f"  上次處理的那一份（{applied}）現在不在核對有過的清單裡 → 不自動改，交給不一致提醒")
        if not dry:
            _save_state(latest, f"{applied} 不在清單，沒自動改")
        return 0
    tx = pd.read_csv(STATEMENT, dtype={"name": str})
    end = hc.tssco_end(tx)
    prev = hc.sinopac_at(sino_h, applied)
    new = hc.sinopac_at(sino_h, latest)
    new_rows, done, skipped, touched = plan(rows, end, prev, new, _market_of, other_kinds(sino_h, (applied, latest)))
    for d in done:
        print("  ✏️ " + d)
    for s in skipped:
        print("  ⏭️ " + s)
    if not done:
        print("  沒有要自動改的")
        if not dry:
            _save_state(latest, "沒有要改的" + ("；" + "；".join(skipped) if skipped else ""))
        return 0
    new_bytes = dump_portfolio(new_rows, eol)
    bad = verify(new_bytes, end, new, touched)
    if bad:
        print(f"  改完自己驗不過（{'、'.join(bad)}）→ 不寫檔，交給不一致提醒")
        if not dry:
            _save_state(latest, "驗不過，沒自動改")
        return 0
    if dry:
        print("  （--dry：只印不寫）")
        return 0
    if PORTFOLIO.read_bytes() != raw:
        print("  portfolio.csv 剛剛被別的程式改了 → 這次先不動（下次再試）")
        return 0
    tmp = TRADES / "portfolio_autoapply.tmp"                    # data\trades 不進版控；跟 portfolio.csv 同一顆磁碟
    tmp.write_bytes(new_bytes)
    try:
        _replace(tmp, PORTFOLIO)
    except PermissionError:
        try:
            tmp.unlink()
        except OSError:
            pass
        print("  portfolio.csv 被別的程式開著（例如 Excel）→ 這次先不動（下次再試）")
        return 0
    err = commit(ROOT, len(done))
    print("  已寫入 portfolio.csv" + ("、已 commit（下一輪排程同步會推上 GitHub）" if not err else f"；⚠️ commit 失敗：{err}"))
    try:        # 最後才記「處理過」：沒記到也沒關係，下次跑會看到系統持倉已經跟上，補記就好，不會重複改
        _save_state(latest, "；".join(done))
    except OSError as ex:
        print(f"  ⚠️ 處理紀錄沒寫成（下次會補記）：{ex}")
    body = f"永豐 {tag} 月對帳單進來了，系統持倉已經自動跟上：\n" + "\n".join("・" + d for d in done)
    if skipped:
        body += ("\n\n下面這幾檔沒自動改（之後也不會自己改；如果真的對不上，會另外收到「系統持倉沒跟上對帳單」的提醒）：\n"
                 + "\n".join("・" + s for s in skipped))
    if err:
        body += "\n\n⚠️ 檔案改好了，但是沒存進版本紀錄（雲端版暫時不會跟著動）。把這則訊息給 Claude 看就能查。"
    try:
        import telegram_notify
        telegram_notify.send(TITLE, body)
    except Exception as ex:                                    # 推播失敗不影響已經寫好的持倉
        print(f"  ⚠️ 推播沒送出：{ex}")
    return 0


# ---------------------------------------------------------------- 自我測試（假資料，名稱與數字都是虛構的；不讀寫真的檔）
def _selftest_rules(eq) -> None:
    def row(code, name, sh, cost, stop="", cat="甲類", mk="TSE", ht="core"):
        return {"code": code, "name": name, "market": mk, "shares": str(sh), "cost": str(cost),
                "category": cat, "stop_loss": str(stop), "entry_date": "", "hold_type": ht}

    def sino(*r):
        return pd.DataFrame(list(r), columns=["code", "name", "shares", "cost"])

    def tend(*r):
        return pd.DataFrame(list(r), columns=["name", "shares", "cost"])

    mk = {"9903": "OTC", "9901": "TSE"}.get
    # 己ETF 的停損故意填 23（不是 40×0.75＝30），才分得出「有沒有重算停損」
    base = [row("9801", "甲電子", 1000, 100.0, 75), row("9901", "己ETF", 5000, 40, 23, cat="乙類"),
            row("9811", "預留金", 0, 0, cat="丙類", ht="income")]
    no_t = tend()
    P = sino(["9901", "己ETF", 5000, 200000])           # 上一份
    N = sino(["9901", "己ETF", 8000, 296000])           # 這一份（加碼到 8,000 股）

    def with_etf(sh, cost, stop=23):
        return [dict(base[0]), row("9901", "己ETF", sh, cost, stop, cat="乙類"), dict(base[2])]

    # 加碼
    r, done, skip, touched = plan(base, no_t, P, N, mk)
    eq("加碼：股數均價停損", (r[1]["shares"], r[1]["cost"], r[1]["stop_loss"]), ("8000", "37", "28"))
    eq("加碼：其他列原封不動", (r[0], r[2]), (base[0], base[2]))
    eq("加碼：類別不變", r[1]["category"], "乙類")
    eq("加碼：有一則說明、沒有略過", (len(done), skip, touched), (1, [], ["9901"]))
    eq("不改傳進來的 rows", base[1]["shares"], "5000")

    # 減碼：停損不動
    r, done, skip, _ = plan(base, no_t, P, sino(["9901", "己ETF", 2000, 80000]), mk)
    eq("減碼：股數變少、停損不動", (r[1]["shares"], r[1]["cost"], r[1]["stop_loss"]), ("2000", "40", "23"))
    # 只有成本變（股數一樣）：改均價、停損不動
    r, done, skip, _ = plan(base, no_t, P, sino(["9901", "己ETF", 5000, 190000]), mk)
    eq("只有成本變：改均價", (r[1]["shares"], r[1]["cost"], r[1]["stop_loss"], len(done)), ("5000", "38", "23", 1))

    # 賣光：拿掉那一列
    r, done, skip, touched = plan(base, no_t, P, sino(), mk)
    eq("賣光：列被拿掉", [x["code"] for x in r], ["9801", "9811"])
    eq("賣光：有說明", (len(done), touched), (1, ["9901"]))

    # 系統持倉早就跟上這一份（手動改過）→ 什麼都不做、也不提
    hand = with_etf(8000, 37, 28)
    r, done, skip, touched = plan(hand, no_t, P, N, mk)
    eq("早就跟上：不動也不提", (r, done, skip, touched), (hand, [], [], []))
    # 系統持倉跟上一份、這一份都對不上 → 不動、列進略過
    odd = with_etf(6000, 40)
    r, done, skip, touched = plan(odd, no_t, P, N, mk)
    eq("兩份都對不上：不動", (r, done, touched, len(skip)), (odd, [], [], 1))
    near = with_etf(5025, 39.8)                          # 成本只差 5 元、股數差 25 股
    r, done, skip, _ = plan(near, no_t, P, N, mk)
    eq("成本對、股數差一點也不動", (r, done, len(skip)), (near, [], 1))
    off = with_etf(5000, 46)
    r, done, skip, _ = plan(off, no_t, P, N, mk)
    eq("股數對、成本差太多也不動", (r, done, len(skip)), (off, [], 1))
    # 成本容許差的邊界：差 200 元可以、差 250 元不行
    r, done, skip, _ = plan(with_etf(5000, 40.04), no_t, P, N, mk)
    eq("成本差 200 元：照改", (len(done), skip), (1, []))
    r, done, skip, _ = plan(with_etf(5000, 40.05), no_t, P, N, mk)
    eq("成本差 250 元：不動", (done, len(skip)), ([], 1))

    # 同一檔台新也有：系統＝台新＋永豐
    both = [row("9901", "己ETF", 6000, 40.5, 23)]
    t = tend(["己ETF", 1000, 43000])
    r, done, skip, _ = plan(both, t, P, N, mk)
    eq("兩家都有：股數相加", r[0]["shares"], "9000")
    eq("兩家都有：均價＝總成本÷總股數", r[0]["cost"], _fmt_price(round((43000 + 296000) / 9000, 2)))
    r, done, skip, _ = plan(both, t, P, sino(), mk)
    eq("永豐賣光、台新還有：留下台新的", (r[0]["shares"], r[0]["cost"], len(r)), ("1000", "43", 1))

    # 全新代號
    r, done, skip, touched = plan(base, no_t, sino(), sino(["9903", "庚半導", 2000, 100300]), mk)
    eq("新代號：排在預留列前面", [x["code"] for x in r], ["9801", "9901", "9903", "9811"])
    eq("新代號：內容", (r[2]["market"], r[2]["shares"], r[2]["cost"], r[2]["stop_loss"], r[2]["category"],
                    r[2]["hold_type"]), ("OTC", "2000", "50.15", "38", NEW_CATEGORY, NEW_HOLD_TYPE))
    r, done, skip, touched = plan(base, no_t, sino(), sino(["9904", "辛光電", 2000, 100300]), mk)
    eq("新代號查不到上市上櫃：不加", (len(r), done, touched, len(skip)), (3, [], [], 1))
    r, done, skip, _ = plan(base, tend(["庚半導", 1000, 50000]), sino(), sino(["9903", "庚半導", 2000, 100300]), mk)
    eq("新代號但台新憑單也有同名（系統卻沒有）：不加", (len(r), done, len(skip)), (3, [], 1))

    # 預留列（0 股）第一次買：直接填進那一列；之後賣光：留著、改回 0 股
    r, done, skip, _ = plan(base, no_t, sino(), sino(["9811", "預留金", 1000, 30000]), mk)
    eq("預留列買進：填進原本那一列、類別不變", (r[2]["shares"], r[2]["cost"], r[2]["stop_loss"], r[2]["category"],
                                 r[2]["hold_type"], len(r)), ("1000", "30", "22", "丙類", "income", 3))
    r2, done, skip, touched = plan(r, no_t, sino(["9811", "預留金", 1000, 30000]), sino(), mk)
    eq("定存區賣光：列留著、0 股", (len(r2), r2[2]["shares"], r2[2]["cost"], r2[2]["category"], r2[2]["hold_type"],
                           len(done), touched), (3, "0", "0", "丙類", "income", 1, ["9811"]))

    # 對帳單上有零股／融資的代號：不自動改
    r, done, skip, touched = plan(base, no_t, P, sino(), mk, blocked=frozenset({"9901"}))
    eq("有零股的代號：不動", (r, done, touched, len(skip)), (base, [], [], 1))
    hh = pd.DataFrame([["202601", "現股", "9901"], ["202602", "零股", "9901"], ["202602", "現股", "9903"],
                       ["202512", "融資", "9905"]], columns=["ym", "kind", "code"])
    eq("找出有非現股庫存的代號（只看這兩份）", other_kinds(hh, ("202601", "202602")), frozenset({"9901"}))

    # 沒變的代號不碰；同代號兩列不碰；成本 0 不碰；低價股停損不會變 0；股數不是整數不碰
    r, done, skip, touched = plan(base, no_t, P, P, mk)
    eq("沒變：什麼都不做", (r, done, skip, touched), (base, [], [], []))
    dup = base + [row("9901", "己ETF", 0, 0)]
    r, done, skip, _ = plan(dup, no_t, P, N, mk)
    eq("同代號兩列：不動", (r, done, len(skip)), (dup, [], 1))
    r, done, skip, _ = plan(base, no_t, sino(), sino(["9903", "庚半導", 50, 0]), mk)
    eq("對帳單成本 0：不加", (len(r), done, len(skip)), (3, [], 1))
    eq("低價股停損不會變 0", _stop_of(0.5), "0.38")
    frac = [row("9901", "己ETF", "5000.5", 40, 23)]
    r, done, skip, _ = plan(frac, no_t, P, N, mk)
    eq("系統股數不是整數：不動", (r, done, len(skip)), (frac, [], 1))

    # 哪一份要處理
    chk = {"statements": [{"ym": "202601", "ok": True}, {"ym": "202603", "ok": True}, {"ym": "202607", "ok": False}]}
    eq("第一次只記錄", pick(chk, ""), ("init", "202603"))
    eq("沒有更新的", pick(chk, "202603"), ("same", "202603"))
    eq("有新的一份（沒過的那份不算）", pick(chk, "202601"), ("apply", "202603"))
    eq("處理過的比最新還新：不動", pick(chk, "202609"), ("same", "202603"))
    eq("沒有對帳單", pick({}, "202601"), ("none", ""))

    # 檔案：照原樣重寫要一模一樣；怪格式要擋
    for eol in ("\r\n", "\n"):
        raw = dump_portfolio(base, eol)
        rows2, eol2 = parse_portfolio(raw)
        eq(f"讀寫來回一樣（{eol!r}）", (rows2, eol2, dump_portfolio(rows2, eol2) == raw), (base, eol, True))

    def rejects(label, raw):
        try:
            parse_portfolio(raw)
            eq(label, "沒擋下", "擋下")
        except (ValueError, UnicodeDecodeError):
            eq(label, "擋下", "擋下")

    good = dump_portfolio(base, "\r\n")
    rejects("多一欄的檔要擋", good.replace(b"hold_type", b"hold_type,memo"))
    rejects("有 BOM 的檔要擋", b"\xef\xbb\xbf" + good)
    rejects("結尾沒換行的檔要擋", good.rstrip(b"\r\n"))
    rejects("數字加了引號的檔要擋", good.replace(b",1000,", b',"1000",'))
    rejects("某一列少一欄要擋", good.replace(b",income", b""))

    # 改完自己驗：用跟持倉對帳同一套規則
    te = tend(["甲電子", 1000, 100000])
    r, *_ = plan(base, te, P, N, mk)
    eq("改完驗得過", verify(dump_portfolio(r, "\r\n"), te, N, ["9901"]), [])
    eq("沒改就驗不過", verify(dump_portfolio(base, "\r\n"), te, N, ["9901"]), ["己ETF"])


def _selftest_flow(eq) -> None:
    """整條流程：在暫存資料夾開一個 git 倉庫，把這支程式的路徑全部換過去跑 run()。推播換成假的。"""
    import shutil
    import types
    if _git(ROOT, "--version")[0] != 0:
        print("（找不到 git，跳過整條流程的測試）")
        return
    g = globals()
    keep = {k: g[k] for k in ("ROOT", "TRADES", "PORTFOLIO", "STATEMENT", "SINO_HOLDINGS", "SINO_CHECK", "QUOTES",
                              "STATE", "verify")}
    keep_mod = sys.modules.get("telegram_notify")
    sent = []
    sys.modules["telegram_notify"] = types.SimpleNamespace(send=lambda t, b: sent.append((t, b)))
    d = Path(tempfile.mkdtemp(prefix="autoapply_selftest_"))
    try:
        tr = d / "data" / "trades"
        tr.mkdir(parents=True)
        g.update(ROOT=d, TRADES=tr, PORTFOLIO=d / "portfolio.csv", STATEMENT=tr / "broker_statement.csv",
                 SINO_HOLDINGS=tr / "sinopac_holdings.csv", SINO_CHECK=tr / "sinopac_check.json",
                 QUOTES=tr / "tw_quotes.json", STATE=tr / "holdings_autoapply_state.json")
        head = ",".join(FIELDS)
        old = (head + "\r\n9801,甲電子,TSE,1000,100,甲類,75,,core\r\n9901,己ETF,TSE,5000,40,乙類,23,,core\r\n"
               "9811,預留金,TSE,0,0,丙類,,,income\r\n").encode("utf-8")
        want = old.replace(b"9901,\xe5\xb7\xb1ETF,TSE,5000,40,\xe4\xb9\x99\xe9\xa1\x9e,23",
                           b"9901,\xe5\xb7\xb1ETF,TSE,8000,37,\xe4\xb9\x99\xe9\xa1\x9e,28")
        (tr / "broker_statement.csv").write_text("date,name,side,shares,net\n2026-01-05,甲電子,買進,1000,-100000\n",
                                                 encoding="utf-8")
        (tr / "sinopac_holdings.csv").write_text(
            "as_of,ym,kind,code,name,shares,avg_cost,cost,ref_price,ref_value\n"
            "2026-01-30,202601,現股,9901,己ETF,5000,40,200000,41,205000\n"
            "2026-02-27,202602,現股,9901,己ETF,8000,37,296000,36,288000\n", encoding="utf-8")

        def check(*oks):
            (tr / "sinopac_check.json").write_text(json.dumps(
                {"statements": [{"ym": ym, "ok": ok} for ym, ok in oks]}), encoding="utf-8")

        def state(ym=None):
            if ym:
                STATE.write_text(json.dumps({"sinopac_ym": ym}), encoding="utf-8")
            return _read_json(STATE).get("sinopac_ym")

        def git(*a):
            return _git(d, *a)

        def commits():
            return int(git("rev-list", "--count", "HEAD")[1])

        def reset():
            PORTFOLIO.write_bytes(old)
            if git("status", "--porcelain", "--", "portfolio.csv")[1]:
                git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-m", "reset", "--", "portfolio.csv")
            state("202601")
            sent.clear()

        git("init", "-b", "main")
        git("config", "core.autocrlf", "false")
        (d / ".gitignore").write_text("data/\n", encoding="utf-8")
        (d / "other.txt").write_text("a\n", encoding="utf-8")
        PORTFOLIO.write_bytes(old)
        git("add", ".")
        git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-m", "init")
        eq("暫存倉庫建好", (commits(), repo_block(d)), (1, ""))
        check(("202601", True), ("202602", True))

        # 第一次跑：只記錄
        run()
        eq("第一次：只記下最新一份、不改檔", (state(), PORTFOLIO.read_bytes(), sent), ("202602", old, []))

        # --dry：什麼都不寫
        reset(); n0 = commits()
        run(dry=True)
        eq("--dry：檔、紀錄、commit 都不變、不推播", (PORTFOLIO.read_bytes(), state(), commits(), sent), (old, "202601", n0, []))

        # 正常跑；另外暫存的別的檔不可以被一起 commit
        (d / "other.txt").write_text("b\n", encoding="utf-8")
        git("add", "other.txt")
        run()
        eq("正常：檔改對", PORTFOLIO.read_bytes(), want)
        eq("正常：多一個 commit、身分是排程、紀錄前進、推播一則",
           (commits(), git("log", "-1", "--format=%ae")[1], state(), len(sent)), (n0 + 1, RUNNER_EMAIL, "202602", 1))
        eq("正常：只 commit portfolio.csv，別的暫存變更還在", git("status", "--porcelain")[1].strip(), "M  other.txt")
        eq("正常：暫存檔沒留下", (tr / "portfolio_autoapply.tmp").exists(), False)
        n1 = commits()
        run()
        eq("再跑一次：不動、不推播", (PORTFOLIO.read_bytes(), commits(), len(sent)), (want, n1, 1))
        state("202601"); sent.clear()
        run()
        eq("紀錄沒記到時重跑：看到已經跟上，只補記、不推播", (PORTFOLIO.read_bytes(), commits(), state(), sent),
           (want, n1, "202602", []))
        git("reset", "-q", "HEAD", "other.txt"); git("checkout", "--", "other.txt")

        # 各種保險：不動，而且紀錄不前進（下次再試）
        reset(); n0 = commits()
        PORTFOLIO.write_bytes(old.replace(b",75,", b",76,"))
        run()
        eq("有沒 commit 的修改：不動、下次再試", (commits(), state(), sent), (n0, "202601", []))
        PORTFOLIO.write_bytes(old)
        (d / ".git" / "MERGE_HEAD").write_text("x", encoding="utf-8")
        eq("合併做到一半：擋", bool(repo_block(d)), True)
        (d / ".git" / "MERGE_HEAD").unlink()
        git("checkout", "-q", "-b", "side")
        eq("不在 main：擋", bool(repo_block(d)), True)
        git("checkout", "-q", "main")
        pend = d / "data" / "telegram_intake_pending.json"
        pend.write_text('{"rows": []}', encoding="utf-8")
        run()
        eq("有截圖提案在等：不動、下次再試", (PORTFOLIO.read_bytes(), commits(), state(), sent), (old, n0, "202601", []))
        pend.write_text("null", encoding="utf-8")
        eq("提案已處理（null）：放行", repo_block(d), "")
        pend.unlink()

        # 上次處理的那一份不在清單 → 不改，紀錄前進
        check(("202601", False), ("202602", True))
        run()
        eq("上一份沒過：不改檔", (PORTFOLIO.read_bytes(), commits(), state(), sent), (old, n0, "202602", []))
        check(("202601", True), ("202602", True))

        # 改完驗不過 → 不寫
        reset()
        g["verify"] = lambda *a, **k: ["己ETF"]
        run()
        eq("驗不過：不寫檔、不推播", (PORTFOLIO.read_bytes(), commits(), sent), (old, n0, []))
        # 驗的時候檔被別的程式改了 → 不寫、不 commit、下次再試
        reset()
        changed = old.replace(b",75,", b",77,")

        def sneaky(*a, **k):
            PORTFOLIO.write_bytes(changed)
            return []
        g["verify"] = sneaky
        run()
        eq("中途被別人改：不蓋掉、不 commit、下次再試", (PORTFOLIO.read_bytes(), commits(), state(), sent),
           (changed, n0, "202601", []))
        g["verify"] = keep["verify"]

        # 沙盒（不是 git 倉庫的資料夾）
        with tempfile.TemporaryDirectory() as d2:
            eq("不是 git 倉庫 → 不動", bool(repo_block(Path(d2))), True)
    finally:
        g.update(keep)
        if keep_mod is None:
            sys.modules.pop("telegram_notify", None)
        else:
            sys.modules["telegram_notify"] = keep_mod
        shutil.rmtree(d, ignore_errors=True)


def selftest() -> int:
    fails, cnt = [], [0]
    real = [PORTFOLIO, STATE, ROOT / "data" / "notifications_local.jsonl"]
    before = [hashlib.sha256(p.read_bytes()).hexdigest() if p.exists() else None for p in real]
    rc, head0 = _git(ROOT, "rev-parse", "HEAD")

    def eq(label, got, want):
        cnt[0] += 1
        if got != want:
            fails.append(f"{label}：得到 {got!r}，應該 {want!r}")

    _selftest_rules(eq)
    _selftest_flow(eq)
    after = [hashlib.sha256(p.read_bytes()).hexdigest() if p.exists() else None for p in real]
    eq("真的檔完全沒被碰（持倉、處理紀錄、通知）", after, before)
    eq("真的倉庫沒有多 commit", _git(ROOT, "rev-parse", "HEAD")[1], head0)
    if fails:
        print("❌ 自我測試失敗：")
        for f in fails:
            print("  - " + f)
        return 1
    print(f"✅ 自我測試全部通過（{cnt[0]} 項）")
    return 0


if __name__ == "__main__":
    os.chdir(ROOT)
    sys.path.insert(0, str(ROOT))
    if "--selftest" in sys.argv:
        sys.exit(selftest())
    if "--dry" not in sys.argv:
        print("單獨執行只支援 --dry 或 --selftest；正式更新由 holdings_check.py 帶著跑。")
        sys.exit(2)
    sys.exit(run(dry=True))
