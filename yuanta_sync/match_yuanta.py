# -*- coding: utf-8 -*-
r"""
對帳單上的基金名稱（銀行自己取的簡稱）→ 官方代號。純計算：不連網、不讀檔。

為什麼不能只比名字：銀行印的是簡稱（例如把「甲乙全球月球基建基金-新台幣A類型不配息」印成「甲乙月球基金不配息」；名稱是編的），
跟公會的正式名稱對不起來，硬比名字很容易對錯檔。**對錯檔比對不到嚴重**，所以用兩把鎖，而且兩把都要過：
  第一把（主要）：對帳單上每一份都印了「淨值日＋參考淨值」。候選＝在每一個淨值日，官方淨值都跟對帳單一模一樣的基金。
                  **至少要有兩個不同的淨值日**才算數：只有一天的話，同一天剛好同淨值的別檔基金太容易冒充
                  （實測全市場約兩成的基金，同一天找得到同幣別同淨值的別檔；兩天都相同的不到千分之一）。
                  所以剛買的基金第一個月會對不到，等第二份對帳單來就好。
  第二把（保險）：候選的正式名稱要跟簡稱「夠像」。先把兩邊開頭的投信公司名字拿掉再比（不然同一家公司的基金都很像）：
                  簡稱剩下的字，要照順序在正式名稱裡找得到七成以上；簡稱很短（三個字以內）就要全部找得到。
                  簡稱開頭如果是「別家」投信的名字，直接不算。
  **第一把鎖放進來的候選，只要有任何一檔過不了第二把 → 整筆當作對不到**：
                  那表示同淨值的不只本尊一檔，而我們分不出誰是誰（也可能本尊反而是名字沒過的那一檔）。
對到兩檔以上（常見：同一檔基金的 A 類型、N 類型淨值一樣、名字也都像）全部留著，
由用的人檢查「這幾檔現在的淨值是不是同一天、同一個數字」，不是就當作對不到。

透過銀行信託買的 ETF，對帳單印的是市價不是淨值 → 同一套方法改拿證交所的收盤價來對（kind＝"etf"）。
候選只收「公會的表裡也有、代號長得像上市代號」的（＝真的是 ETF，不會對到一般股票），名字用公會的正式名稱比；
收盤價只有兩位小數，所以多兩個條件：每一天收盤價都相同的候選只能剛好一檔；正式名稱是槓桿／反向型而簡稱沒寫的不算。
公會表裡的 ETF 在「基金」這條路一律不收（那裡登的是淨值，銀行印的是市價）。
"""
from __future__ import annotations

import re
import unicodedata

MIN_OBSERVATIONS = 2      # 至少要幾個不同的淨值日都對得上
NAME_MIN_SCORE = 0.7      # 簡稱（去掉公司名）的字，照順序在正式名稱裡找得到的比例
NAME_SHORT_LEN = 3        # 簡稱只剩這麼短的話，要全部找得到
PRICE_TOL = 1e-6
LISTED_CODE_RE = re.compile(r"^[0-9]{4,6}[A-Z]?$")       # 上市櫃代號的樣子（ETF）；一般基金的受益憑證代號是英文字母開頭
COMPANY_SUFFIXES = ("證券投資信託", "投信", "投顧")
LEVERAGE_FULL = ("正向", "反向", "倍")                    # 正式名稱有這些字＝槓桿／反向型
LEVERAGE_SHORT = ("正", "反", "倍")                       # 簡稱至少要帶到其中一個字才算同一種
_VARIANTS = str.maketrans({"臺": "台", "滙": "匯"})        # 異體字（NFKC 不會轉）：新臺幣／新台幣、滙豐／匯豐
_CN_DIGIT = {"○": "0", "〇": "0", "零": "0", "一": "1", "二": "2", "三": "3", "四": "4",
             "五": "5", "六": "6", "七": "7", "八": "8", "九": "9"}
_CN_YEAR_RE = re.compile("[" + "".join(_CN_DIGIT) + "]{4}")
_NUM_RE = re.compile(r"[0-9]+")


def norm(name) -> str:
    """全形→半形、異體字統一、四個連在一起的國字數字→阿拉伯數字（例：二○三○→2030）、去掉空白標點和「基金」兩個字。"""
    t = unicodedata.normalize("NFKC", str(name or "")).translate(_VARIANTS)
    t = _CN_YEAR_RE.sub(lambda m: "".join(_CN_DIGIT[c] for c in m.group(0)), t)
    t = re.sub(r"[\s\-－—_()（）\[\]【】.,，、。:：/]", "", t)
    return t.replace("基金", "").upper()


def common_len(a: str, b: str) -> int:
    """兩個字串照順序共同的字數（最長共同子序列）"""
    prev = [0] * (len(b) + 1)
    for x in a:
        cur = [0]
        for j, y in enumerate(b, 1):
            cur.append(prev[j - 1] + 1 if x == y else max(prev[j], cur[-1]))
        prev = cur
    return prev[-1]


def company_short(company) -> str:
    """「甲乙投信」→「甲乙」。不知道公司名就回空字串。"""
    c = norm(company)
    for suf in COMPANY_SUFFIXES:
        if c.endswith(suf) and len(c) > len(suf):
            return c[:-len(suf)]
    return c


def companies_of(tables: dict) -> set:
    """官方表裡所有投信公司的簡稱（用來認「簡稱開頭是不是別家公司」）"""
    out = set()
    for t in tables.values():
        for v in t.values():
            c = company_short(v.get("company", ""))
            if len(c) >= 2:
                out.add(c)
    return out


def _score(a: str, b: str) -> float:
    """a＝簡稱（已去公司名）、b＝正式名稱（已去公司名）：a 的字照順序在 b 裡找得到的比例；a 很短就要全部找得到。"""
    if len(a) < 2 or not b:
        return 0.0
    n = common_len(a, b)
    if len(a) <= NAME_SHORT_LEN:
        return 1.0 if n == len(a) else 0.0
    return n / len(a)


def name_score(short, full, company="", companies=()) -> float:
    """簡稱 vs 公會的正式名稱。company＝公會表上這一檔的公司名稱（有的話，兩邊開頭的公司名都先拿掉）；
    companies＝所有投信公司的簡稱：簡稱開頭是「別家」公司的名字 → 0 分。"""
    a, b, c = norm(short), norm(full), company_short(company)
    other = max((x for x in companies if x and x != c and a.startswith(x)), key=len, default="")
    if other and not (c and a.startswith(c) and len(c) >= len(other)):
        return 0.0
    if c and b.startswith(c):
        b = b[len(c):]
        if a.startswith(c):
            a = a[len(c):]
    # 簡稱裡的數字（年期、指數成分檔數、目標年份…）一定要整組出現在正式名稱裡：
    # 同系列的基金常常只差數字（30 年／7-10 年、50／100），那是不同的商品
    full_nums = set(_NUM_RE.findall(b))
    if any(n not in full_nums for n in _NUM_RE.findall(a)):
        return 0.0
    return _score(a, b)


def leverage_consistent(short, full) -> bool:
    """正式名稱是槓桿／反向型（正向、反向、幾倍），簡稱卻完全沒帶到 → 不是同一檔（原型和正2、反1 是不同的商品）"""
    a, b = norm(short), norm(full)
    return not any(m in b for m in LEVERAGE_FULL) or any(m in a for m in LEVERAGE_SHORT)


def match(name: str, observations: dict, tables: dict, cur: str | None = None, kind: str = "fund",
          min_obs: int = MIN_OBSERVATIONS, companies=None) -> list:
    """observations＝{日期: 對帳單上的淨值（或市價）}；tables＝{日期: {代號: {"name", "price", "cur", "company"}}}。
    kind＝"fund"：tables 是公會的淨值表。kind＝"etf"：tables 的 price 是證交所收盤價、name／company 是公會的正式資料。
    回傳對到的代號（最像的在前）；對不到回 []。
    - 淨值日少於 min_obs 個 → []（一天的巧合太容易發生）
    - observations 裡有任何一天不在 tables → []（資料不齊就不猜）
    - fund：幣別要一樣；長得像上市代號的不收（那是 ETF）。etf：只收長得像上市代號的
    - 每一天價格都相同的候選裡，有任何一檔名字不像 → []（分不出誰是本尊）
    - etf：候選要剛好一檔，而且槓桿／反向要一致"""
    if len(observations) < max(1, min_obs) or any(d not in tables for d in observations):
        return []
    cands = None
    info = {}
    for d, price in observations.items():
        hit = set()
        for code, v in tables[d].items():
            if bool(LISTED_CODE_RE.match(str(code))) != (kind == "etf"):
                continue
            try:
                same = abs(float(v["price"]) - float(price)) < PRICE_TOL
            except (KeyError, TypeError, ValueError):
                continue
            if same and (cur is None or v.get("cur") == cur):
                hit.add(code)
                info[code] = v
        cands = hit if cands is None else (cands & hit)
        if not cands:
            return []
    if kind == "etf" and len(cands) != 1:
        return []
    if companies is None:
        companies = companies_of(tables)
    scores = {}
    for c in cands:
        s = name_score(name, info[c].get("name", ""), info[c].get("company", ""), companies)
        if kind == "etf" and not leverage_consistent(name, info[c].get("name", "")):
            s = 0.0
        scores[c] = s
    if any(s < NAME_MIN_SCORE for s in scores.values()):
        return []
    return [c for c, _ in sorted(scores.items(), key=lambda x: (-x[1], x[0]))]
