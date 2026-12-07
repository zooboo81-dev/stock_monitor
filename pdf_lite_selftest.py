# -*- coding: utf-8 -*-
r"""
pdf_lite 自我檢查 — 改了 pdf_lite.py、或升級 pypdf 之後跑這支；全過才可以上線（commit）。

  py -3 -X utf8 pdf_lite_selftest.py                   # 全部檢查（約 15 秒）
  py -3 -X utf8 pdf_lite_selftest.py --save-baseline   # 把這台電腦上真對帳單「現在讀到的結果」存成基準
                                                       # （只有確認讀得對之後才用，例如換新版 pypdf 並逐份核對過）

檢查四段：
  1. 假 PDF（這支現場做的，不含任何真資料）：同一行補空白、中文後面不補空白、同一條基線跳很遠＝新的一行、
     假粗體只算一次、Form 裡的字、裁切框外的字不算、兩種字框高度算法、TJ 字距、
     Form 要沿用外面設好的字距和字型、一般的繪圖狀態／標記／連結不影響讀字
  2. 密碼：RC4 加密的假 PDF，錯的密碼要打不開、對的密碼讀出來要跟沒加密的一模一樣
  3. 看不懂的要說看不懂：AES 加密、Type1 字型、旋轉頁、ActualText（直接寫或用名稱指過去）、對照表查不到的字、
     結構樹上的 ActualText、用繪圖狀態換字型、看得見的註解／表單欄位帶的字、可開關的圖層、壞掉的內容、
     不支援的參數、不是 PDF → 一定要丟 PdfLiteError
  4. 這台電腦上已下載的真對帳單（四支同步程式資料夾裡、排程真的會讀的 PDF；用各同步程式自己的開檔方式和密碼設定）：
     每一份都要打得開、讀得出字，而且跟基準一模一樣。
     基準＝2026-12-04 跟 PyMuPDF 逐字逐座標比對過、確認相同的讀取結果；
     只存雜湊和座標加總（不存內容、不存檔名），放 data/pdf_lite_baseline.json（不上 GitHub）。
     沒有這些資料夾（例如在 GitHub 雲端）就自動跳過這段；有基準卻找不到那麼多份對帳單（資料夾被搬走、改名）算沒過。
最後確認：整個過程沒有載入 PyMuPDF，也沒有載入任何要 Windows 審核的原生檔（.pyd/.dll）。
"""
from __future__ import annotations

import hashlib
import importlib
import io
import json
import logging
import sys
import time
from datetime import datetime
from pathlib import Path

for _s in ("stdout", "stderr"):
    try:
        getattr(sys, _s).reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))
import pdf_lite  # noqa: E402
from pdf_lite import PdfLiteError  # noqa: E402

BASELINE = ROOT / "data" / "pdf_lite_baseline.json"
results = []   # [(過了沒, 說明)]


def check(ok, msg):
    results.append((bool(ok), msg))
    print(("PASS  " if ok else "FAIL  ") + msg)
    return bool(ok)


# ───────────── 做假 PDF ─────────────
def _stream(data: bytes, dict_extra: bytes = b"") -> bytes:
    return b"<< /Length %d %s >>\nstream\n" % (len(data), dict_extra) + data + b"\nendstream"


def _pdf(objs: dict, trailer_extra: bytes = b"") -> bytes:
    """objs＝{物件編號: 內容}，1 號是 Catalog。自己算 xref，做出格式正確的 PDF。"""
    out = bytearray(b"%PDF-1.7\n%\xe2\xe3\xcf\xd3\n")
    n = max(objs)
    offs = {}
    for i in range(1, n + 1):
        offs[i] = len(out)
        out += b"%d 0 obj\n" % i + objs[i] + b"\nendobj\n"
    xref = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (n + 1)
    for i in range(1, n + 1):
        out += b"%010d 00000 n \n" % offs[i]
    out += b"trailer\n<< /Size %d /Root 1 0 R %s >>\nstartxref\n%d\n%%%%EOF\n" % (n + 1, trailer_extra, xref)
    return bytes(out)


# 字碼 → 字：1～3＝A B C（bfrange 字串寫法）、0x11～0x12＝X Y（bfrange 陣列寫法）、其他用 bfchar
TOUNICODE = b"""/CIDInit /ProcSet findresource begin
12 dict begin
begincmap
/CIDSystemInfo << /Registry (Adobe) /Ordering (UCS) /Supplement 0 >> def
/CMapName /Adobe-Identity-UCS def
/CMapType 2 def
1 begincodespacerange
<0000> <FFFF>
endcodespacerange
2 beginbfrange
<0001> <0003> <0041>
<0011> <0012> [<0058> <0059>]
endbfrange
8 beginbfchar
<0004> <0031>
<0005> <0032>
<000B> <624B>
<000C> <7E8C>
<000D> <8CBB>
<000E> <4EA4>
<000F> <6613>
<0010> <7A05>
endbfchar
endcmap
CMapName currentdict /CMap defineresource pop
end
end"""

# 頁面：MediaBox 600×800、裁切框 (20,30)～(580,770) → 頁面座標 x' = x - 20、y' = 770 - y（左上角原點、往下為正）
# 字型 A：英數字寬 0.5、中文字寬 1（預設）；字型 B 只用在 Form 裡
PAGE_CONTENT = b"""BT /F1 10 Tf 1 0 0 1 100 700 Tm <00010002> Tj ET
BT /F1 10 Tf 1 0 0 1 113 700 Tm <00040005> Tj ET
BT /F1 10 Tf 1 0 0 1 100 680 Tm <000B000C000D> Tj ET
BT /F1 10 Tf 1 0 0 1 132 680 Tm <000E000F0010> Tj ET
BT /F1 10 Tf 1 0 0 1 300 680 Tm <00040005> Tj ET
BT /F1 10 Tf 1 0 0 1 100 650 Tm <0003> Tj ET
BT /F1 10 Tf 1 0 0 1 100 650 Tm <0003> Tj ET
BT /F1 10 Tf 1 0 0 1 100 630 Tm [<0011> -300 <0012>] TJ ET
q /Fm1 Do Q
BT /F1 10 Tf 1 0 0 1 5 5 Tm <0001> Tj ET"""
FORM_CONTENT = b"BT /F2 10 Tf 1 0 0 1 100 700 Tm <0001> Tj ET"

FONT_A = (b"<< /Type /Font /Subtype /Type0 /BaseFont /SelfTestA /Encoding /Identity-H "
          b"/DescendantFonts [5 0 R] /ToUnicode 6 0 R >>")


def make_pdf(content=PAGE_CONTENT, page_extra=b"", font1=FONT_A, trailer_extra=b"", extra_objs=None,
             form=FORM_CONTENT, res_extra=b"") -> bytes:
    objs = {
        1: b"<< /Type /Catalog /Pages 2 0 R >>",
        2: b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        3: b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 600 800] /CropBox [20 30 580 770] "
           b"/Resources << /Font << /F1 4 0 R >> /XObject << /Fm1 11 0 R >> " + res_extra + b">> /Contents 12 0 R "
           + page_extra + b">>",
        4: font1,
        5: b"<< /Type /Font /Subtype /CIDFontType2 /BaseFont /SelfTestA "
           b"/CIDSystemInfo << /Registry (Adobe) /Ordering (Identity) /Supplement 0 >> "
           b"/FontDescriptor 7 0 R /DW 1000 /W [1 [500 500 500 500 500] 17 18 500] >>",
        6: _stream(TOUNICODE),
        # 字型 A 的上下緣 0.89＋0.109 不到 1 個字高 → PyMuPDF 會把字框撐成剛好 1 個字高
        7: b"<< /Type /FontDescriptor /FontName /SelfTestA /Flags 4 /FontBBox [0 -110 1000 890] /ItalicAngle 0 "
           b"/Ascent 890 /Descent -109 /CapHeight 700 /StemV 80 >>",
        8: b"<< /Type /Font /Subtype /Type0 /BaseFont /SelfTestB /Encoding /Identity-H "
           b"/DescendantFonts [9 0 R] /ToUnicode 6 0 R >>",
        9: b"<< /Type /Font /Subtype /CIDFontType2 /BaseFont /SelfTestB "
           b"/CIDSystemInfo << /Registry (Adobe) /Ordering (Identity) /Supplement 0 >> "
           b"/FontDescriptor 10 0 R /DW 1000 /W [1 [500 500 500 500 500]] >>",
        # 字型 B 沒寫上下緣（0）→ MuPDF 用 0.8／-0.2，加起來剛好 1 → 不用撐
        10: b"<< /Type /FontDescriptor /FontName /SelfTestB /Flags 4 /FontBBox [0 -200 1000 800] /ItalicAngle 0 "
            b"/Ascent 0 /Descent 0 /CapHeight 700 /StemV 80 >>",
        11: _stream(form, b"/Type /XObject /Subtype /Form /BBox [0 0 600 800] /Matrix [1 0 0 1 0 -100] "
                                  b"/Resources << /Font << /F2 8 0 R >> >>"),
        12: _stream(content),
    }
    objs.update(extra_objs or {})
    return _pdf(objs, trailer_extra)


A_TOP, A_BOT = 10 * 0.89 / 0.999, 10 * 0.109 / 0.999    # 字型 A、10 點字：基線上方 8.909、下方 1.091（合計剛好 10）


def _a(x0, x1, base):
    return (x0, base - A_TOP, x1, base + A_BOT)


EXPECT_TEXT = "AB 12\n手續費交易稅\n12\nC\nX Y\nA\n"
EXPECT_WORDS = [
    ("AB", _a(80, 90, 70)),
    ("12", _a(93, 103, 70)),          # 跟 AB 隔 0.3 個字高 → 同一行、中間補空白（英數字後面才補）
    ("手續費交易稅", _a(80, 142, 90)),   # 中文後面不補空白 → 黏成一個詞（跟 MuPDF 一樣；台新的「手續費交易稅」標題就是這樣）
    ("12", _a(280, 290, 90)),         # 同一條基線但跳很遠 → 新的一行（同一段）
    ("C", _a(80, 85, 120)),           # 同一個字在同一個位置印兩次（假粗體）→ 只算一次
    ("X", _a(80, 85, 140)),           # TJ 裡的 -300 → 往右 3 點＝0.3 個字高 → 補空白
    ("Y", _a(88, 93, 140)),
    ("A", (80, 162, 85, 172)),        # Form 裡的字（Matrix 往下移 100）；字型 B：基線上方 8、下方 2
]                                     # 最後那個 A 在裁切框外面 → 不算
EXPECT_BLOCK_LINE = [(0, 0), (0, 0), (1, 0), (1, 1), (2, 0), (3, 0), (3, 0), (4, 0)]


def same_words(got, exp, tol=1e-3):
    if [w[4] for w in got] != [t for t, _ in exp]:
        return False
    return all(abs(a - b) <= tol for w, (_, box) in zip(got, exp) for a, b in zip(w[:4], box))


# ───────────── 1～3：假 PDF ─────────────
def test_synthetic():
    print("── 1. 假 PDF：斷行、補空白、字框 ──")
    doc = pdf_lite.open(stream=make_pdf(), filetype="pdf")
    check(not doc.needs_pass and len(doc) == 1, "沒加密的 PDF：不用密碼、1 頁")
    page = doc[0]
    check(tuple(page.rect) == (0.0, 0.0, 560.0, 740.0) and page.rect.width == 560 and page.rect.height == 740,
          "頁面大小＝裁切框（560×740）")
    text, words = page.get_text("text"), page.get_text("words")
    if not check(text == EXPECT_TEXT, "整頁文字（同一行補空白、中文不補空白、跳很遠換行、假粗體只算一次、裁切框外不算）"):
        print("      讀到：", repr(text))
    if not check(same_words(words, EXPECT_WORDS), "每個詞的文字和座標（誤差 0.001 以內，含兩種字框高度算法、Form、TJ 字距）"):
        print("      讀到：", [(w[4], [round(x, 3) for x in w[:4]]) for w in words])
    check([tuple(w[5:7]) for w in words] == EXPECT_BLOCK_LINE, "段落／行的編號")
    # Form 要沿用呼叫當下的字距、縮放、字型：同樣的字，直接寫在頁面上、和包進 Form 裡，讀出來要一模一樣
    direct = pdf_lite.open(stream=make_pdf(content=b"BT /F1 10 Tf 50 Tz 5 Tc 2 Ts 1 0 0 1 100 600 Tm <00010002> Tj ET"))[0]
    inform = pdf_lite.open(stream=make_pdf(content=b"BT /F1 10 Tf 50 Tz 5 Tc 2 Ts ET /Fm1 Do",
                                           form=b"BT 1 0 0 1 100 700 Tm <00010002> Tj ET"))[0]
    wd, wf = direct.get_text("words"), inform.get_text("words")
    if not check([w[4] for w in wd] == ["A", "B"] and same_words(wf, [(w[4], w[:4]) for w in wd])
                 and [round(x, 3) for w in wd for x in (w[0], w[2])] == [80.0, 82.5, 85.0, 87.5]
                 and inform.get_text("text") == direct.get_text("text") == "A B\n",
                 "Form 沿用外面設好的字距、縮放、上移、字型（跟直接寫在頁面上一模一樣）"):
        print("      頁面：", [(w[4], [round(x, 3) for x in w[:4]]) for w in wd], "Form：", [(w[4], [round(x, 3) for x in w[:4]]) for w in wf])
    # 不會畫出字的東西不可以擋：一般的繪圖狀態和標記（含資源裡找不到名稱的）、連結、隱藏的註解、
    # 面積是 0 的簽章欄、註解清單裡壞掉的項目、有結構樹但沒有 ActualText
    one = b"BT /F1 10 Tf 1 0 0 1 100 700 Tm <0001> Tj ET"
    harmless = {
        "一般的繪圖狀態和標記": dict(content=b"/GS0 gs /GSx gs /Span /MC0 BDC /Span /MCx BDC " + one + b" EMC EMC",
                           res_extra=b"/ExtGState << /GS0 << /LW 1 >> >> /Properties << /MC0 << /MCID 0 >> >> "),
        "連結": dict(content=one, page_extra=b"/Annots [13 0 R] ",
                   extra_objs={13: b"<< /Type /Annot /Subtype /Link /Rect [0 0 10 10] /AP << /N 11 0 R >> >>"}),
        "隱藏的註解": dict(content=one, page_extra=b"/Annots [13 0 R] ",
                      extra_objs={13: b"<< /Type /Annot /Subtype /Square /F 2 /Rect [100 600 200 620] /AP << /N 11 0 R >> >>"}),
        "看不見的簽章欄": dict(content=one, page_extra=b"/Annots [13 0 R] ",
                        extra_objs={13: b"<< /Type /Annot /Subtype /Widget /FT /Sig /F 132 /Rect [0 0 0 0] /AP << /N 11 0 R >> >>"}),
        "註解清單裡壞掉的項目": dict(content=one, page_extra=b"/Annots [null 99 0 R] "),
        "有結構樹但沒有 ActualText": dict(
            content=b"/Span << /MCID 0 >> BDC " + one + b" EMC", page_extra=b"/StructParents 0 ",
            extra_objs={1: b"<< /Type /Catalog /Pages 2 0 R /StructTreeRoot 13 0 R >>",
                        13: b"<< /Type /StructTreeRoot /K [14 0 R] >>",
                        14: b"<< /Type /StructElem /S /Span /P 13 0 R /Pg 3 0 R /K [0 14 0 R] >>"}),
    }
    lg = logging.getLogger("pypdf")
    old_level = lg.level
    lg.setLevel(logging.CRITICAL)       # 「壞掉的項目」那個案例 pypdf 會印警告，不用看
    try:
        for what, kw in harmless.items():
            try:
                got = pdf_lite.open(stream=make_pdf(**kw))[0].get_text("text")
            except Exception as e:
                got = f"{type(e).__name__}: {e}"
            check(got == "A\n", f"不會畫出字的東西不可以擋：{what}" + ("" if got == "A\n" else f"（結果：{got!r}）"))
    finally:
        lg.setLevel(old_level)


def test_password():
    print("── 2. 密碼（RC4）──")
    plain = pdf_lite.open(stream=make_pdf())[0]
    text0, words0 = plain.get_text("text"), plain.get_text("words")
    pypdf = pdf_lite.pypdf
    w = pypdf.PdfWriter(clone_from=pypdf.PdfReader(io.BytesIO(make_pdf())))
    w.encrypt(user_password="selftest-user", owner_password="selftest-owner", algorithm="RC4-128")
    buf = io.BytesIO()
    w.write(buf)
    data = buf.getvalue()
    doc = pdf_lite.open(stream=data, filetype="pdf")
    check(doc.needs_pass, "加密的 PDF：要密碼")
    try:
        len(doc)
        locked = False
    except ValueError:
        locked = True
    check(locked, "還沒輸入密碼前讀不到頁")
    check(doc.authenticate("wrong-password") == 0 and doc.needs_pass, "錯的密碼打不開")
    check(doc.authenticate("selftest-user") > 0 and not doc.needs_pass, "對的密碼（使用者密碼）打得開")
    check(doc[0].get_text("text") == text0 and doc[0].get_text("words") == words0, "解密後讀到的跟沒加密的一模一樣")
    check(pdf_lite.open(stream=data).authenticate("selftest-owner") > 0, "擁有者密碼也打得開")


def must_refuse(what, fn):
    try:
        fn()
    except PdfLiteError:
        return check(True, f"看不懂要說看不懂：{what}")
    except Exception as e:
        return check(False, f"看不懂要說看不懂：{what}（丟的是 {type(e).__name__}，不是 PdfLiteError）")
    return check(False, f"看不懂要說看不懂：{what}（竟然沒丟錯，可能默默讀錯）")


def test_refuse():
    print("── 3. 看不懂的要說看不懂 ──")
    lg = logging.getLogger("pypdf")
    old_level = lg.level
    lg.setLevel(logging.CRITICAL)       # 下面有故意做壞的檔，pypdf 的警告不用印出來
    try:
        _refuse_cases()
    finally:
        lg.setLevel(old_level)


def _refuse_cases():
    zeros = b"<" + b"00" * 32 + b">"
    aes = make_pdf(trailer_extra=b"/Encrypt 13 0 R /ID [<00112233445566778899AABBCCDDEEFF> <00112233445566778899AABBCCDDEEFF>]",
                   extra_objs={13: b"<< /Filter /Standard /V 4 /R 4 /Length 128 /P -1028 "
                                   b"/CF << /StdCF << /CFM /AESV2 /AuthEvent /DocOpen /Length 16 >> >> "
                                   b"/StmF /StdCF /StrF /StdCF /O " + zeros + b" /U " + zeros + b" >>"})
    must_refuse("AES 加密", lambda: pdf_lite.open(stream=aes, filetype="pdf"))
    type1 = make_pdf(font1=b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
                     content=b"BT /F1 10 Tf 100 700 Td (Hi) Tj ET")
    must_refuse("Type1 字型", lambda: pdf_lite.open(stream=type1)[0].get_text("words"))
    must_refuse("旋轉 90 度的頁", lambda: pdf_lite.open(stream=make_pdf(page_extra=b"/Rotate 90 "))[0].get_text("text"))
    at = make_pdf(content=b"/Span << /ActualText (x) >> BDC BT /F1 10 Tf 1 0 0 1 100 700 Tm <0001> Tj ET EMC")
    must_refuse("ActualText 標記", lambda: pdf_lite.open(stream=at)[0].get_text("text"))
    at2 = make_pdf(content=b"/Span /MC0 BDC BT /F1 10 Tf 1 0 0 1 100 700 Tm <0001> Tj ET EMC",
                   res_extra=b"/Properties << /MC0 << /ActualText (x) >> >> ")
    must_refuse("ActualText 標記（用名稱指過去的寫法）", lambda: pdf_lite.open(stream=at2)[0].get_text("text"))
    tree = make_pdf(content=b"/Span << /MCID 0 >> BDC BT /F1 10 Tf 1 0 0 1 100 700 Tm <0001> Tj ET EMC",
                    page_extra=b"/StructParents 0 ",
                    extra_objs={1: b"<< /Type /Catalog /Pages 2 0 R /StructTreeRoot 13 0 R >>",
                                13: b"<< /Type /StructTreeRoot /K [14 0 R] >>",
                                14: b"<< /Type /StructElem /S /Span /P 13 0 R /Pg 3 0 R /K 0 /ActualText (x) >>"})
    must_refuse("ActualText 標記（寫在結構樹上的）", lambda: pdf_lite.open(stream=tree)[0].get_text("text"))
    # 字碼 0030 不在對照表裡：不可以拿字碼當字（會憑空多出一個「0」）
    unk = make_pdf(content=b"BT /F1 10 Tf 1 0 0 1 100 700 Tm <000400300005> Tj ET")
    must_refuse("對照表查不到的字", lambda: pdf_lite.open(stream=unk)[0].get_text("words"))
    gsf = make_pdf(content=b"BT /F1 10 Tf 1 0 0 1 100 700 Tm /GS1 gs <0001> Tj ET",
                   res_extra=b"/ExtGState << /GS1 << /Font [8 0 R 10] >> >> ")
    must_refuse("用繪圖狀態（ExtGState）換字型", lambda: pdf_lite.open(stream=gsf)[0].get_text("text"))
    for sub in (b"/FreeText", b"/Widget"):          # 看得見、自己帶外觀的
        ann = make_pdf(page_extra=b"/Annots [13 0 R] ",
                       extra_objs={13: b"<< /Type /Annot /Subtype " + sub + b" /Rect [100 600 200 620] /AP << /N 11 0 R >> >>"})
        must_refuse(f"註解／表單欄位帶的字（{sub.decode()[1:]}）", lambda ann=ann: pdf_lite.open(stream=ann)[0].get_text("text"))
    layers = make_pdf(extra_objs={1: b"<< /Type /Catalog /Pages 2 0 R /OCProperties << /OCGs [] /D << >> >> >>"})
    must_refuse("可以開關的圖層", lambda: pdf_lite.open(stream=layers)[0].get_text("text"))
    broken = make_pdf(content=b"BT /F1 10 Tf 1 0 0 Tm <0001> Tj ET")
    must_refuse("壞掉的內容（指令少參數）", lambda: pdf_lite.open(stream=broken)[0].get_text("text"))
    must_refuse("get_text('dict')", lambda: pdf_lite.open(stream=make_pdf())[0].get_text("dict"))
    must_refuse("get_text(sort=True)", lambda: pdf_lite.open(stream=make_pdf())[0].get_text("words", sort=True))
    must_refuse("不是 PDF 的檔", lambda: pdf_lite.open(stream=b"this is not a pdf", filetype="pdf"))
    must_refuse("要它讀 PDF 以外的格式", lambda: pdf_lite.open(stream=make_pdf(), filetype="xps"))


# ───────────── 4：真對帳單（只在這台電腦） ─────────────
SOURCES = [   # (同步程式資料夾, 模組, 名稱, [排程真的會讀的 PDF 子資料夾])
    ("sinopac_sync", "sync_sinopac", "永豐", ["月對帳單"]),
    ("yuanta_sync", "sync_yuanta", "元大銀行", ["對帳單"]),
    ("cathay_sync", "sync_cathay", "國泰美股", ["月對帳單", "買賣報告書", "海外所得"]),
    ("tssco_sync", "sync_bills", "台新", ["交割憑單"]),
]


def fingerprint(doc) -> dict:
    """讀取結果的指紋：文字和詞的雜湊＋座標加總（不存內容）。"""
    ht, hw = hashlib.sha256(), hashlib.sha256()
    csum, n, pages = 0.0, 0, 0
    for page in doc:
        pages += 1
        ht.update(page.get_text("text").encode("utf-8") + b"\f")
        for w in page.get_text("words"):
            hw.update(w[4].encode("utf-8") + b"\x00")
            csum += w[0] + w[1] + w[2] + w[3]
            n += 1
        hw.update(b"\f")
    return {"pages": pages, "text": ht.hexdigest()[:32], "words": hw.hexdigest()[:32], "n": n, "csum": round(csum, 4)}


def _same(old, new) -> bool:
    return ((old["pages"], old["text"], old["words"], old["n"]) == (new["pages"], new["text"], new["words"], new["n"])
            and abs(old["csum"] - new["csum"]) <= 0.01)


def test_real(save: bool):
    print("── 4. 這台電腦上的真對帳單 ──")
    have = [s for s in SOURCES if any(next((ROOT / s[0] / sub).glob("*.pdf"), None) is not None for sub in s[3])]
    base = json.loads(BASELINE.read_text(encoding="utf-8")).get("files", {}) if BASELINE.exists() else {}
    if not have:
        if base and not save:           # 有基準＝這台電腦本來有對帳單：一份都找不到就是資料夾被搬走或改名
            check(False, f"基準有 {len(base)} 份，這次一份對帳單都沒找到（對帳單資料夾被搬走或改名？確認後跑 --save-baseline）")
        else:
            print("（這裡沒有已下載的對帳單，跳過；在 GitHub 雲端跑時是正常的）")
        return
    if not base and not save:
        print("⚠ 還沒有基準檔 data/pdf_lite_baseline.json：這次只確認每份都讀得出來。確認讀得對之後跑 --save-baseline")
    newbase, all_open, in_base = {}, True, set()
    for folder, modname, label, subs in have:
        sys.path.insert(0, str(ROOT / folder))
        mod = importlib.import_module(modname)
        check(getattr(mod, "fitz", None) is pdf_lite, f"{label}同步程式讀 PDF 用的是 pdf_lite（不是 PyMuPDF）")
        pw = mod.load_settings().get("PDF密碼", "")
        c = dict(files=0, pages=0, same=0, new=0, bad=0, diff=0)
        for sub in subs:
            for pdf in sorted((ROOT / folder / sub).glob("*.pdf")):
                data = pdf.read_bytes()
                key = hashlib.sha256(data).hexdigest()[:32]
                c["files"] += 1
                try:
                    doc = mod.open_pdf(data, pw)          # 跟排程一模一樣的開檔方式（含密碼）
                    if doc is None:
                        raise ValueError("密碼打不開")
                    fp = fingerprint(doc)
                except Exception as e:
                    c["bad"] += 1
                    print(f"      打不開／讀不了：{folder}\\{sub}\\{pdf.name}（{type(e).__name__}）")
                    continue
                c["pages"] += fp["pages"]
                newbase[key] = fp
                if key in base:
                    in_base.add(key)
                if key not in base:
                    c["new"] += 1
                elif _same(base[key], fp):
                    c["same"] += 1
                else:
                    c["diff"] += 1
                    print(f"      跟基準不一樣：{folder}\\{sub}\\{pdf.name}")
        all_open &= c["bad"] == 0
        msg = f"{label}：{c['files']} 份（{c['pages']} 頁）"
        if c["bad"]:
            msg += f"有 {c['bad']} 份打不開"
        elif save or not base:
            msg += "都讀得出來"
        else:
            msg += f"都讀得出來，{c['same']} 份跟基準一模一樣"
            if c["diff"]:
                msg += f"、{c['diff']} 份不一樣"
            if c["new"]:
                msg += f"、{c['new']} 份是建基準之後才下載的（只確認讀得出來）"
        check(c["bad"] == 0 and (save or c["diff"] == 0), msg)
    if base and not save:
        # 對帳單只會越存越多：找到的比基準少＝資料夾被搬走或改名，這一段等於沒檢查到
        check(len(in_base) >= len(base), f"基準裡的 {len(base)} 份對帳單這次都有讀到" if len(in_base) >= len(base)
              else f"基準有 {len(base)} 份，這次只找到 {len(in_base)} 份（對帳單資料夾被搬走或改名？確認後跑 --save-baseline）")
    if save:
        if not all_open:
            check(False, "有對帳單打不開，不存基準（先查原因）")
            return
        BASELINE.parent.mkdir(exist_ok=True)
        BASELINE.write_text(json.dumps({
            "created": datetime.now().isoformat(timespec="seconds"),
            "pypdf": pdf_lite.pypdf.__version__,
            "note": "pdf_lite 讀這台電腦上真對帳單的結果（只存雜湊和座標加總，不存內容和檔名）。"
                    "2026-12-04 第一次建立時，已跟 PyMuPDF 逐字逐座標比對過、確認相同。",
            "files": newbase}, ensure_ascii=False, indent=1), encoding="utf-8")
        print(f"已存基準：{len(newbase)} 份 → {BASELINE.relative_to(ROOT)}")


def test_native():
    print("── 最後：有沒有載入會被 Windows 擋的東西 ──")
    bad = pdf_lite.native_modules_loaded()
    check(not bad, "沒有載入任何要 Windows 審核的原生檔" + (f"：{bad}" if bad else ""))
    check("fitz" not in sys.modules and "pymupdf" not in sys.modules, "沒有載入 PyMuPDF")


def main(argv=None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    save = "--save-baseline" in argv
    t0 = time.time()
    print(f"=== pdf_lite 自我檢查 {datetime.now():%Y-%m-%d %H:%M}（pypdf {pdf_lite.pypdf.__version__}）===")
    for name, fn, args in (("假 PDF", test_synthetic, ()), ("密碼", test_password, ()),
                           ("看不懂要說看不懂", test_refuse, ()), ("真對帳單", test_real, (save,)),
                           ("原生檔", test_native, ())):
        try:
            fn(*args)
        except Exception as e:
            check(False, f"{name}這段整個當掉：{type(e).__name__}: {e}")
    fails = [m for ok, m in results if not ok]
    print(f"結果：{len(results) - len(fails)} PASS、{len(fails)} FAIL（{time.time() - t0:.0f} 秒）")
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
