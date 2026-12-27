"""抄底雷達「期交所資料從哪來」的檢查（2026-12-27）——不連網、不推播、不寫任何正式檔

改了 bottom_scorecard.py 的抓資料那一段，或 margin_fear_gauge.py 的台指 VIX 之後跑：
  py -3 -X utf8 bottom_source_selftest.py
數字用的是 2026-12-24 期交所公開的市場資料（不是持股）。
"""
from __future__ import annotations

import contextlib
import io
import json
import sys
import tempfile
from datetime import date, datetime as real_dt
from pathlib import Path

import bottom_scorecard as bs
import margin_fear_gauge as mfg

bs.time.sleep = lambda s: None
FAILS, N = [], 0


def ok(name: str, cond, info="") -> None:
    global N
    N += 1
    print(("  OK   " if cond else "  FAIL ") + name + ("" if cond else f"  ← {info}"))
    if not cond:
        FAILS.append(name)


# ---------------------------------------------------------------- 假資料
def inst_row(d, name, who, lo, sh, net=None):
    return {"Date": d, "ContractCode": name, "Item": who, "OpenInterest(Long)": str(lo),
            "OpenInterest(Short)": str(sh), "OpenInterest(Net)": str(lo - sh if net is None else net)}


def inst(d="20261224"):
    return [inst_row(d, "臺股期貨", "自營商", 1749, 4420), inst_row(d, "臺股期貨", "投信", 102353, 3736),
            inst_row(d, "臺股期貨", "外資及陸資", 6071, 105555),
            inst_row(d, "小型臺指期貨", "自營商", 5000, 6000), inst_row(d, "小型臺指期貨", "投信", 0, 0),
            inst_row(d, "小型臺指期貨", "外資及陸資", 3000, 7099),
            inst_row(d, "微型臺指期貨", "外資及陸資", 9, 99999)]


def fut_row(d, c, m, sess, oi):
    return {"Date": d, "Contract": c, "ContractMonth(Week)": m, "TradingSession": sess, "OpenInterest": oi}


def fut(d="20261224"):
    return [fut_row(d, "MTX", "202612W5", "一般", "30"), fut_row(d, "MTX", "202701", "一般", "24303"),
            fut_row(d, "MTX", "202701", "盤後", "55"), fut_row(d, "MTX", "202701/202702", "一般", "777"),
            fut_row(d, "MTX", "202712", "一般", "-"), fut_row(d, "TX", "202701", "一般", "60000"),
            fut_row(d, "MJF", "202701", "一般", "9999")]


def pc(*days):
    return [{"Date": d, "PutOI": str(p), "CallOI": str(c), "PutCallOIRatio%": r} for d, p, c, r in days]


PC2 = pc(("20261224", 57700, 96253, "59.95"), ("20261223", 32997, 72583, "45.46"))
API_OK = {bs.API_INST: inst(), bs.API_FUT: fut(), bs.API_PC: PC2}


class Resp:
    def __init__(self, body=b"", code=200, headers=None, url="u"):
        self.content, self.status_code, self.headers, self.url = body, code, headers or {}, url

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


class Sess:
    """site：'403'／'timeout'／'empty'／{端點: CSV 文字}；api：{資料集: 列｜例外｜bytes}"""

    def __init__(self, site="403", api=None):
        self.site, self.api, self.posts, self.gets, self.hdr = site, API_OK if api is None else api, [], [], []

    def post(self, url, data=None, timeout=None):
        ep = url.rsplit("/", 1)[1]
        self.posts.append((ep, dict(data)))
        if self.site == "403":
            return Resp(b"<html>Just a moment", 403)
        if self.site == "timeout":
            raise TimeoutError("read timed out")
        if self.site == "empty":
            return Resp("<html>查無資料</html>".encode("cp950"))
        key = ep + ":" + str(data.get("commodityId", "")) if ep == "futContractsDateDown" else ep
        v = self.site.get(key, "<html>")
        if callable(v):
            v = v(data)
        if v in ("403", "500"):
            return Resp(b"", int(v))
        return Resp(v.encode("cp950"))

    def get(self, url, timeout=None, headers=None):
        n = url.rsplit("/", 1)[1]
        self.gets.append(n)
        self.hdr.append(headers)
        v = self.api[n]
        if isinstance(v, list) and v and isinstance(v[0], Exception):      # 先丟幾次錯、最後才正常
            v = v.pop(0) if len(v) > 1 and isinstance(v[1], Exception) else (v.pop(0), self.api.__setitem__(n, v[0]))[0]
        if isinstance(v, Exception):
            raise v
        body = v if isinstance(v, bytes) else json.dumps(v, ensure_ascii=False).encode("utf-8")
        return Resp(body, headers={"Last-Modified": "Sat, 26 Dec 2026 22:36:08 GMT"})


SITE = {
    "futContractsDateDown:TXF": "日期,商品名稱,身份別,多方未平倉口數,空方未平倉口數,多空未平倉口數淨額\n"
                                "2026/12/24,臺股期貨,投信,102353,3736,98617\n2026/12/24,臺股期貨,外資及陸資,6071,105555,-99484\n",
    "futContractsDateDown:MXF": "日期,商品名稱,身份別,多方未平倉口數,空方未平倉口數,多空未平倉口數淨額\n"
                                "2026/12/24,小型臺指期貨,自營商,5000,6000,-1000\n2026/12/24,小型臺指期貨,投信,0,0,0\n"
                                "2026/12/24,小型臺指期貨,外資及陸資,3000,7099,-4099\n",
    "futDataDown": "交易日期,契約,到期月份(週別),交易時段,未沖銷契約數\n2026/12/24,MTX,202612W5,一般,30\n"
                   "2026/12/24,MTX,202701,一般,24303\n2026/12/24,MTX,202701,盤後,55\n2026/12/24,MTX,202701/202702,一般,777\n",
    "pcRatioDown": "日期,賣權成交量,買權成交量,買賣權成交量比率%,賣權未平倉量,買權未平倉量,買賣權未平倉量比率%\n"
                   "2026/12/24,133483,106583,125.24,57700,96253,59.95\n",
}
WANT = {"fut_foreign_net": -99484, "mxf_inst_net": -5099, "mtx_oi": 24333, "retail_ratio": 20.96, "pc_oi_ratio": 59.95}
A, B = date(2026, 12, 17), date(2026, 12, 25)


def run(sess, a=A, b=B):
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        out = bs.fetch_taifex(sess, a, b)
    return out, buf.getvalue()


# ---------------------------------------------------------------- 檢查
def part_source():
    print("— 從哪裡抓")
    s = Sess(SITE)
    out, log = run(s)
    ok("網站正常：數字照舊，不碰開放資料", out == {"2026-12-24": WANT} and not s.gets, (out, s.gets))
    s = Sess("403")
    out, log = run(s)
    ok("網站 403：開放資料的數字跟網站那份一模一樣", out.get("2026-12-24") == WANT, out)
    ok("網站 403：網站只問一次就停", len(s.posts) == 1, len(s.posts))
    ok("網站 403：P/C 比把別的日子也補上（那天沒有別的項目）", out.get("2026-12-23") == {"pc_oi_ratio": 45.46}, out)
    ok("紀錄寫得出原因和檔案時間（換成台灣時間）", "HTTP 403" in log and "三大法人 2026-12-24（檔案 12-27 06:36）" in log, log)
    ok("對開放資料報的是自己的名字，不假裝瀏覽器", all(h["User-Agent"] == "stock-monitor" for h in s.hdr), s.hdr)
    s = Sess("timeout")
    out, log = run(s)
    ok("網站逾時：試滿 3 次才改用開放資料", len(s.posts) == 3 and out.get("2026-12-24") == WANT, (len(s.posts), out))
    s = Sess("empty")
    out, log = run(s)
    ok("網站回了頁面但整段沒資料：改用開放資料", out.get("2026-12-24") == WANT and "整段沒有" in log, (out, log))
    s = Sess({k: v for k, v in SITE.items() if k != "pcRatioDown"})
    out, log = run(s)
    ok("只有 P/C 比沒有：只補那一項", out["2026-12-24"] == WANT and "整段沒有 pc_oi_ratio" in log, (out, log))
    s = Sess({**SITE, "futDataDown": "403"})
    out, log = run(s)
    ok("抓到一半被擋：前面抓到的留著、後面的用開放資料補", out.get("2026-12-24") == WANT, out)
    s = Sess({**SITE, "pcRatioDown": "403"}, {**API_OK, bs.API_INST: inst()[:2] + [inst_row("20261224", "臺股期貨", "外資及陸資", 1, 2)]})
    out, log = run(s)
    ok("網站已經有的數字不會被開放資料蓋掉", out["2026-12-24"]["fut_foreign_net"] == -99484, out)
    s = Sess("403")
    out, _ = run(s, date(2026, 12, 24), date(2026, 12, 24))
    ok("範圍以外的日子不收", list(out) == ["2026-12-24"], list(out))


def part_site():
    print("— 網站那一邊")
    head = SITE["futContractsDateDown:TXF"].split("\n")[0] + "\n"
    empty = "".join(f"2026/12/25,x,{w},0,0,0\n" for w in ("自營商", "投信", "外資及陸資"))
    s = Sess({**SITE, "futContractsDateDown:TXF": SITE["futContractsDateDown:TXF"] + empty,
              "futContractsDateDown:MXF": SITE["futContractsDateDown:MXF"] + empty,
              "futDataDown": SITE["futDataDown"] + "2026/12/25,MTX,202701,一般,20000\n"})
    out, _ = run(s)
    ok("網站當天的空殼（都是 0）不當真", out == {"2026-12-24": WANT}, out)

    def until(last, make):
        """假網站：區間結尾超過 last 就整段回『查無資料』；否則每個日曆天都有一列"""
        def f(data):
            x, y = (bs.datetime.strptime(data[k], "%Y/%m/%d").date() for k in ("queryStartDate", "queryEndDate"))
            days = [x + bs.timedelta(days=i) for i in range((y - x).days + 1)]
            return "<html>" if y > last else make(days)
        return f
    row = lambda days: head + "".join(f"{d:%Y/%m/%d},臺股期貨,外資及陸資,1,{d.day + 1},{-d.day}\n" for d in days)  # noqa: E731
    keep = bs.datetime

    class Now(real_dt):
        @classmethod
        def now(cls, tz=None):
            return real_dt(2026, 12, 25, 16, 40, tzinfo=tz)
    bs.datetime = Now
    try:
        out, _ = run(Sess({**SITE, "futContractsDateDown:TXF": until(date(2026, 12, 24), row)}), date(2026, 11, 20), B)
    finally:
        bs.datetime = keep
    got = sorted(d for d in out if out[d].get("fut_foreign_net") is not None)
    ok("今天還沒公布：往前退一天，昨天以前照樣抓到；超過 28 天分段也沒有漏日",
       len(got) == 35 and got[0] == "2026-11-20" and got[-1] == "2026-12-24", (len(got), got[:1], got[-1:]))

    api = {**API_OK, bs.API_INST: inst("20261223"), bs.API_FUT: fut("20261223"), bs.API_PC: PC2[1:]}
    s = Sess({**SITE, "futContractsDateDown:TXF": "500"}, dict(api))
    out, log = run(s)
    ok("只有大台那個下載點壞掉：今天的散戶比、P/C 比照抓", out["2026-12-24"] == {k: v for k, v in WANT.items() if k != "fut_foreign_net"}, out)
    ok("……壞的那項用開放資料補（有哪天補哪天）、紀錄寫明是哪個", out["2026-12-23"].get("fut_foreign_net") == -99484
       and "futContractsDateDown 連試 3 次都回 HTTP 500" in log, (out, log))
    s = Sess({**SITE, "futDataDown": "500"}, dict(API_OK))
    out, _ = run(s, date(2026, 10, 20), B)
    ok("……同一輪不會一直重打壞掉的那個", sum(e == "futDataDown" for e, _ in s.posts) == 3, len(s.posts))


def part_api_bad():
    print("— 開放資料壞掉或不完整")

    def api(**kw):
        m = {"inst": bs.API_INST, "fut": bs.API_FUT, "pc": bs.API_PC}
        return run(Sess("403", {**API_OK, **{m[k]: v for k, v in kw.items()}}))

    out, log = api(inst=TimeoutError("x"))
    ok("三大法人抓不到：P/C 比照收，其他兩項留空", out.get("2026-12-24") == {"pc_oi_ratio": 59.95}, out)
    ok("……紀錄有寫哪一個抓不到", "三大法人 抓不到" in log, log)
    out, _ = api(inst=inst()[::-1])
    ok("身份別的順序換了：還是只認外資那一列", out.get("2026-12-24") == WANT, out)
    out, _ = api(pc=json.dumps(PC2).encode("utf-8-sig"))
    ok("檔案開頭多了編碼記號（BOM）也讀得懂", out.get("2026-12-24") == WANT, out)
    out, _ = api(inst=[TimeoutError("x"), inst()], fut=[TimeoutError("x"), fut()], pc=[TimeoutError("x"), PC2])
    ok("第一次逾時會再試一次", out.get("2026-12-24") == WANT, out)
    out, _ = api(inst=TimeoutError("x"), fut=TimeoutError("x"), pc=TimeoutError("x"))
    ok("三個都抓不到：回空的、不當掉", out == {}, out)
    out, _ = api(inst=b"<html>", pc=b"[]", fut=b'{"a":1}')
    ok("回的不是表格：回空的、不當掉", out == {}, out)
    rows = [{k: v for k, v in r.items() if k != "OpenInterest(Net)"} for r in inst()]
    out, log = api(inst=rows)
    ok("欄位改名：那一項留空並寫進紀錄", "fut_foreign_net" not in out["2026-12-24"] and "KeyError" in log, (out, log))
    zero = [inst_row("20261224", n, w, 0, 0) for n in ("臺股期貨", "小型臺指期貨") for w in ("自營商", "投信", "外資及陸資")]
    out, _ = api(inst=zero)
    ok("還沒公布的空殼（都是 0）不當真", out.get("2026-12-24") == {"pc_oi_ratio": 59.95}, out)
    rows = inst()
    rows[2] = inst_row("20261224", "臺股期貨", "外資及陸資", 6071, 105555, -1)
    out, _ = api(inst=rows)
    ok("外資 多−空≠淨額：外資那項不收、散戶比照收",
       "fut_foreign_net" not in out["2026-12-24"] and out["2026-12-24"]["retail_ratio"] == 20.96, out)
    rows = inst()
    rows[5] = inst_row("20261224", "小型臺指期貨", "外資及陸資", 3000, 7099, 5)
    out, _ = api(inst=rows)
    ok("小台有一列對不起來：散戶比不收、外資照收",
       "mxf_inst_net" not in out["2026-12-24"] and out["2026-12-24"]["fut_foreign_net"] == -99484, out)
    out, _ = api(inst=[r for i, r in enumerate(inst()) if i != 4])
    ok("小台少一個身份別：散戶比不收", "retail_ratio" not in out["2026-12-24"], out)
    out, _ = api(fut=fut("20261223"))
    ok("兩份檔不是同一天：不算散戶比（不拿別天的未沖銷量來除）",
       "retail_ratio" not in out["2026-12-24"] and out["2026-12-24"]["mxf_inst_net"] == -5099, out)
    out, _ = api(fut=[{**r, "OpenInterest": "-"} for r in fut()])
    ok("未沖銷量還沒公布：不算散戶比", "retail_ratio" not in out["2026-12-24"], out)
    out, _ = api(pc=pc(("20261224", 57700, 96253, "95.95"), ("20261223", 32997, 72583, "45.46")))
    ok("P/C 比跟口數對不起來的那天不收、別天照收",
       "pc_oi_ratio" not in out["2026-12-24"] and out["2026-12-23"]["pc_oi_ratio"] == 45.46, out)


def part_daily():
    print("— 每日更新")
    full = {"fut_foreign_net": 1, "retail_ratio": 1, "pc_oi_ratio": 1}
    start, end = date(2026, 8, 1), date(2027, 1, 8)
    d = {x: dict(full) for x in ("2026-12-01", "2026-12-24", "2026-12-28", "2026-12-29", "2027-01-08")}
    ok("沒有漏：往回補 7 天", bs.taifex_start(d, start, end) == date(2027, 1, 1), bs.taifex_start(d, start, end))
    d["2026-12-28"] = {"maint_ratio": 150, "pc_oi_ratio": 1}
    ok("中間漏一天：從漏的那天抓起", bs.taifex_start(d, start, end) == date(2026, 12, 28), bs.taifex_start(d, start, end))
    d["2026-09-01"] = {"maint_ratio": 150}
    ok(f"超過 {bs.GAP_DAYS} 天的舊洞不追", bs.taifex_start(d, start, end) == date(2026, 12, 28), bs.taifex_start(d, start, end))
    ok("不會早於這次的起點", bs.taifex_start(d, date(2027, 1, 5), end) == date(2027, 1, 5))
    ok("什麼都沒有：從起點抓", bs.taifex_start({}, start, end) == start)
    d["2026-12-20"] = {k: v for k, v in full.items() if k != "retail_ratio"}
    ok("只缺散戶比也算漏", bs.taifex_start(d, start, end) == date(2026, 12, 20), bs.taifex_start(d, start, end))

    keep = {k: getattr(bs, k) for k in ("datetime", "fetch_taifex", "fetch_foreign_spot", "fetch_breadth",
                                        "fetch_usdtwd_16", "fetch_yf")}
    hist = mfg.load_history
    try:
        site, starts = {}, []
        bs.fetch_taifex = lambda s, a, b: (starts.append(a), site)[1]
        bs.fetch_usdtwd_16 = lambda a, b: {}
        bs.fetch_yf = lambda *a: {"2026-12-28": 38000.0}
        bs.fetch_breadth = lambda s, d: {"limit_down": 3}
        mfg.load_history = lambda: []

        def day(when, spot):
            asked = []

            class Now(real_dt):
                @classmethod
                def now(cls, tz=None):
                    return real_dt.fromisoformat(when).replace(tzinfo=tz)
            bs.datetime = Now
            bs.fetch_foreign_spot = lambda s, ymd: (asked.append(ymd), spot)[1]
            daily = {"2026-12-24": {**full, "foreign_spot_yi": 1.0, "limit_down": 0}}
            with contextlib.redirect_stdout(io.StringIO()):
                bs.update_daily(None, daily, date(2026, 8, 1), real_dt.fromisoformat(when).date())
            return daily, asked
        daily, asked = day("2026-12-28T16:40", -50.0)
        ok("期交所還沒有今天：下午照樣補今天的外資買賣超、跌停、指數",
           daily.get("2026-12-28") == {"foreign_spot_yi": -50.0, "limit_down": 3, "taiex": 38000.0}, daily)
        ok("……證交所只問一次", asked == ["20261228"], asked)
        ok("期交所從 taifex_start 算出來的那天抓起", starts == [date(2026, 12, 17)], starts)
        site["2026-12-28"] = {"pc_oi_ratio": 60.0}
        daily, asked = day("2026-12-28T16:40", -50.0)
        ok("今天只有 P/C 比先到：外資買賣超、跌停、指數照樣補",
           daily.get("2026-12-28") == {"pc_oi_ratio": 60.0, "foreign_spot_yi": -50.0, "limit_down": 3, "taiex": 38000.0}, daily)
        site.clear()
        daily, asked = day("2026-12-28T07:30", -50.0)
        ok("開盤前不問、不會多出今天", asked == [] and "2026-12-28" not in daily, (asked, daily))
        daily, asked = day("2027-01-01T16:40", None)
        ok("休市日：不會多出一天", list(daily) == ["2026-12-24"], daily)
        daily, asked = day("2026-12-27T16:40", 5.0)
        ok("週末不問", asked == [], asked)
    finally:
        for k, v in keep.items():
            setattr(bs, k, v)
        mfg.load_history = hist


def part_lag():
    print("— 期交所的數字比別人舊")
    daily = bs._read_json(bs.DAILY_FILE, {})
    pol = bs.load_policy()
    whole = [x for x in sorted(daily) if all(daily[x].get(k) is not None for k in bs.TAIFEX_KEYS)]
    prev, d = whole[-2:]
    daily = {k: v for k, v in daily.items() if k <= d}
    full = bs.build_card(daily, pol)
    ok("都是同一天：不加註、檔案不多欄位", "lag_note" not in full and "還沒更新" not in full["verdict"] + bs.summary_line(full))
    daily[d] = {k: v for k, v in daily[d].items() if k not in ("fut_foreign_net", "mxf_inst_net", "mtx_oi", "retail_ratio")}
    card = bs.build_card(daily, pol)
    want = f"外資台指期淨空單 {bs._md(prev)}、小台散戶多空比 {bs._md(prev)} 的，還沒更新"
    ok("有兩項是前一天的：計分卡、晨報那一行都寫明是哪一天", card.get("lag_note") == want
       and want in card["verdict"] and want in bs.summary_line(card), (card.get("lag_note"), bs.summary_line(card)))
    card.update(score=6.0, active=True)
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        bs.maybe_push(card, {}, pol, send=False)
    ok("……推播內文也寫明", "⏳ " + want in buf.getvalue(), buf.getvalue()[-400:])


def part_vix():
    print("— 台指 VIX")

    class V:
        def __init__(self, code=200):
            self.code, self.urls = code, []

        def get(self, url, timeout=None):
            self.urls.append(url)
            ym = url.rsplit("/", 1)[1][:6]
            body = {"202612": "20261224 x 37.88\n20261228 x 36.50\n20261229 x 35.00\n", "202610": "20261015 x 30.10\n"}.get(ym, "")
            return Resp(body.encode("big5"), self.code, url=url)
    us = mfg.fetch_us_vix
    mfg.fetch_us_vix = lambda: {"2026-12-28": 15.0}
    try:
        h = [{"date": "2026-07-01"}, {"date": "2026-10-15"}, {"date": "2026-12-24", "tw_vix": 37.88},
             {"date": "2026-12-28", "tw_vix": None}, {"date": "2026-12-29"}]
        gaps = mfg.vix_gaps(h, "2026-12-29")
        ok("找得到近 3 個月缺的日子（太舊的、今天的不算）", gaps == ["2026-10-15", "2026-12-28"], gaps)
        rec, s = {"date": "2026-12-29"}, V()
        fills = mfg.attach_vix([rec], s, gaps)
        ok("網站恢復：今天的有、缺的也補回", rec["tw_vix"] == 35.0 and fills == [
            {"date": "2026-10-15", "tw_vix": 30.1}, {"date": "2026-12-28", "tw_vix": 36.5}], (rec, fills))
        rec, s, buf = {"date": "2026-12-29"}, V(403), io.StringIO()
        with contextlib.redirect_stdout(buf):
            fills = mfg.attach_vix([rec], s, gaps)
        ok("網站 403：留空、不補假的，美股 VIX 不受影響",
           rec["tw_vix"] is None and fills == [] and rec["us_vix"] == 15.0, (rec, fills))
        ok("……只問一次、紀錄寫明原因", len(s.urls) == 1 and "HTTP 403" in buf.getvalue(), (s.urls, buf.getvalue()))
        # 整支跑一遍：補回的真的寫進歷史檔（檔案都指到暫存夾）
        with tempfile.TemporaryDirectory() as td:
            keep = {k: getattr(mfg, k) for k in ("HISTORY_FILE", "STATE_FILE", "latest_available", "_session")}
            argv = sys.argv
            try:
                mfg.HISTORY_FILE, mfg.STATE_FILE = Path(td) / "h.json", Path(td) / "s.json"
                mfg._write_json(mfg.HISTORY_FILE, [{"date": "2026-12-24", "tw_vix": 1.0, "maint_ratio": 150.0},
                                                   {"date": "2026-12-28", "maint_ratio": 150.0}])
                mfg._session, sys.argv = V, ["x", "--quiet"]
                mfg.latest_available = lambda s, n: {"date": "2026-12-29", "maint_ratio": 150.0, "margin_yi": 1.0, "margin_chg_yi": 0.0}
                with contextlib.redirect_stdout(io.StringIO()):
                    mfg.main()
                got = {r["date"]: r.get("tw_vix") for r in mfg._read_json(mfg.HISTORY_FILE, [])}
                ok("整支跑：缺的補進歷史檔、原本有的不動", got == {"2026-12-24": 1.0, "2026-12-28": 36.5, "2026-12-29": 35.0}, got)
            finally:
                sys.argv = argv
                for k, v in keep.items():
                    setattr(mfg, k, v)
    finally:
        mfg.fetch_us_vix = us


if __name__ == "__main__":
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass
    before = {p.name: p.read_bytes() for p in bs.DATA.glob("*.json")}
    for part in (part_source, part_site, part_api_bad, part_daily, part_lag, part_vix):
        part()
    ok("data 資料夾的檔都沒被動到", before == {p.name: p.read_bytes() for p in bs.DATA.glob("*.json")})
    print(f"\n檢查 {N} 項：" + ("全部通過" if not FAILS else f"{len(FAILS)} 項沒過：" + "、".join(FAILS)))
    sys.exit(1 if FAILS else 0)
