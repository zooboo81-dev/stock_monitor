"""基金淨值快照 — 給戰情室「➕ 更新本月數字」的基金一鍵帶入（單位數 × 最近一個淨值日的官方淨值）

為什麼要有這支（2026-11-28）：
  銀行信託買的基金，對帳單上只有月底的市值；填表多半在月中，這段時間淨值有漲跌。
  戰情室規定不能自己連網抓價 → 比照股票（tw_quote_snapshot.py）：由這台電腦的排程（local_runner.py 的工作 fund_navs）
  每天存一份全市場的官方淨值，戰情室只讀這個檔。

來源：投信投顧公會「基金淨值（日）」查詢頁，查「某一天＋所有公司」。全市場公開資料，**這支不讀任何持股檔**，
     送出去的只有日期。

做法：
  1. 從今天往回走，取到 NEED_DAYS 個「有資料的日子」為止（最多往回 MAX_BACK 天）
     ——海外型基金的淨值晚一兩天才公布，所以要看好幾天，每檔基金各自留最新那一天的淨值
  2. 寫 data/trades/fund_navs.json（不上 GitHub）：navs{受益憑證代號: {name, nav, cur, date}}
     - 這次沒抓到、但上一份快照有而且是 KEEP_DAYS 天內的 → 沿用（每檔本來就各自帶日期）
     - 一檔都沒抓到（公會連不上，或頁面格式改了）→ 不覆蓋舊檔、回傳 1（排程會推「失敗」，戰情室照樣用上次的快照）
  快照不倒退：同一檔基金只會被「日期一樣或更新」的淨值蓋掉。

補抓（2026-12-06～07、2027-01-02 都碰過公會網站出錯好幾分鐘以上；排程同一個時刻只試 2 次、隔 5 分鐘，會一起撲空）：
  排程在 07:40、21:40 之外多排 13:50、18:50、23:00，帶 --if-needed：這一段時間已經完整抓到過就不連網、直接結束；
  前面那次失敗、或有哪一天沒查到，才真的再抓一次。一天分兩段：EVENING 之前、之後（晚上各家投信才公布當天的）。
  早上公會還沒開「今天」那一頁（2026-11-29～2027-01-02 的紀錄，早上每次都這樣、晚上都正常）→ EVENING 之前只缺今天這一頁仍算完整。

用法：
  py -3 -X utf8 fund_nav_snapshot.py               # 一定重抓
  py -3 -X utf8 fund_nav_snapshot.py --if-needed   # 排程用：這一段時間已經完整抓到過就跳過
  py -3 -X utf8 fund_nav_snapshot.py --dry-run     # 照抓、只印摘要（日期、檔數），不寫檔
  py -3 -X utf8 fund_nav_snapshot.py --out 路徑    # 寫到別處（測試用）
  py -3 -X utf8 fund_nav_snapshot.py --selftest    # 不連網，用假資料檢查解析與合併
  py -3 -X utf8 local_runner.py run fund_navs --no-git   # 用排程的方式跑一次
"""
from __future__ import annotations

import argparse
import html
import math
import os
import re
import sys
import time
from datetime import date, datetime, timedelta
from pathlib import Path

# pythonw 排程沒有 stdout/stderr
for _s in ("stdout", "stderr"):
    if getattr(sys, _s) is None:
        setattr(sys, _s, open(os.devnull, "w", encoding="utf-8"))
    try:
        getattr(sys, _s).reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

from tw_quote_snapshot import TW_TZ, load_json, make_session, taiwan_today, write_json  # noqa: E402

ROOT = Path(__file__).resolve().parent
OUT = ROOT / "data" / "trades" / "fund_navs.json"     # 這支的輸出，戰情室讀

SITCA_URL = "https://www.sitca.org.tw/ROC/Industry/IN2106.aspx?pid=IN2213_02"
F_DATE = "ctl00$ContentPlaceHolder1$txtQ_Date"
F_COMPANY = "ctl00$ContentPlaceHolder1$ddlQ_Comid"
F_QUERY = "ctl00$ContentPlaceHolder1$BtnQuery"
NEED_DAYS = 4           # 取幾個有資料的日子（海外型基金晚一兩天公布）
MAX_BACK = 10           # 最多往回找幾天
GAP = 1.2               # 兩次查詢之間至少等幾秒（對公會網站客氣一點）
MIN_FUNDS = 1000        # 全部加起來少於這麼多檔＝頁面格式八成改了（平常四千多檔）
KEEP_DAYS = 15          # 這次沒抓到的基金，舊淨值在幾天內才沿用；更舊的丟掉
NEED_COLS = ("受益憑證代號", "基金名稱", "幣別", "淨值")
OPT_COMPANY = "公司名稱"   # 有就順便存（對基金代號時，比名字前要先把公司名拿掉）
EVENING = "21:30"          # --if-needed 把一天分成兩段的時刻：要在 21:40 那次之前（改時刻表的晚上那次時，這裡要跟著看）
HTTP_TIMEOUT = (15, 45)    # 連線、讀取各最多等幾秒（公會很慢時不要卡住整個排程）


# ---------------------------------------------------------------- 解析
def _cells(tr: str, tag: str) -> list:
    return [html.unescape(re.sub(r"<[^>]+>", "", c)).replace("\xa0", " ").strip()
            for c in re.findall(rf"<{tag}[^>]*>(.*?)</{tag}>", tr, flags=re.S | re.I)]


def _nav(v) -> float | None:
    """'1,234.5678' → 1234.5678；'(註1)'、'-'、空白、不是正數 → None"""
    try:
        x = float(str(v).replace(",", "").strip())
    except (TypeError, ValueError):
        return None
    return x if math.isfinite(x) and x > 0 else None


def has_header(page: str) -> bool:
    """結果頁裡有沒有我們認得的表頭（假日也會有表頭、只是沒有資料列；連表頭都沒有＝頁面改版了）"""
    return any(all(c in _cells(tr, "t[dh]") for c in NEED_COLS)
               for tr in re.findall(r"<tr[^>]*>(.*?)</tr>", page, flags=re.S | re.I))


def parse_sitca(page: str, d: date) -> dict:
    """查詢結果頁 → {受益憑證代號: {name, nav, cur, date, company}}。欄位用表頭的名字找（順序改了也不怕）；
    找不到表頭、或那一列沒有正數的淨值 → 不收。company＝公司名稱（表頭有這一欄才有）。"""
    out: dict = {}
    idx = None
    i_company = None
    for tr in re.findall(r"<tr[^>]*>(.*?)</tr>", page, flags=re.S | re.I):
        cells = _cells(tr, "t[dh]")
        if idx is None:
            if all(c in cells for c in NEED_COLS):
                idx = {c: cells.index(c) for c in NEED_COLS}
                i_company = cells.index(OPT_COMPANY) if OPT_COMPANY in cells else None
            continue
        if len(cells) <= max(idx.values()):
            continue
        code, nav = cells[idx["受益憑證代號"]], _nav(cells[idx["淨值"]])
        if code and nav is not None:
            out[code] = {"name": cells[idx["基金名稱"]], "nav": nav, "cur": cells[idx["幣別"]], "date": d.isoformat()}
            if i_company is not None and i_company < len(cells) and cells[i_company]:
                out[code]["company"] = cells[i_company]
    return out


def echoed_date(page: str) -> str | None:
    """結果頁日期欄裡的值（'YYYYMMDD'）：公會會把查詢的日期回填在那裡。找不到回 None。"""
    for tag in re.findall(r"<input[^>]*>", page, flags=re.I):
        if 'name="' + F_DATE + '"' in tag:
            v = re.search(r'value="([^"]*)"', tag)
            return v.group(1).strip() if v else None
    return None


def hidden_fields(page: str) -> dict:
    out = {}
    for tag in re.findall(r"<input[^>]*>", page, flags=re.I):
        name = re.search(r'name="([^"]*)"', tag)
        if name and re.search(r'type="hidden"', tag, flags=re.I):
            val = re.search(r'value="([^"]*)"', tag)
            out[name.group(1)] = html.unescape(val.group(1)) if val else ""
    return out


def no_header(d: date) -> str:
    return f"{d:%m/%d} 公會結果頁的表頭認不得（頁面可能改版）"


# ---------------------------------------------------------------- 抓
class Sitca:
    """公會查詢頁：先 GET 拿表單的隱藏欄位，再 POST「日期＋所有公司」。"""

    def __init__(self, session=None):
        self.session = session or make_session()
        self.form = None
        self.asked = False
        self.down = False       # 這次有沒有連線失敗過（跟「那天沒有資料」分開，讓叫的人知道該不該之後再試）

    def _wait(self):
        if self.asked:
            time.sleep(GAP)
        self.asked = True

    def day(self, d: date) -> tuple[dict, str]:
        """回傳 (那一天的淨值表, 抓不到的原因)。那天沒有資料（假日）＝({}, "")。"""
        try:
            if self.form is None:
                self._wait()
                r = self.session.get(SITCA_URL, timeout=HTTP_TIMEOUT)
                r.raise_for_status()
                form = hidden_fields(r.text)
                if "__VIEWSTATE" not in form or F_DATE not in r.text:
                    return {}, "公會查詢頁的表單欄位找不到（頁面可能改版）"
                self.form = form
            self._wait()
            post = dict(self.form)
            post[F_DATE], post[F_COMPANY], post[F_QUERY] = d.strftime("%Y%m%d"), "", "查詢"
            r = self.session.post(SITCA_URL, data=post, timeout=HTTP_TIMEOUT)
            r.raise_for_status()
        except Exception as e:  # noqa: BLE001
            self.form = None                      # 下次重新拿表單
            self.down = True
            return {}, f"{d:%m/%d} 連不上公會（{type(e).__name__}: {str(e)[:100]}）"
        if F_DATE not in r.text:
            return {}, f"{d:%m/%d} 公會回的不是查詢頁（頁面可能改版）"
        if not has_header(r.text):                # 假日也有表頭（只是沒有資料列）；連表頭都認不得＝改版，不可以當成「那天沒資料」
            return {}, no_header(d)
        if echoed_date(r.text) != d.strftime("%Y%m%d"):
            # 結果頁會把查的日期回填在日期欄；不一樣＝公會沒有照我們要的日期回（改版後忽略日期？）→ 不可以把別天的淨值標成這一天
            return {}, f"{d:%m/%d} 公會回的不是這一天的資料（頁面可能改版）"
        return parse_sitca(r.text, d), ""


def collect(sitca: Sitca, today: date, need_days: int = NEED_DAYS, max_back: int = MAX_BACK) -> tuple[dict, dict, str]:
    """從今天往回，取到 need_days 個有資料的日子。回傳 (每檔最新淨值, {日期: 檔數}, 最後一個連線問題)。"""
    navs: dict = {}
    days: dict = {}
    why = ""
    for i in range(max_back + 1):
        d = today - timedelta(days=i)
        table, err = sitca.day(d)
        if err:
            why = err
            continue
        if not table:
            continue                              # 假日
        days[d.isoformat()] = len(table)
        for code, v in table.items():
            navs.setdefault(code, v)              # 由新到舊走，先看到的就是最新的
        if len(days) >= need_days:
            break
    return navs, days, why


def merge(navs: dict, prev: dict, today: date) -> tuple[dict, int, int]:
    """這次抓到的＋上一份（不倒退；這次沒有的沿用 KEEP_DAYS 天內的）→ (合併後, 沿用幾檔, 丟掉幾檔)"""
    out = dict(navs)
    pn = prev.get("navs") if isinstance(prev.get("navs"), dict) else {}
    n_keep = n_drop = 0
    for code, old in pn.items():
        if not isinstance(old, dict):
            continue
        try:
            od = date.fromisoformat(str(old.get("date"))[:10])
        except ValueError:
            n_drop += 1
            continue
        if _nav(old.get("nav")) is None or (today - od).days > KEEP_DAYS or od > today:
            n_drop += 1                           # 壞的、太舊的、日期在未來的（時鐘曾經跳錯？）都不沿用
            continue
        new = out.get(code)
        if new is not None and str(new.get("date")) >= od.isoformat():
            continue
        out[code] = {"name": str(old.get("name") or ""), "nav": float(old["nav"]),
                     "cur": str(old.get("cur") or ""), "date": od.isoformat()}
        n_keep += 1
    return out, n_keep, n_drop


def is_complete(why: str, today: date, now: datetime) -> bool:
    """這次算不算完整抓到（補抓時可以跳過）。why＝collect 回的最後一個問題。
    EVENING 之前只缺「今天那頁還沒開」也算：collect 從今天往回查，最後一個問題就是今天的＝其他天都沒問題。
    連不上、別天出錯、晚上了今天那頁還認不得（可能真的改版）→ 都不算"""
    return not why or (why == no_header(today) and now.strftime("%H:%M") < EVENING)


def got_this_period(prev: dict, now: datetime) -> bool:
    """上一份快照是不是「這一段時間」（今天 EVENING 之前／之後）完整抓到的 → True＝這次補抓可以跳過。
    看不懂、沒有 complete 記號（舊版寫的、或有哪一天沒查到）、時間在未來 → 一律 False（寧可多抓一次）"""
    if prev.get("complete") is not True or not isinstance(prev.get("navs"), dict) or not prev.get("navs"):
        return False
    try:
        at = datetime.strptime(str(prev.get("fetched_at")), "%Y-%m-%dT%H:%M:%S")
    except ValueError:
        return False
    now = now.replace(tzinfo=None)
    if at > now or at.date() != now.date():
        return False
    return now.strftime("%H:%M") < EVENING or at.strftime("%H:%M") >= EVENING


# ---------------------------------------------------------------- 自我檢查（不連網）
def selftest() -> int:
    page = """<table><tr><td>公司</td><td><select><option>所有公司</option></select></td></tr></table>
    <table><tr><th>類型代號</th><th>公司代號</th><th>公司名稱</th><th>受益憑證代號</th><th>基金統編</th>
    <th>基金名稱</th><th>幣別</th><th>淨值</th><th>前一日淨值</th></tr>
    <tr><td>AA1</td><td>A9999</td><td>假投信</td><td>T99A1Y</td><td>00000001</td><td>假想一號基金</td><td>TWD</td><td>1,234.56</td><td>1,230</td></tr>
    <tr><td>AA1</td><td>A9999</td><td>假投信</td><td>T99A2Y</td><td>00000002</td><td>假想二號基金&amp;美元</td><td>USD</td><td>10.5</td><td>10.4</td></tr>
    <tr><td>AA1</td><td>A9999</td><td>假投信</td><td>T99A3Y</td><td>00000003</td><td>還沒公布</td><td>TWD</td><td>(註1)</td><td>-</td></tr>
    </table>"""
    d = date(2030, 1, 3)
    t = parse_sitca(page, d)
    results = []

    def check(name, ok):
        results.append(ok)
        print(("PASS  " if ok else "FAIL  ") + name)

    check("讀到 2 檔（沒有淨值的那檔不收）", set(t) == {"T99A1Y", "T99A2Y"})
    check("千分位的淨值讀對", t.get("T99A1Y", {}).get("nav") == 1234.56)
    check("幣別、名稱（含 &）、日期、公司名稱讀對",
          t.get("T99A2Y") == {"name": "假想二號基金&美元", "nav": 10.5, "cur": "USD", "date": "2030-01-03", "company": "假投信"})
    check("沒有表頭的頁 → 一檔都不收", parse_sitca("<table><tr><td>A</td><td>B</td></tr></table>", d) == {})
    holiday = page.split("<tr><td>AA1</td>")[0] + "</table>"
    check("認得出表頭：正常頁、假日（只有表頭沒有資料）都算有；欄名改了就算沒有",
          has_header(page) and has_header(holiday) and parse_sitca(holiday, d) == {}
          and not has_header(page.replace("<th>淨值</th>", "<th>單位淨值</th>")))
    check("表頭沒有公司名稱那一欄 → 照樣讀、只是沒有 company",
          "company" not in parse_sitca(page.replace("<th>公司名稱</th>", "<th>公司</th>"), d).get("T99A1Y", {"company": 1}))
    moved = page.replace("<th>受益憑證代號</th><th>基金統編</th>", "<th>基金統編</th><th>受益憑證代號</th>")
    check("欄位換位置 → 照表頭名字找", parse_sitca(moved, d).get("00000001", {}).get("nav") == 1234.56)
    check("隱藏欄位讀得到", hidden_fields('<input type="hidden" name="__VIEWSTATE" value="a&amp;b" /><input type="text" name="x" value="1">')
          == {"__VIEWSTATE": "a&b"})

    class Fake(Sitca):
        def __init__(self, tables, errors=()):
            self.tables, self.errors = tables, set(errors)

        def day(self, d):
            if d in self.errors:
                return {}, "連不上"
            return self.tables.get(d, {}), ""

    d0, d1, d2 = date(2030, 1, 4), date(2030, 1, 3), date(2030, 1, 2)
    fake = Fake({d0: {"A": {"name": "a", "nav": 2.0, "cur": "TWD", "date": d0.isoformat()}},
                 d1: {"A": {"name": "a", "nav": 1.0, "cur": "TWD", "date": d1.isoformat()},
                      "B": {"name": "b", "nav": 5.0, "cur": "TWD", "date": d1.isoformat()}}})
    navs, days, why = collect(fake, d0, need_days=2)
    check("每檔各自留最新那一天", navs["A"]["nav"] == 2.0 and navs["B"]["date"] == d1.isoformat() and len(days) == 2 and not why)
    navs, days, why = collect(Fake({d1: fake.tables[d1]}, errors=[d0]), d0, need_days=1)
    check("今天連不上 → 往前一天照樣抓、原因留著", navs["B"]["nav"] == 5.0 and why == "連不上")
    prev = {"navs": {"A": {"name": "a", "nav": 9.0, "cur": "TWD", "date": d0.isoformat()},    # 比這次抓到的新 → 不可以倒退
                     "C": {"name": "c", "nav": 3.0, "cur": "TWD", "date": d2.isoformat()},    # 這次沒有、還在期限內 → 沿用
                     "D": {"name": "d", "nav": 4.0, "cur": "TWD", "date": "2029-12-01"},      # 太舊 → 丟
                     "E": {"name": "e", "nav": "壞的", "cur": "TWD", "date": d2.isoformat()},  # 壞的 → 丟
                     "F": {"name": "f", "nav": 5.0, "cur": "TWD", "date": "2030-02-01"}}}     # 日期在未來 → 丟
    merged, n_keep, n_drop = merge({"A": {"name": "a", "nav": 2.0, "cur": "TWD", "date": d1.isoformat()}}, prev, d0)
    check("合併：不倒退、沿用期限內的、丟掉太舊的、壞的、日期在未來的", merged["A"]["nav"] == 9.0 and merged["C"]["nav"] == 3.0
          and "D" not in merged and "E" not in merged and "F" not in merged and n_keep == 2 and n_drop == 3)
    tag = '<input name="' + F_DATE + '" type="text" value="20300103" id="x" />'
    check("讀得到結果頁回填的查詢日期；沒有日期欄 → None", echoed_date("<form>" + tag + "</form>") == "20300103" and echoed_date("<form></form>") is None)

    # --if-needed：這一段時間抓到過才跳過
    def snap_at(ts, **kw):
        return {"fetched_at": ts, "complete": True, "navs": {"A": {}}, **kw}

    def at(hm, day=4):
        return datetime(2030, 1, day, int(hm[:2]), int(hm[3:]), 0, tzinfo=TW_TZ)
    morning = snap_at("2030-01-04T07:41:00")
    check("補抓：早上抓到了 → 13:50、18:50 跳過；21:40 照樣抓", got_this_period(morning, at("13:50"))
          and got_this_period(morning, at("18:50")) and not got_this_period(morning, at("21:40")))
    check("補抓：晚上抓到了 → 23:00 跳過；隔天 07:40 照樣抓", got_this_period(snap_at("2030-01-04T21:41:00"), at("23:00"))
          and not got_this_period(snap_at("2030-01-04T21:41:00"), at("07:40", 5)))
    check("補抓：早上沒抓到（快照還是昨晚的）→ 13:50 真的抓；18:50 抓到的不能讓 21:40 跳過",
          not got_this_period(snap_at("2030-01-03T21:41:00"), at("13:50"))
          and not got_this_period(snap_at("2030-01-04T18:51:00"), at("21:40")))
    check("補抓：有哪一天沒查到、舊版沒記號、空的、時間壞掉或在未來 → 都不跳過",
          not any(got_this_period(p, at("13:50")) for p in (
              snap_at("2030-01-04T07:41:00", complete=False), {"fetched_at": "2030-01-04T07:41:00", "navs": {"A": {}}}, {},
              snap_at("2030-01-04T07:41:00", navs={}), snap_at("壞的"), snap_at(None), snap_at("2030-01-04T14:00:00"))))

    # 整條主流程走一天（假的公會、假的時間、寫暫存檔）：早上公會掛掉 → 下午自己補回來 → 之後不再打擾公會
    import contextlib
    import io
    import tempfile
    g = globals()
    keep = {k: g[k] for k in ("Sitca", "taiwan_today", "now_tw", "MIN_FUNDS")}
    env = os.environ.pop("STOCK_SELFTEST", None)
    calls = []
    try:
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "navs.json"

            def run(hm, bad=(), closed=(), args=("--if-needed",), day=4):
                """bad＝哪幾天連不上（True＝全部）；closed＝哪幾天的頁還沒開；回傳 (結束代碼, 有沒有連公會, 快照)"""
                class S(Sitca):
                    def __init__(self):
                        pass

                    def day(self, d):
                        calls.append(d)
                        if bad is True or d in bad:
                            return {}, f"{d:%m/%d} 連不上公會（測試）"
                        if d in closed:
                            return {}, no_header(d)
                        if d.weekday() >= 5:
                            return {}, ""
                        return {"A": {"name": "a", "nav": 1.0 + d.day, "cur": "TWD", "date": d.isoformat()}}, ""
                g.update(Sitca=S, taiwan_today=lambda: date(2030, 1, 4), now_tw=lambda: at(hm, day), MIN_FUNDS=1)
                calls.clear()
                with contextlib.redirect_stdout(io.StringIO()):
                    rc = main([*args, "--out", str(out)])
                g["Sitca"] = keep["Sitca"]
                return rc, bool(calls), load_json(out)
            check("一天走一遍：07:40 公會掛掉 → 失敗、不寫檔", run("07:40", True) == (1, True, {}))
            rc, asked, s = run("13:50")
            check("一天走一遍：13:50 自己補回來", rc == 0 and asked and s.get("complete") is True and s.get("as_of") == "2030-01-04")
            check("一天走一遍：18:50 已經有了 → 不連公會、算成功", run("18:50")[:2] == (0, False))
            rc, asked, s = run("21:40", {date(2030, 1, 4)})
            check("一天走一遍：21:40 只有當天沒查到 → 快照記「不完整」、23:00 會再抓", asked and s.get("complete") is False
                  and run("23:00")[:2] == (0, True) and run("23:05")[:2] == (0, False))
            check("不帶 --if-needed（手動）→ 剛抓過也一定重抓", run("23:10", args=())[:2] == (0, True))
            out.unlink()
            t4, t3 = date(2030, 1, 4), date(2030, 1, 3)
            rc, asked, s = run("07:40", closed={t4})
            check("平常日早上：只有今天那頁還沒開 → 算完整，13:50、18:50 不再打擾公會，21:40 照樣抓",
                  rc == 0 and asked and s.get("complete") is True and run("13:50", closed={t4})[:2] == (0, False)
                  and run("18:50", closed={t4})[:2] == (0, False) and run("21:40")[:2] == (0, True))
            out.unlink()
            check("早上今天那頁沒開、昨天又連不上 → 不算完整，13:50 再抓", run("07:40", bad={t3}, closed={t4})[2].get("complete") is False
                  and run("13:50", closed={t4})[:2] == (0, True))
            out.unlink()
            check("晚上了今天那頁還認不得（可能改版）→ 不算完整，23:00 再抓", run("21:40", closed={t4})[2].get("complete") is False
                  and run("23:00")[:2] == (0, True))
            check("查到的比上一份快照還舊 → 回報失敗、不算完整", run("13:55", closed={t4}, args=())[0] == 1
                  and load_json(out).get("complete") is False)
            out.unlink()
            check("23:00 那次拖過午夜才抓完 → 不算完整（隔天早上照樣抓）",
                  run("00:01", day=5, args=())[2].get("complete") is False
                  and run("00:01", day=5, closed={t4}, args=())[2].get("complete") is False)
            os.environ["STOCK_SELFTEST"] = "1"
            check("排程試跑（沙盒）不會因為已經抓過就跳過", run("23:10")[1])
    finally:
        g.update(keep)
        os.environ.pop("STOCK_SELFTEST", None)
        if env is not None:
            os.environ["STOCK_SELFTEST"] = env
    print(f"結果：{sum(results)} PASS、{len(results) - sum(results)} FAIL")
    return 0 if all(results) else 1


# ---------------------------------------------------------------- 主流程
def now_tw() -> datetime:
    return datetime.now(TW_TZ)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="全市場基金官方淨值快照（給戰情室「更新本月數字」的基金帶入）")
    ap.add_argument("--dry-run", action="store_true", help="照抓、只印摘要（日期、檔數），不寫檔")
    ap.add_argument("--out", default=str(OUT), help="輸出檔（預設 data/trades/fund_navs.json）")
    ap.add_argument("--if-needed", action="store_true", help="這一段時間已經完整抓到過就不連網、直接結束（排程用）")
    ap.add_argument("--selftest", action="store_true", help="不連網，用假資料檢查解析與合併")
    a = ap.parse_args(argv)
    if a.selftest:
        return selftest()

    out_path = Path(a.out)
    today = taiwan_today()
    prev = load_json(out_path)
    if a.if_needed and not os.environ.get("STOCK_SELFTEST") and got_this_period(prev, now_tw()):
        print(f"ℹ️ 基金淨值 {str(prev.get('fetched_at'))[11:16]} 已經完整抓到（最新淨值日 {prev.get('as_of')}），這次不用補抓。")
        return 0
    t0 = time.time()
    # 排程試跑（沙盒）只查一天就好：目的是確認程式跑得起來，不必每次都查四天
    need = 1 if os.environ.get("STOCK_SELFTEST") else NEED_DAYS
    navs, days, why = collect(Sitca(), today, need_days=need)
    if not navs:
        print(f"❌ 基金淨值抓不到（{why or f'往回 {MAX_BACK} 天公會都沒有資料'}）：舊的快照不動"
              + (f"（還是 {prev.get('as_of')} 的）" if prev.get("as_of") else ""))
        return 1
    if need == NEED_DAYS and len(navs) < MIN_FUNDS:
        print(f"❌ 公會只回 {len(navs)} 檔基金（平常四千多檔），頁面格式可能改了：舊的快照不動")
        return 1
    newest = max(days) if days else ""
    stale = bool(why) and bool(prev.get("as_of")) and newest < str(prev.get("as_of"))[:10]
    now = now_tw()
    merged, n_keep, n_drop = merge(navs, prev, today)
    as_of = max(v["date"] for v in merged.values())
    snap = {
        "_說明": "全市場基金官方淨值快照（fund_nav_snapshot.py 寫的，戰情室只讀）。公開資料，不含持股。"
                 "navs 的鍵是受益憑證代號；nav＝淨值、date＝這個淨值是哪一天的、cur＝計價幣別。",
        "as_of": as_of,
        "fetched_at": now.strftime("%Y-%m-%dT%H:%M:%S"),
        # False＝有哪天沒查到、或抓到一半過了午夜（不可以讓隔天早上以為抓過了）；下一個補抓的時刻會再抓一次
        "complete": now.date() == today and is_complete(why, today, now) and not stale,
        "source": "投信投顧公會 基金淨值（日）",
        "days": days,
        "navs": dict(sorted(merged.items())),
    }
    if not a.dry_run:
        write_json(out_path, snap)
    if why:
        print(f"ℹ️ 有一天沒查到（{why}），其他天照樣更新")
    if stale:
        # 最近幾天都連不上、只查到比上一份快照還舊的日子：照樣寫（不會倒退），但回傳失敗讓排程知道
        print(f"❌ 最近幾天公會都查不到（{why}），這次只查到 {newest}，比上一份快照（{prev.get('as_of')}）還舊")
    print(f"{'⚠️' if stale else '✅'} 基金淨值快照：{'、'.join(f'{d[5:]}（{n} 檔）' for d, n in days.items())}；"
          f"共 {len(merged)} 檔（沿用舊淨值 {n_keep} 檔、丟掉太舊的 {n_drop} 檔），最新淨值日 {as_of}，{time.time() - t0:.0f} 秒"
          + ("（--dry-run：沒有寫檔）" if a.dry_run else f" → {out_path.name}"))
    return 1 if stale else 0


if __name__ == "__main__":
    sys.exit(main())
