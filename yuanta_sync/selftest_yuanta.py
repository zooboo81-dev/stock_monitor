# -*- coding: utf-8 -*-
r"""parse_yuanta.py、match_yuanta.py、sync_yuanta（build_matches、rebuild）的自我檢查：
全部用假資料（自己編的基金名稱、代號、單位數、淨值），不讀任何真的對帳單、不連網。
    py -3 -X utf8 yuanta_sync\selftest_yuanta.py
全部 PASS 結束碼 0，有 FAIL 結束碼 1。改了這三支任何一支都要跑。
"""
import sys
from datetime import date
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import match_yuanta as mt  # noqa: E402
import parse_yuanta as py_  # noqa: E402

_results = []


def check(name, ok, note=""):
    _results.append(bool(ok))
    print(f"{'PASS' if ok else 'FAIL'}  {name}" + (f"（{note}）" if note and not ok else ""))


# ───────── 假的 PDF：一頁＝一串 (x, y, 字) ─────────
class Page:
    def __init__(self, words):
        self.words = [(x, y, x + 10, y + 8, t, 0, 0, 0) for x, y, t in words]

    def get_text(self, kind="text"):
        return self.words if kind == "words" else "\n".join(w[4] for w in self.words)


def overview(as_of="115年10月31日", trust="50,000", with_trust=True, title="帳戶總覽"):
    ws = [(452, 31, f"基準日：{as_of}"), (278, 58, title),
          (59, 81, "產品名稱"), (262, 81, "幣別"), (338, 81, "原幣餘額"), (513, 81, "餘額"),
          (18, 97, "臺幣活期存款"), (258, 97, "新臺幣"), (536, 97, "1,234")]
    if with_trust:
        ws += [(18, 145, "特定金錢信託"), (258, 145, "新臺幣"), (369, 145, trust), (440, 145, "1.0000"), (536, 145, trust)]
    return ws


# 兩筆基金：本金 20,000＋30,000＝50,000；市值 40,000＋36,000＝76,000；單位數×淨值＝市值
F1 = ("甲乙成長基金", "20,000NTD", "400.0000", "100.0000NTD", "40,000NTD", "115/01/05", "115/10/30")
F2 = ("丙丁極光探索Ｅ", "30,000NTD", "1,200.0000", "30.0000NTD", "36,000NTD", "114/03/09", "115/10/30")
TOTAL = ("50,000NTD", "76,000NTD")


def fund_page(funds=(F1, F2), total=TOTAL, header="一般基金總覽(不含某級別基金之庫存)", y0=58, extra_total=False, note=True):
    ws = [(18, y0, header),
          (18, y0 + 15, "基金名稱"), (158, y0 + 15, "總投資本金/幣別"), (231, y0 + 15, "持有單位數"),
          (295, y0 + 15, "參考淨值"), (356, y0 + 15, "不含息參考市值"), (439, y0 + 15, "不含息參考損益")]
    y = y0 + 46
    for name, cost, units, nav, value, d1, d2 in funds:
        ws += [(18, y, name), (176, y, cost), (239, y, units), (280, y, nav), (372, y, value),
               (461, y, "-"), (466, y, "123NTD"), (539, y, "1,000NTD")]
        if d1:
            ws += [(74, y + 13, "DP12345678"), (179, y + 13, d1), (263, y + 13, "　")]
        if d2:
            ws += [(291, y + 13, d2), (460, y + 13, "12.345%")]
        y += 26
    if total:
        ws += [(74, y + 10, "小計："), (170, y + 10, total[0]), (368, y + 10, total[1]),
               (74, y + 49, "基金總計："), (170, y + 49, total[0]), (368, y + 49, total[1]), (452, y + 49, "26,000NTD")]
        if extra_total:
            ws += [(74, y + 80, "基金總計："), (170, y + 80, total[0]), (368, y + 80, total[1])]
    if note:
        ws += [(18, y + 120, "八、一般基金總覽的補充說明（這一行是註解，不是表的標題）。"),
               (18, y + 140, "申購(買進)交易明細"),
               (18, y + 160, "115/10/05"), (63, y + 160, "甲乙成長基金"), (164, y + 160, "DP12345678"),
               (292, y + 160, "500NTD"), (396, y + 160, "　"), (452, y + 160, "100.0000NTD"), (554, y + 160, "5.0000")]
    return ws


def doc(*pages):
    return [Page(p) for p in pages]


def failed(st):
    return [k for k, v in st["checks"].items() if not v]


def parse_tests():
    st = py_.parse_statement(doc(overview(), fund_page()))
    check("正常的兩筆：全部核對通過", not failed(st), str(failed(st)))
    f = st["funds"]
    check("名稱、單位數、本金、淨值、市值、淨值日都讀對",
          len(f) == 2 and f[0]["name"] == "甲乙成長基金" and f[0]["units"] == 400.0 and f[0]["cost"] == 20000
          and f[0]["ref_nav"] == 100.0 and f[0]["ref_value"] == 40000 and f[0]["nav_date"] == date(2026, 10, 30)
          and f[1]["units"] == 1200.0 and f[1]["cur"] == "NTD", str(f))
    check("基準日、年月、總計、信託本金讀對",
          st["as_of"] == date(2026, 10, 31) and st["ym"] == "202610" and st["total_cost"] == 50000
          and st["total_value"] == 76000 and st["trust_cost"] == 50000, str({k: st[k] for k in ("as_of", "ym", "total_cost", "total_value", "trust_cost")}))
    check("註解裡提到「一般基金總覽」、後面的申購明細不會被當成基金", len(f) == 2)

    st = py_.parse_statement(doc(overview(), fund_page(funds=(F1, F1, F2), total=("70,000NTD", "116,000NTD")),))
    st2 = py_.parse_statement(doc(overview(trust="70,000"), fund_page(funds=(F1, F1, F2), total=("70,000NTD", "116,000NTD"))))
    check("同一檔基金有兩筆（不同交易編號）→ 都收、照常通過", len(st2["funds"]) == 3 and not failed(st2), str(failed(st2)))
    check("信託本金跟基金總計對不起來（信託底下還有別張表）→ 沒過",
          "基金總計的本金＝帳戶總覽的信託本金" in failed(st), str(failed(st)))

    st = py_.parse_statement(doc(overview(), fund_page(header="基金庫存總覽")))
    check("表的標題改了字 → 沒過（不可以當成沒有基金）", "版面看得懂（解析得出基金列；或帳戶總覽裡沒有信託、整份也沒有基金表）" in failed(st), str(failed(st)))
    st = py_.parse_statement(doc(overview(), fund_page(funds=((F1[0], "20,000", "400.0000", "100.0000", "40,000", F1[5], F1[6]),), total=("20,000NTD", "40,000NTD"))))
    check("金額後面沒有接幣別（版面改了）→ 一筆都讀不到 → 沒過", not st["funds"] and failed(st), str(failed(st)))
    st = py_.parse_statement(doc(overview(), fund_page(total=("50,000NTD", "99,999NTD"))))
    check("市值加總對不上總計 → 沒過", failed(st) == ["市值加總＝基金總計"], str(failed(st)))
    st = py_.parse_statement(doc(overview(trust="51,000"), fund_page(total=("51,000NTD", "76,000NTD"))))
    check("本金加總對不上總計 → 沒過", "本金加總＝基金總計" in failed(st), str(failed(st)))
    bad_units = (F1[0], F1[1], "401.0000", F1[3], F1[4], F1[5], F1[6])
    st = py_.parse_statement(doc(overview(), fund_page(funds=(bad_units, F2))))
    check("單位數×淨值跟市值對不上 → 沒過", failed(st) == ["每筆 單位數×參考淨值≒參考市值"], str(failed(st)))
    st = py_.parse_statement(doc(overview(), fund_page(funds=((*F1[:5], F1[5], None), F2))))
    check("有一筆讀不到淨值日 → 沒過", "每筆都有單位數、本金、淨值、市值、淨值日" in failed(st), str(failed(st)))
    st = py_.parse_statement(doc(overview(), fund_page(funds=((*F1[:6], "115/11/03"), F2))))
    check("淨值日比基準日晚 → 沒過", failed(st) == ["淨值日不晚於基準日、也沒有早太多"], str(failed(st)))
    st = py_.parse_statement(doc(overview(), fund_page(funds=((*F1[:6], "115/09/30"), F2))))
    check("淨值日比基準日早一個月 → 沒過", failed(st) == ["淨值日不晚於基準日、也沒有早太多"], str(failed(st)))
    usd = ("戊己美元基金", "1,000USD", "50.0000", "25.0000USD", "1,250USD", "115/01/05", "115/10/30")
    st = py_.parse_statement(doc(overview(), fund_page(funds=(F1, F2, usd))))
    check("有外幣計價的基金 → 沒過", "都是新台幣計價（外幣基金還不會算）" in failed(st), str(failed(st)))
    st = py_.parse_statement(doc(overview(), fund_page(extra_total=True)))
    check("基金總計出現兩次 → 沒過", "基金總計剛好一個" in failed(st), str(failed(st)))
    st = py_.parse_statement(doc(overview(), fund_page(total=None)))
    check("沒有基金總計那一列 → 沒過", "基金總計剛好一個" in failed(st), str(failed(st)))
    st = py_.parse_statement(doc(overview(as_of="115年13月40日"), fund_page()))
    check("基準日是壞的 → 沒過", "有基準日" in failed(st) and st["ym"] is None, str(failed(st)))
    st = py_.parse_statement(doc([(18, 30, "這是別種文件")]))
    check("完全不是對帳單 → 沒過", failed(st), str(failed(st)))

    st = py_.parse_statement(doc(overview(with_trust=False)))
    check("帳戶總覽裡沒有信託、整份也沒有基金表 → 承認是沒有基金（核對通過、0 筆）", not failed(st) and st["funds"] == [], str(failed(st)))
    st = py_.parse_statement(doc(overview(with_trust=True)))
    check("帳戶總覽有信託、卻沒有基金表 → 沒過（不可以當成沒有基金）", failed(st), str(failed(st)))
    st = py_.parse_statement(doc(overview(with_trust=False), [(18, 50, "持有單位數"), (100, 50, "參考淨值")]))
    check("沒有信託列、但看得到基金表的表頭 → 沒過", failed(st), str(failed(st)))
    st = py_.parse_statement(doc(overview(with_trust=False, title="資產總覽")))
    check("連帳戶總覽都找不到 → 沒過", failed(st), str(failed(st)))

    # 基金表跨頁：第二頁沒有標題，接著上一頁繼續
    p1 = fund_page(funds=(F1,), total=None, note=False)
    p2 = [(18, 40, F2[0]), (176, 40, F2[1]), (239, 40, F2[2]), (280, 40, F2[3]), (372, 40, F2[4]), (539, 40, "1NTD"),
          (74, 53, "DS00000001"), (179, 53, F2[5]), (291, 53, F2[6]),
          (74, 90, "基金總計："), (170, 90, TOTAL[0]), (368, 90, TOTAL[1])]
    st = py_.parse_statement(doc(overview(), p1, p2))
    check("基金表跨到下一頁 → 兩筆都收、核對通過", len(st["funds"]) == 2 and not failed(st), str(failed(st)))


def parse_tests_more():
    """審查後補的：判斷「沒有基金」不可以太容易成立、壞字不可以讓程式當掉、第二行不可以拿到別處的日期。"""
    def ov(trust_tokens):
        ws = [w for w in overview(with_trust=False)]
        return ws + trust_tokens

    st = py_.parse_statement(doc(ov([(18, 145, "特定金錢信託(新臺幣)"), (369, 145, "50,000"), (536, 145, "50,000")])))
    check("信託那一列改了名字（多了括號）、基金表又不見 → 沒過（不可以當成沒有基金）", failed(st), str(failed(st)))
    st = py_.parse_statement(doc(ov([(18, 145, "特定金錢"), (60, 145, "信託"), (258, 145, "新臺幣"), (369, 145, "50,000")])))
    check("「特定金錢」「信託」被拆成兩段、基金表又不見 → 沒過", failed(st), str(failed(st)))
    renamed = [(18, 58, "基金庫存一覽"), (18, 104, "甲乙成長基金"), (176, 104, "20,000NTD"), (239, 104, "400.0000"),
               (280, 104, "100.0000NTD"), (372, 104, "40,000NTD"), (74, 150, "合計："), (170, 150, "20,000NTD")]
    st = py_.parse_statement(doc(overview(with_trust=False), renamed))
    check("標題、總計、表頭全部改名（只剩『數字接幣別』的字）→ 沒過", failed(st), str(failed(st)))
    note_only = overview(with_trust=False) + [(18, 279, "一、上列產品如為投資帳戶或信託商品，原幣別金額均為投資本金"), (18, 300, "信託業法相關說明")]
    st = py_.parse_statement(doc(note_only))
    check("只有註解裡提到「信託」（整行沒有數字）→ 不算信託列，照樣承認沒有基金", not failed(st) and st["funds"] == [], str(failed(st)))
    st = py_.parse_statement(doc(overview(), fund_page() + [(300, 700, ","), (320, 700, "-"), (340, 700, ",NTD")]))
    check("頁面上有單獨的逗號、減號 → 不會當掉、照常通過", not failed(st), str(failed(st)))
    try:
        st = py_.parse_statement(doc(ov([(18, 145, "特定金錢信託"), (369, 145, ","), (536, 145, "1,2,3")])))
        ok = bool(failed(st))
    except Exception as e:  # noqa: BLE001
        ok = False
        print("    當掉了：", type(e).__name__)
    check("信託那一列的數字是怪字 → 不會當掉、算沒過", ok)

    # 第一行在頁尾、第二行被擠到下一頁；下一頁頁首剛好有兩個日期 → 不可以把那兩個日期當成淨值日
    p1 = fund_page(funds=((*F1[:5], None, None),), total=None, note=False)
    p2 = [(400, 16, "115/11/05"), (470, 16, "115/10/31"), (74, 40, "DP12345678"), (179, 40, F1[5]), (291, 40, F1[6]),
          (74, 90, "基金總計："), (170, 90, "20,000NTD"), (368, 90, "40,000NTD")]
    st = py_.parse_statement(doc(overview(trust="20,000"), p1, p2))
    check("第二行被擠到下一頁 → 不拿別處的日期湊數，那一筆沒有淨值日、算沒過",
          st["funds"] and st["funds"][0]["nav_date"] is None and "每筆都有單位數、本金、淨值、市值、淨值日" in failed(st), str(failed(st)))
    far = fund_page(funds=((*F1[:5], None, None), F2), total=TOTAL)
    far += [(179, 104 + 60, "115/01/05"), (291, 104 + 60, "115/10/30")]      # 離第一筆太遠的兩個日期
    st = py_.parse_statement(doc(overview(), far))
    check("兩個日期離第一行太遠 → 不算那一筆的第二行", st["funds"][0]["nav_date"] is None, str(st["funds"][0]["nav_date"]))


def match_tests():
    """名稱全部是編的（甲乙、庚辛、壬癸是假的投信；月球、深海、極光是假的主題），不是任何真實的基金或 ETF。"""
    check("名字正規化：全形、國字數字、標點、「基金」、異體字（臺→台）",
          mt.norm("甲乙二○三○ 目標（Ａ）基金") == "甲乙2030目標A" and mt.norm("新臺幣") == mt.norm("新台幣"))
    check("公司名稱 → 簡稱", mt.company_short("甲乙投信") == "甲乙" and mt.company_short("甲乙證券投資信託") == "甲乙" and mt.company_short("") == "")
    co, all_co = "甲乙投信", {"甲乙", "庚辛", "壬癸"}
    check("名字：簡稱的字照順序都在正式名稱裡 → 像", mt.name_score("甲乙月球基金不配息", "甲乙全球月球基建基金-新台幣A類型不配息", co, all_co) == 1.0)
    check("名字：簡稱沒寫公司名也可以", mt.name_score("月球基建台累", "甲乙全球月球基建基金-新臺幣A類型", co, all_co) >= 0.7)
    check("名字：去掉公司名以後只剩兩三個字 → 要全部找得到",
          mt.name_score("甲乙極光基金", "甲乙極光基金-新台幣A類型", co, all_co) == 1.0 and mt.name_score("甲乙極光基金", "甲乙極地基金-新台幣A類型", co, all_co) == 0.0)
    check("名字：同公司、開頭像、後面不同（深海科技 vs 深海債券）→ 不像", mt.name_score("甲乙深海科技", "甲乙深海債券基金", co, all_co) < 0.7)
    check("名字：同公司、同系列不同天期（30年 vs 7-10年）→ 不像", mt.name_score("甲乙月球債30年", "甲乙月球債7-10年基金", co, all_co) < 0.7)
    check("名字：簡稱開頭是別家投信 → 0 分（就算後面的字一模一樣）", mt.name_score("甲乙深海高息", "庚辛深海高息基金", "庚辛投信", all_co) == 0.0)
    check("名字：完全不同 → 0", mt.name_score("甲乙成長", "庚辛債券基金", "庚辛投信", all_co) == 0.0)
    check("槓桿／反向：正式名稱是正向2倍、簡稱沒寫 → 不是同一檔；簡稱有寫「正2」→ 可以",
          not mt.leverage_consistent("甲乙月球債30年", "甲乙月球債30年單日正向2倍基金")
          and mt.leverage_consistent("甲乙月球債30正2", "甲乙月球債30年單日正向2倍基金")
          and mt.leverage_consistent("甲乙月球債30年", "甲乙月球債30年基金"))

    d1, d2, d3 = date(2030, 1, 31), date(2030, 2, 28), date(2030, 3, 29)

    def t(**kw):
        return {c: {"name": n, "price": p, "cur": cur, "company": comp} for c, (n, p, cur, comp) in kw.items()}

    A = "甲乙投信"
    tables = {
        d1: t(A1=("甲乙成長基金-新台幣A類型", 10.5, "TWD", A), A2=("甲乙成長基金-新台幣N類型", 10.5, "TWD", A),
              B1=("甲乙成長收益基金", 10.5, "TWD", A), C1=("甲乙成長基金-美元", 10.5, "USD", A),
              Z9=("壬癸不相干基金", 20.0, "TWD", "壬癸投信"), **{"0099X": ("甲乙成長ETF基金", 10.5, "TWD", A)}),
        d2: t(A1=("甲乙成長基金-新台幣A類型", 11.0, "TWD", A), A2=("甲乙成長基金-新台幣N類型", 11.0, "TWD", A),
              B1=("甲乙成長收益基金", 10.6, "TWD", A), C1=("甲乙成長基金-美元", 11.0, "USD", A),
              Z9=("壬癸不相干基金", 21.0, "TWD", "壬癸投信"), **{"0099X": ("甲乙成長ETF基金", 11.0, "TWD", A)}),
        d3: t(A1=("甲乙成長基金-新台幣A類型", 12.0, "TWD", A), A2=("甲乙成長基金-新台幣N類型", 11.9, "TWD", A)),
    }
    check("只有一個淨值日 → 一律不給代號（就算淨值、名字都對得上）", mt.match("甲乙成長基金", {d1: 10.5}, tables, cur="TWD") == [])
    check("兩個淨值日都相同：同基金的兩個類型都留；幣別不對的、長得像上市代號的（ETF）不收",
          mt.match("甲乙成長基金", {d1: 10.5, d2: 11.0}, tables, cur="TWD") == ["A1", "A2"])
    check("三個淨值日：第三天只有 A 類型對得上 → 只剩它", mt.match("甲乙成長基金", {d1: 10.5, d2: 11.0, d3: 12.0}, tables, cur="TWD") == ["A1"])
    check("淨值有一天對不上 → 對不到", mt.match("甲乙成長基金", {d1: 10.5, d2: 11.5}, tables, cur="TWD") == [])
    check("淨值都對得上但名字不像 → 對不到", mt.match("壬癸極光基金", {d1: 10.5, d2: 11.0}, tables, cur="TWD") == [])
    check("有一天的官方資料沒查到 → 不猜", mt.match("甲乙成長基金", {d1: 10.5, date(2030, 4, 30): 1.0}, tables, cur="TWD") == [])
    check("沒有任何淨值日 → 對不到", mt.match("甲乙成長基金", {}, tables, cur="TWD") == [])
    # 本尊的名字沒過（銀行簡稱寫法太不一樣）、同淨值的別檔名字卻過了 → 不可以只交出那一檔別檔
    trap = {d: t(T1=("甲乙科技旗艦基金-新臺幣", p, "TWD", A), T2=("甲乙全球科技基金-新台幣", p, "TWD", A)) for d, p in ((d1, 30.0), (d2, 31.0))}
    check("兩檔兩天淨值都相同、簡稱只像其中一檔 → 整筆當作對不到（不可以只交出名字過的那一檔）",
          mt.name_score("甲乙全球科技", "甲乙全球科技基金-新台幣", A, {"甲乙"}) >= 0.7
          and mt.name_score("甲乙全球科技", "甲乙科技旗艦基金-新臺幣", A, {"甲乙"}) < 0.7
          and mt.match("甲乙全球科技", {d1: 30.0, d2: 31.0}, trap, cur="TWD") == [])

    # ETF：tables 的 price 是證交所收盤價，name／company 是公會的正式資料（build_matches 會這樣合起來）
    B = "庚辛投信"
    px = {d1: t(**{"0099X": ("庚辛極光探索ETF基金", 30.0, None, B), "0097Z": ("庚辛極光探索ETF基金", 30.0, None, B),
                   "0096L": ("庚辛月球債30年單日正向2倍基金", 8.0, None, B)}),
          d2: t(**{"0099X": ("庚辛極光探索ETF基金", 31.0, None, B), "0097Z": ("庚辛極光探索ETF基金", 31.5, None, B),
                   "0098Y": ("壬癸深海電子ETF基金", 31.0, None, "壬癸投信"), "0096L": ("庚辛月球債30年單日正向2倍基金", 8.1, None, B),
                   "A1": ("不是上市代號的", 31.0, None, B)}),
          d3: t(**{"0099X": ("庚辛極光探索ETF基金", 32.0, None, B), "0098Y": ("壬癸深海電子ETF基金", 32.0, None, "壬癸投信")})}
    check("ETF：兩天收盤價都相同、候選剛好一檔、名字像 → 對到", mt.match("極光探索Ｅ", {d1: 30.0, d2: 31.0}, px, kind="etf") == ["0099X"])
    check("ETF：只有一天 → 不給", mt.match("極光探索Ｅ", {d1: 30.0}, px, kind="etf") == [])
    check("ETF：收盤價都相同的有兩檔 → 不猜", mt.match("極光探索Ｅ", {d2: 31.0, d3: 32.0}, px, kind="etf") == [])
    check("ETF：唯一的候選名字不像 → 不給", mt.match("壬癸不相干", {d1: 30.0, d2: 31.0}, px, kind="etf") == [])
    check("ETF：唯一的候選是槓桿型、簡稱沒寫 → 不給（原型不在表裡時不可以拿正2來頂）",
          mt.match("庚辛月球債30年", {d1: 8.0, d2: 8.1}, px, kind="etf") == [])
    check("ETF：不是上市代號樣子的不收", mt.match("不是上市代號的", {d2: 31.0, d3: 31.0}, {d2: px[d2], d3: px[d2]}, kind="etf") != ["A1"])

    import sync_yuanta as sy

    class Fake:
        """假的官方資料。down＝連不上的日子（算失敗）；closed＝那天本來就沒資料（不算失敗）。"""

        def __init__(self, funds, stocks, down=(), closed=(), stock_closed=()):
            self.funds, self.stocks = funds, stocks
            self.down, self.closed, self.stock_closed, self.asked = set(down), set(closed), set(stock_closed), []

        def fund_table(self, d):
            self.asked.append(("fund", d))
            if d in self.down:
                return None, "公會連不上", True
            if d in self.closed:
                return None, "公會那天沒有資料", False
            return self.funds.get(d, {}), "", False

        def stock_table(self, d):
            self.asked.append(("stock", d))
            if d in self.stock_closed:
                return None, "證交所那天沒有行情", False
            return self.stocks.get(d, {}), "", False

    def stmt(as_of, rows):
        return {"as_of": as_of, "funds": [{"name": n, "cur": "NTD", "ref_nav": p, "nav_date": nd} for n, p, nd in rows]}

    # 公會的表（基金＋ETF 自己的淨值）；證交所的表（收盤價，ETF 的市價跟淨值差一點）
    for d, nav in ((d1, 29.9), (d2, 30.8), (d3, 31.7)):
        tables[d]["0055E"] = {"name": "庚辛極光探索ETF基金", "price": nav, "cur": "TWD", "company": B}
        tables[d]["0094H"] = {"name": "壬癸深海高息ETF基金", "price": nav, "cur": "TWD", "company": "壬癸投信"}
    stocks = {d1: {"0055E": {"name": "庚辛極光", "price": 30.0}, "9999": {"name": "某某電子", "price": 30.0}},
              d2: {"0055E": {"name": "庚辛極光", "price": 31.0}, "9999": {"name": "某某電子", "price": 31.0}},
              d3: {"0055E": {"name": "庚辛極光", "price": 32.0}}}
    d4 = date(2030, 3, 28)                                   # 這個月才買的那一檔，淨值日跟別人不一樣（用來確認真的沒去查）
    stmts = [stmt(d1, [("甲乙成長基金", 10.5, d1), ("極光探索Ｅ", 30.0, d1), ("已經賣掉的", 1.0, d1)]),
             stmt(d2, [("甲乙成長基金", 11.0, d2), ("極光探索Ｅ", 31.0, d2)]),
             stmt(d3, [("甲乙成長基金", 12.0, d3), ("甲乙成長基金", 12.0, d3), ("極光探索Ｅ", 32.0, d3), ("這個月才買的", 12.0, d4)])]
    fake = Fake(tables, stocks)
    m, problems, unmatched = sy.build_matches(stmts, fake)
    check("build_matches：基金對公會淨值；對不到的再拿去對收盤價（ETF），名字用公會的正式名稱比",
          m.get(("甲乙成長基金", "NTD")) == {"kind": "fund", "codes": ["A1"]}
          and m.get(("極光探索Ｅ", "NTD")) == {"kind": "etf", "codes": ["0055E"]}, str(m))
    check("build_matches：這個月才買的（只出現在一份）→ 先不對、列在對不到，不算問題；已經賣掉的不處理",
          unmatched == ["這個月才買的"] and problems == [] and ("已經賣掉的", "NTD") not in m, str((unmatched, problems)))
    check("build_matches：這個月才買的那一檔，連查都不去查（它的淨值日沒有被拿去問官方）", not any(d == d4 for _, d in fake.asked), str(fake.asked))
    one = [stmt(d3, [("同一份裡兩筆", 10.5, d1), ("同一份裡兩筆", 11.0, d2)])]
    m, problems, unmatched = sy.build_matches(one, Fake(tables, stocks))
    check("build_matches：同一份對帳單裡湊出兩個淨值日 → 還是算只出現一份，不對", m == {} and unmatched == ["同一份裡兩筆"], str(m))
    fake = Fake(tables, stocks, down=[d2])
    m, problems, unmatched = sy.build_matches(stmts, fake)
    check("build_matches：公會有一天連不上 → 那幾檔不猜、回報問題",
          ("甲乙成長基金", "NTD") not in m and problems == ["公會連不上"] and "甲乙成長基金" in unmatched, str((m, problems, unmatched)))
    check("build_matches：公會資料不齊的那幾檔，不可以改拿去對收盤價", not any(k == "stock" for k, _ in fake.asked), str(fake.asked))
    m, problems, unmatched = sy.build_matches(stmts, Fake(tables, stocks, closed=[d2]))
    check("build_matches：公會那天本來就沒資料 → 對不到、但不算問題（不會天天推失敗）",
          m == {} and problems == [] and len(unmatched) == 3, str((m, problems, unmatched)))
    m, problems, unmatched = sy.build_matches(stmts, Fake(tables, stocks, stock_closed=[d2]))
    check("build_matches：證交所那天沒有行情 → ETF 那檔對不到、不算問題；基金照樣對到",
          m.get(("甲乙成長基金", "NTD")) and ("極光探索Ｅ", "NTD") not in m and problems == [], str((m, problems)))
    # 基金（不是 ETF）在公會的表裡剛好缺了、證交所又有一檔別家同主題的 ETF 兩天同價 → 不可以對到那檔 ETF
    lost = [stmt(d1, [("甲乙深海高息", 30.0, d1)]), stmt(d2, [("甲乙深海高息", 31.0, d2)])]
    stocks2 = {d1: {"0094H": {"name": "壬癸深海", "price": 30.0}}, d2: {"0094H": {"name": "壬癸深海", "price": 31.0}}}
    m, problems, unmatched = sy.build_matches(lost, Fake(tables, stocks2))
    check("build_matches：別家投信、同主題、兩天同價的 ETF → 不會被拿來頂（簡稱開頭是別家公司）", m == {} and unmatched == ["甲乙深海高息"], str(m))
    m, problems, unmatched = sy.build_matches([stmt(d1, [("某某電子", 30.0, d1)]), stmt(d2, [("某某電子", 31.0, d2)])], Fake(tables, stocks))
    check("build_matches：證交所有、公會的表裡沒有的代號（一般股票）→ 不收", m == {}, str(m))
    two = [stmt(d2, [("同名不同檔", 11.0, d2)]), stmt(d3, [("同名不同檔", 12.0, d3), ("同名不同檔", 11.9, d3)])]
    m, problems, unmatched = sy.build_matches(two, Fake(tables, stocks))
    check("build_matches：同一天同一個名字有兩種淨值 → 不猜", m == {} and unmatched == ["同名不同檔"], str((m, unmatched)))
    check("build_matches：沒有對帳單、或最新一份沒有基金 → 什麼都不查",
          sy.build_matches([], Fake(tables, stocks)) == ({}, [], []) and sy.build_matches([stmt(d3, [])], Fake(tables, stocks)) == ({}, [], []))
    old = [stmt(date(2029, m_, 28), [("甲乙成長基金", 1.0, date(2029, m_, 28))]) for m_ in range(1, 9)]
    fake = Fake(tables, stocks)
    sy.build_matches(old + stmts, fake)
    check("build_matches：只看最近幾份對帳單（更舊的不查）",
          not any(d.year == 2029 and d.month <= 5 for _, d in fake.asked), str(sorted({d for _, d in fake.asked})[:3]))

    # 真的 Official（查表＋判斷算不算失敗）：把公會、證交所換成假的，快取放暫存資料夾
    import tempfile
    import fund_nav_snapshot as fn
    import tw_quote_snapshot as tq

    class FakeSitca:
        def __init__(self, result):
            self.result = result

        def day(self, d):
            return self.result

    class FakeSession:
        def __init__(self, payload):
            self.payload = payload

        def get(self, url, timeout=0):
            if isinstance(self.payload, Exception):
                raise self.payload
            payload = self.payload

            class R:
                def json(self):
                    return payload
            return R()

    big = {f"T{i:04d}Y": {"name": "假基金", "nav": 10.0 + i, "cur": "TWD", "company": "假投信"} for i in range(sy.MIN_FUND_TABLE)}
    saved_cache, saved_gap = sy.CACHE_DIR, tq.TWSE_GAP
    with tempfile.TemporaryDirectory() as tmp:
        sy.CACHE_DIR, tq.TWSE_GAP = Path(tmp) / "cache", 0
        try:
            def fund(result):
                o = sy.Official()
                o.sitca = FakeSitca(result)
                return o.fund_table(date(2030, 5, 31))

            t_, why, fail = fund(({}, "連不上"))
            check("Official：公會連不上／改版 → 算失敗", t_ is None and fail is True)
            t_, why, fail = fund(({}, ""))
            check("Official：公會那天完全沒有資料（假日）→ 不算失敗", t_ is None and fail is False)
            t_, why, fail = fund((dict(list(big.items())[:600]), ""))
            check("Official：公會有資料但少得不正常 → 算失敗、不存快取", t_ is None and fail is True and not list((Path(tmp) / "cache").glob("*.json")))
            t_, why, fail = fund((big, ""))
            check("Official：公會資料齊全 → 回表、存快取、帶公司名稱",
                  t_ is not None and fail is False and next(iter(t_.values())).get("company") == "假投信"
                  and len(list((Path(tmp) / "cache").glob("sitca2_*.json"))) == 1)

            def stock(payload):
                o = sy.Official()
                o.session = FakeSession(payload)
                return o.stock_table(date(2030, 6, 28))

            t_, why, fail = stock(RuntimeError("斷線"))
            check("Official：證交所連不上 → 算失敗", t_ is None and fail is True)
            t_, why, fail = stock({"stat": "很抱歉，沒有符合條件的資料!"})
            check("Official：證交所說那天沒有資料 → 不算失敗", t_ is None and fail is False)
            t_, why, fail = stock({"stat": "OK", "tables": [{"fields": ["代號", "名稱"], "data": [["1", "x"]]}]})
            check("Official：證交所說有資料、卻讀不出行情（格式改了）→ 算失敗", t_ is None and fail is True)
            t_, why, fail = stock(["不是物件"])
            check("Official：證交所回的不是預期的格式 → 算失敗", t_ is None and fail is True)
        finally:
            sy.CACHE_DIR, tq.TWSE_GAP = saved_cache, saved_gap


def sync_tests_more():
    """審查後補的：同一個月有兩份不一樣的、之前有基金這份卻讀成沒有——都不可以默默採用。"""
    import json
    import tempfile
    import sync_yuanta as sy

    class NoNet:
        def fund_table(self, d):
            return None, "測試不連網", False

        def stock_table(self, d):
            return None, "測試不連網", False

    saved = {k: getattr(sy, k) for k in ("PDF_DIR", "OUT_DIR", "FUNDS_CSV", "CHECK_JSON", "LOG_FILE", "open_pdf")}
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        sy.PDF_DIR, sy.OUT_DIR = root / "pdf", root / "out"
        sy.FUNDS_CSV, sy.CHECK_JSON, sy.LOG_FILE = sy.OUT_DIR / "funds.csv", sy.OUT_DIR / "check.json", root / "log.txt"
        sy.PDF_DIR.mkdir()
        docs = {}
        sy.open_pdf = lambda data, password: docs.get(data.decode("utf-8"))
        try:
            def put(name, key):
                (sy.PDF_DIR / name).write_bytes(key.encode("utf-8"))

            def run(extra=None):
                stmts, problems, warnings = sy.rebuild({"PDF密碼": "x", **(extra or {})}, official=NoNet())
                return stmts, problems, json.loads(sy.CHECK_JSON.read_text(encoding="utf-8"))

            docs["九月"] = doc(overview(as_of="115年09月30日"), fund_page(funds=((*F1[:6], "115/09/30"), (*F2[:6], "115/09/30"))))
            docs["十月"] = doc(overview(), fund_page())
            docs["十月只有一筆"] = doc(overview(trust="20,000"), fund_page(funds=(F1,), total=("20,000NTD", "40,000NTD")))
            docs["沒有基金"] = doc(overview(with_trust=False))
            put("綜合對帳單_202609.pdf", "九月")
            put("綜合對帳單_202610.pdf", "十月")
            put("綜合對帳單_202610_2.pdf", "十月")
            stmts, problems, info = run()
            check("同月份兩份內容一樣 → 當成同一份，照常", info["ok"] is True and sy._csv_data_rows(sy.FUNDS_CSV) == 4, str(problems))
            put("綜合對帳單_202610_2.pdf", "十月只有一筆")
            stmts, problems, info = run()
            oct_ = [s for s in info["statements"] if s["ym"] == "202610"][0]
            check("同月份兩份內容不一樣 → 分不出該用哪一份：那個月不採用、列成問題（不可以默默挑一份）",
                  oct_["ok"] is False and info["ok"] is False and any("分不出該用哪一份" in p for p in problems)
                  and sy._csv_data_rows(sy.FUNDS_CSV) == 2, str(problems))
            (sy.PDF_DIR / "綜合對帳單_202610_2.pdf").unlink()

            put("綜合對帳單_202610.pdf", "沒有基金")
            stmts, problems, info = run()
            oct_ = [s for s in info["statements"] if s["ym"] == "202610"][0]
            check("上一份有基金、這一份讀成沒有基金 → 不採用、列成問題、請老闆確認",
                  oct_["ok"] is False and info["ok"] is False and info["latest_ym"] == "202609"
                  and any("確認沒有基金的月份=202610" in p for p in problems), str(problems))
            stmts, problems, info = run({"確認沒有基金的月份": "202610"})
            oct_ = [s for s in info["statements"] if s["ym"] == "202610"][0]
            check("老闆在設定檔確認那個月真的沒有基金 → 採用（0 筆）", oct_["ok"] is True and oct_["n"] == 0 and info["ok"] is True, str(problems))
        finally:
            for k, v in saved.items():
                setattr(sy, k, v)


def sync_tests():
    """rebuild 在各種壞情況下不可以當掉、不可以把好的結果檔清空。全部在暫存資料夾裡做，不碰真的檔案。"""
    import json
    import tempfile
    import sync_yuanta as sy

    class NoNet:
        def fund_table(self, d):
            return None, "測試不連網", False

        def stock_table(self, d):
            return None, "測試不連網", False

    saved = {k: getattr(sy, k) for k in ("PDF_DIR", "OUT_DIR", "FUNDS_CSV", "CHECK_JSON", "LOG_FILE", "open_pdf")}
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        sy.PDF_DIR, sy.OUT_DIR = root / "pdf", root / "out"
        sy.FUNDS_CSV, sy.CHECK_JSON, sy.LOG_FILE = sy.OUT_DIR / "funds.csv", sy.OUT_DIR / "check.json", root / "log.txt"
        sy.PDF_DIR.mkdir()
        docs = {}

        def fake_open(data, password):
            key = data.decode("utf-8")
            if key == "壞檔":
                raise RuntimeError("假裝是壞掉的 PDF")
            return docs.get(key)                      # 找不到＝打不開（回 None）

        sy.open_pdf = fake_open
        try:
            def put(name, key):
                (sy.PDF_DIR / name).write_bytes(key.encode("utf-8"))

            docs["好一"] = doc(overview(as_of="115年09月30日"), fund_page(funds=((*F1[:6], "115/09/30"), (*F2[:6], "115/09/30"))))
            docs["好二"] = doc(overview(), fund_page())
            put("綜合對帳單_202609.pdf", "好一")
            put("綜合對帳單_202610.pdf", "好二")
            stmts, problems, warnings = sy.rebuild({"PDF密碼": "x"}, official=NoNet())
            rows = sy._csv_data_rows(sy.FUNDS_CSV)
            info = json.loads(sy.CHECK_JSON.read_text(encoding="utf-8"))
            check("rebuild：兩份好的 → 明細 4 列、結果檔 ok、兩份都列出來", rows == 4 and info["ok"] is True and len(info["statements"]) == 2
                  and info["latest_ym"] == "202610" and not problems, str((rows, problems)))
            check("rebuild：對不到代號只是提醒、不算問題，提醒裡沒有基金名稱",
                  len(info["unmatched"]) == 2 and len(warnings) == 1 and not any(n in warnings[0] for n in info["unmatched"]), str(warnings))

            put("綜合對帳單_202611.pdf", "壞檔")
            stmts, problems, warnings = sy.rebuild({"PDF密碼": "x"}, official=NoNet())
            info = json.loads(sy.CHECK_JSON.read_text(encoding="utf-8"))
            check("rebuild：多一份壞掉的 PDF → 不當掉、記成問題、其他兩份照樣在",
                  any("讀不了" in p for p in problems) and info["ok"] is False and sy._csv_data_rows(sy.FUNDS_CSV) == 4, str(problems))
            (sy.PDF_DIR / "綜合對帳單_202611.pdf").unlink()

            docs.clear()                               # 密碼改了：全部打不開
            stmts, problems, warnings = sy.rebuild({"PDF密碼": "x"}, official=NoNet())
            info = json.loads(sy.CHECK_JSON.read_text(encoding="utf-8"))
            check("rebuild：全部打不開 → 明細檔保留上一次的（不清空）、結果檔標成有問題",
                  sy._csv_data_rows(sy.FUNDS_CSV) == 4 and info["ok"] is False and any("保留上一次" in p for p in problems), str(problems))

            for p in sy.PDF_DIR.glob("*.pdf"):
                p.unlink()
            stmts, problems, warnings = sy.rebuild({"PDF密碼": "x"}, official=NoNet())
            info = json.loads(sy.CHECK_JSON.read_text(encoding="utf-8"))
            check("rebuild：對帳單資料夾被清空 → 明細檔保留、結果檔標成有問題（不可以寫成一切正常）",
                  sy._csv_data_rows(sy.FUNDS_CSV) == 4 and info["ok"] is False, str(info.get("problems")))

            sy.FUNDS_CSV.unlink()
            stmts, problems, warnings = sy.rebuild({"PDF密碼": "x"}, official=NoNet())
            info = json.loads(sy.CHECK_JSON.read_text(encoding="utf-8"))
            check("rebuild：第一次裝好、還沒有任何對帳單 → 不算問題", info["ok"] is True and info["statements"] == [] and not problems, str(problems))

            sy.CHECK_JSON.write_text(json.dumps({"ok": True, "statements": [{"ym": "202610"}]}), encoding="utf-8")
            sy.mark_failed("假裝出錯")
            info = json.loads(sy.CHECK_JSON.read_text(encoding="utf-8"))
            check("mark_failed：結果檔標成有問題、原本的對帳單清單留著",
                  info["ok"] is False and info["problems"] == ["假裝出錯"] and info["statements"] == [{"ym": "202610"}], str(info))
        finally:
            for k, v in saved.items():
                setattr(sy, k, v)


def main():
    print("— 解析（假的對帳單）—")
    parse_tests()
    parse_tests_more()
    print("— 對代號（假的官方淨值表）—")
    match_tests()
    print("— 同步在壞情況下的行為（暫存資料夾）—")
    sync_tests()
    sync_tests_more()
    bad = _results.count(False)
    print(f"結果：{len(_results) - bad} PASS、{bad} FAIL")
    return 0 if bad == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
