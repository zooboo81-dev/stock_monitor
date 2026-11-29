# -*- coding: utf-8 -*-
r"""
銀行「綜合對帳單」PDF → 信託基金的月底庫存（名稱、單位數、本金、參考淨值、參考市值、淨值日）。
純解析：不連網、不寫檔、不印金額。

版面（2026-11-28 確認）：
  「帳戶總覽」：每種產品一列（臺幣活期存款、特定金錢信託…），右上角有「基準日：YYY年MM月DD日」。
      特定金錢信託那一列：幣別、原幣餘額（＝投資本金）、參考匯率、餘額。
  「一般基金總覽」：每筆基金兩行——
      第一行：基金名稱｜總投資本金（數字後面直接接幣別，例 12,345NTD）｜持有單位數｜參考淨值｜不含息參考市值｜損益…
      第二行：交易編號｜原始投資日期｜（匯率）｜淨值日期｜…
      同一檔基金可以有好幾筆（不同交易編號）。最後有「小計：」「基金總計：」。
做法：把每一頁的字照高度分行，照「由左到右的順序」讀；讀對沒有靠下面的核對把關（單位數×淨值≒市值、加總＝總計）。

最重要的原則：**看不懂就算核對沒過，不可以把「看不懂」當成「沒有基金」**。
  只有「帳戶總覽找得到，而且整份沒有任何信託的列、沒有基金表的痕跡、沒有任何『數字接幣別』的字」才承認是沒有基金。
  外幣計價的基金先不處理（要換匯，寧可缺、不要錯）→ 有外幣列就算沒過。
"""
from __future__ import annotations

import re
from datetime import date

MONEY_RE = re.compile(r"^(-?\d[\d,]*(?:\.\d+)?)([A-Z]{3})$")     # 12,345NTD、98.7654NTD（一定要數字開頭，單獨一個逗號不算）
PLAIN_RE = re.compile(r"^-?\d[\d,]*(?:\.\d+)?$")
ROC_DATE_RE = re.compile(r"^(\d{2,3})/(\d{1,2})/(\d{1,2})$")
AS_OF_RE = re.compile(r"基準日[：:]\s*(\d{2,3})年(\d{1,2})月(\d{1,2})日")
FUND_SECTION = "一般基金總覽"
FUND_TOTAL = "基金總計"
TRUST_WORD = "信託"
OVERVIEW = "帳戶總覽"
# 只要文字裡出現這些，就表示這份有基金表（就算我們沒解析出任何一筆）
TABLE_MARKERS = ("基金總計", "持有單位數", "參考淨值")
HOME_CUR = "NTD"
LINE_TOL = 3.5        # 高度差在這以內算同一行
NAME_MAX_X = 40       # 基金名稱從最左邊開始（實測 x≈18）
SECOND_LINE_MAX_GAP = 24   # 第二行（交易編號、淨值日那一行）最多在第一行下面這麼遠（實測約 13）
NAV_DATE_MAX_GAP = 10  # 淨值日最多比基準日早幾天


def _num(t: str) -> float:
    return float(t.replace(",", ""))


def _roc(m) -> date | None:
    try:
        return date(int(m.group(1)) + 1911, int(m.group(2)), int(m.group(3)))
    except ValueError:
        return None


def lines_of(words) -> list:
    """words＝page.get_text('words') → 照高度分行，每行由左到右：[(這一行的高度, [(x0, 字), …]), …]"""
    ws = sorted(((w[0], w[1], str(w[4])) for w in words), key=lambda w: (w[1], w[0]))
    lines, cur, y0 = [], [], None
    for x, y, t in ws:
        if y0 is None or abs(y - y0) <= LINE_TOL:
            cur.append((x, t))
            y0 = y if y0 is None else y0
        else:
            lines.append((y0, sorted(cur)))
            cur, y0 = [(x, t)], y
    if cur:
        lines.append((y0, sorted(cur)))
    return lines


def _trust_amount(toks):
    """這一行是不是帳戶總覽裡「信託」的那種列（前面的文字有「信託」、後面有數字）→ 回傳 (是不是, 原幣餘額或 None)。
    不要求字一模一樣：銀行把名稱改成「特定金錢信託(新臺幣)」、或把字拆成兩段，都還認得出來。
    註解那種整行都是字、沒有數字的不算。"""
    first_num = next((i for i, t in enumerate(toks) if PLAIN_RE.match(t) or MONEY_RE.match(t)), None)
    if first_num is None or TRUST_WORD not in "".join(toks[:first_num]):
        return False, None
    nums = [_num(t) for t in toks[first_num:] if PLAIN_RE.match(t)]
    return True, (nums[0] if nums else None)


def _fund_row(line) -> dict | None:
    """基金表的第一行 → {name, cur, cost, units, ref_nav, ref_value}；不是基金列回 None。"""
    if not line or line[0][0] >= NAME_MAX_X:
        return None
    toks = [t for _, t in line]
    first_money = next((i for i, t in enumerate(toks) if MONEY_RE.match(t)), None)
    if first_money is None or first_money == 0:
        return None
    name = "".join(toks[:first_money]).strip()
    if not name or name.endswith(("：", ":")) or PLAIN_RE.match(name) or ROC_DATE_RE.match(toks[0]):
        return None
    rest = toks[first_money:]
    money = [MONEY_RE.match(t) for t in rest]
    # 順序固定：本金(幣別) → 單位數(純數字) → 淨值(幣別) → 市值(幣別) → 後面是損益
    if len(rest) < 4 or not (money[0] and PLAIN_RE.match(rest[1]) and money[2] and money[3]):
        return None
    return {"name": name, "cur": money[0].group(2), "cost": _num(money[0].group(1)), "units": _num(rest[1]),
            "ref_nav": _num(money[2].group(1)), "nav_cur": money[2].group(2),
            "ref_value": _num(money[3].group(1)), "value_cur": money[3].group(2), "nav_date": None}


def parse_statement(doc) -> dict:
    """整份對帳單 → {"ym", "as_of", "funds", "total_cost", "total_value", "trust_cost", "checks"}。checks 全是 True 才能信。

    funds 每筆：name、cur、cost（本金）、units（單位數）、ref_nav（參考淨值）、ref_value（參考市值）、nav_date（淨值日）。
    沒有基金的月份：funds 是空的。"""
    as_of = None
    funds, totals = [], []
    has_overview = has_section = has_table = has_money = False
    trust_rows = []                      # 帳戶總覽裡「信託」那幾列的原幣餘額（＝本金）
    in_fund = False
    for page in doc:
        text = page.get_text("text")
        m = AS_OF_RE.search(text)
        if m and as_of is None:
            as_of = _roc(m)
        has_overview = has_overview or (OVERVIEW in text)
        has_table = has_table or any(k in text for k in TABLE_MARKERS)
        pending, pending_y = None, None          # 一筆基金的兩行一定在同一頁：換頁就不再等第二行
        in_overview = False                      # 只在「帳戶總覽」那張表裡認信託列（同一頁、標題之後、基金表之前）
        for y, line in lines_of(page.get_text("words")):
            first = line[0][1]
            toks = [t for _, t in line]
            has_money = has_money or any(MONEY_RE.match(t) for t in toks)
            if any(OVERVIEW in t for t in toks):
                in_overview = True
                continue
            if in_overview and not in_fund:
                is_trust, amount = _trust_amount(toks)
                if is_trust:
                    trust_rows.append(amount)
                    continue
            if first.startswith(FUND_SECTION):   # 表的標題在行首；註解裡也會提到這幾個字（「八、一般基金總覽揭露…」），那種不算
                has_section, in_fund, pending, in_overview = True, True, None, False
                continue
            if first.startswith(FUND_TOTAL):     # 不管在不在基金表裡都算：出現兩次以上＝有我們沒看懂的第二張表
                money = [MONEY_RE.match(t) for t in toks[1:]]
                money = [m for m in money if m]
                totals.append({"cost": _num(money[0].group(1)), "value": _num(money[1].group(1)),
                               "cur": money[0].group(2)} if len(money) >= 2 else None)
                in_fund, pending = False, None
                continue
            if not in_fund:
                continue
            row = _fund_row(line)
            if row is not None:
                funds.append(row)
                pending, pending_y = row, y
                continue
            if pending is not None:
                ds = [ROC_DATE_RE.match(t) for t in toks]
                ds = [d for d in ds if d]
                # 第二行：緊接在第一行下面、剛好兩個日期（原始投資日期、淨值日期），而且淨值日不會比投資日早
                if len(ds) == 2 and 0 < y - pending_y <= SECOND_LINE_MAX_GAP:
                    invested, nav_day = _roc(ds[0]), _roc(ds[1])
                    if invested is not None and nav_day is not None and nav_day >= invested:
                        pending["nav_date"] = nav_day
                pending = None                   # 不管是不是，下一行起都不再等（免得拿到別處的日期）
    total = totals[0] if len(totals) == 1 else None
    trust_known = [x for x in trust_rows if x is not None]
    trust_cost = sum(trust_known) if trust_rows and len(trust_known) == len(trust_rows) else None
    # 承認「沒有基金」的條件要很嚴：帳戶總覽找得到，而且整份沒有信託的列、沒有基金表的任何痕跡、沒有「數字接幣別」的字
    truly_empty = (has_overview and not trust_rows and not has_section and not has_table and not has_money
                   and not totals and not funds)

    def near(a, b, tol):
        return a is not None and b is not None and abs(a - b) <= tol

    fields_ok = bool(funds) and all(
        f["units"] > 0 and f["cost"] >= 0 and f["ref_nav"] > 0 and f["ref_value"] >= 0 and f["nav_date"] is not None
        for f in funds)
    n = len(funds)
    checks = {
        "有基準日": as_of is not None,
        "版面看得懂（解析得出基金列；或帳戶總覽裡沒有信託、整份也沒有基金表）": (has_section and bool(funds)) or truly_empty,
        "基金總計剛好一個": (len(totals) == 1 and total is not None) if funds or has_section else truly_empty,
        "每筆都有單位數、本金、淨值、市值、淨值日": fields_ok or truly_empty,
        "都是新台幣計價（外幣基金還不會算）": all(f["cur"] == HOME_CUR and f["nav_cur"] == HOME_CUR and f["value_cur"] == HOME_CUR
                                    for f in funds) and (total is None or total["cur"] == HOME_CUR),
        # 每筆的金額印到整數元，加總最多差「筆數」元
        "本金加總＝基金總計": (total is not None and near(sum(f["cost"] for f in funds), total["cost"], n + 1)) if funds else truly_empty,
        "市值加總＝基金總計": (total is not None and near(sum(f["ref_value"] for f in funds), total["value"], n + 1)) if funds else truly_empty,
        "每筆 單位數×參考淨值≒參考市值": (fields_ok and all(
            abs(f["units"] * f["ref_nav"] - f["ref_value"]) <= max(2.0, 0.0005 * f["ref_value"]) for f in funds)) or truly_empty,
        "淨值日不晚於基準日、也沒有早太多": (fields_ok and as_of is not None and all(
            0 <= (as_of - f["nav_date"]).days <= NAV_DATE_MAX_GAP for f in funds)) or truly_empty,
        # 帳戶總覽「信託」那幾列的原幣餘額＝投資本金；跟基金表的本金總計對得起來，才表示信託底下沒有別張表（債券、結構型…）被漏掉
        "基金總計的本金＝帳戶總覽的信託本金": (total is not None and near(trust_cost, total["cost"], n + 1)) if funds else truly_empty,
    }
    for f in funds:
        f.pop("nav_cur", None)
        f.pop("value_cur", None)
    return {"ym": f"{as_of:%Y%m}" if as_of else None, "as_of": as_of, "funds": funds,
            "total_cost": total["cost"] if total else None, "total_value": total["value"] if total else None,
            "trust_cost": trust_cost, "checks": checks}
