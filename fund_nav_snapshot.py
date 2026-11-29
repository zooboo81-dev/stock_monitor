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

用法：
  py -3 -X utf8 fund_nav_snapshot.py               # 排程用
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
            return {}, f"{d:%m/%d} 公會結果頁的表頭認不得（頁面可能改版）"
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
    print(f"結果：{sum(results)} PASS、{len(results) - sum(results)} FAIL")
    return 0 if all(results) else 1


# ---------------------------------------------------------------- 主流程
def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="全市場基金官方淨值快照（給戰情室「更新本月數字」的基金帶入）")
    ap.add_argument("--dry-run", action="store_true", help="照抓、只印摘要（日期、檔數），不寫檔")
    ap.add_argument("--out", default=str(OUT), help="輸出檔（預設 data/trades/fund_navs.json）")
    ap.add_argument("--selftest", action="store_true", help="不連網，用假資料檢查解析與合併")
    a = ap.parse_args(argv)
    if a.selftest:
        return selftest()

    out_path = Path(a.out)
    today = taiwan_today()
    prev = load_json(out_path)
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
    merged, n_keep, n_drop = merge(navs, prev, today)
    as_of = max(v["date"] for v in merged.values())
    snap = {
        "_說明": "全市場基金官方淨值快照（fund_nav_snapshot.py 寫的，戰情室只讀）。公開資料，不含持股。"
                 "navs 的鍵是受益憑證代號；nav＝淨值、date＝這個淨值是哪一天的、cur＝計價幣別。",
        "as_of": as_of,
        "fetched_at": datetime.now(TW_TZ).strftime("%Y-%m-%dT%H:%M:%S"),
        "source": "投信投顧公會 基金淨值（日）",
        "days": days,
        "navs": dict(sorted(merged.items())),
    }
    if not a.dry_run:
        write_json(out_path, snap)
    if why:
        print(f"ℹ️ 有一天沒查到（{why}），其他天照樣更新")
    newest = max(days) if days else ""
    stale = bool(why) and bool(prev.get("as_of")) and newest < str(prev.get("as_of"))[:10]
    if stale:
        # 最近幾天都連不上、只查到比上一份快照還舊的日子：照樣寫（不會倒退），但回傳失敗讓排程知道
        print(f"❌ 最近幾天公會都查不到（{why}），這次只查到 {newest}，比上一份快照（{prev.get('as_of')}）還舊")
    print(f"{'⚠️' if stale else '✅'} 基金淨值快照：{'、'.join(f'{d[5:]}（{n} 檔）' for d, n in days.items())}；"
          f"共 {len(merged)} 檔（沿用舊淨值 {n_keep} 檔、丟掉太舊的 {n_drop} 檔），最新淨值日 {as_of}，{time.time() - t0:.0f} 秒"
          + ("（--dry-run：沒有寫檔）" if a.dry_run else f" → {out_path.name}"))
    return 1 if stale else 0


if __name__ == "__main__":
    sys.exit(main())
