# -*- coding: utf-8 -*-
r"""
pdf_lite：對帳單同步程式用的「純 Python 版 PyMuPDF（fitz）」小子集。

為什麼有這支（2026-12-04）：
  Windows「智慧型應用程式控制」一直擋 PyMuPDF 沒有數位簽章的 _mupdf.pyd
  （2026-12-03、12-04 兩天擋 13 次：永豐、元大銀行、國泰美股的對帳單同步早上、下午一直失敗）。
  這支只用 Python 本身（有簽章）加上純 Python 的 pypdf，不載入任何要 Windows 審核的原生檔，
  所以沒有東西可以被擋。

誰在用：sinopac_sync、yuanta_sync、cathay_sync、tssco_sync 四支同步程式（import pdf_lite as fitz）。
要升級 pypdf、或改這支之前／之後：跑 py -3 -X utf8 pdf_lite_selftest.py，全過才可以上線。

只做同步程式用到的那幾樣：
  open(stream=bytes, filetype="pdf") → Document：needs_pass、authenticate(pw)、len()、逐頁、[i]、page_count、close()
  Page：get_text("words")、get_text("text")、rect
讀字的規則照 MuPDF 1.27.2（PyMuPDF 1.27.2.3）：字框高度、自動補空白、斷行、切字、字的順序都照它的算法，
2026-12-04 拿這台電腦上四家全部已下載的對帳單，跟 PyMuPDF 逐字逐座標比對過、結果相同（之後的回歸檢查見 pdf_lite_selftest.py）。

最重要的原則：看不懂就說看不懂（丟 PdfLiteError），不可以默默讀錯。
  目前只處理：Type0＋Identity-H 字型、RC4 加密（或沒加密）、沒有旋轉的頁面——四家對帳單都是這樣。
  遇到別的（例如銀行換了產生 PDF 的程式、改成 AES 加密）就丟錯，
  同步程式會當成「PDF 打不開／看不懂」回報並推播，不會寫進錯的數字。
  會丟錯的還有：字型對照表（ToUnicode）裡查不到的字、用 ExtGState 換字型、ActualText 標記（寫在內容裡或結構樹上）、
  看得見的註解或表單欄位自己帶的字（外觀串流）、可以開關的圖層、內容或結構格式壞掉。
  已知沒處理：表單欄位只有值、沒有外觀串流的（要靠閱讀器自己畫字）——這支讀不到那些字，也不會報錯。
"""
from __future__ import annotations

import io
import math
import re
import struct
import sys

__all__ = ["open", "Document", "Page", "Rect", "PdfLiteError", "native_modules_loaded"]


class PdfLiteError(RuntimeError):
    """這份 PDF 有本模組不會處理的東西（寧可說看不懂，也不要讀錯）。"""


# ───────────── pypdf：先把有原生檔的選配套件遮起來 ─────────────
# pypdf 一 import 就會「有裝就順便載入」：cryptography（加解密）、PIL（圖片）——兩個都有沒簽章的 .pyd。
# 遮起來之後 pypdf 改用自己純 Python 的 RC4、也不碰圖片（讀字用不到），就沒有東西會被 Windows 擋。
_NATIVE_OPTIONAL = ("cryptography", "Crypto", "Cryptodome", "PIL")


def _import_pypdf():
    masked = [n for n in _NATIVE_OPTIONAL if n not in sys.modules]
    for n in masked:
        sys.modules[n] = None          # import 會直接失敗 → pypdf 改用自己的純 Python 版本
    try:
        import pypdf
        from pypdf.generic import ContentStream
    finally:
        for n in masked:
            if n in sys.modules and sys.modules[n] is None:
                del sys.modules[n]
    return pypdf, ContentStream


pypdf, ContentStream = _import_pypdf()


def native_modules_loaded() -> list:
    """目前這個程序載入了哪些「不在 Python 安裝資料夾裡」的原生檔（.pyd/.dll）。自我檢查用：應該是空的。"""
    import os
    base = os.path.normcase(os.path.dirname(os.path.dirname(os.__file__)))   # …\pythoncore-3.14-64
    site = os.path.normcase(os.path.join(base, "lib", "site-packages"))
    out = []
    for name, mod in list(sys.modules.items()):
        f = getattr(mod, "__file__", None) or ""
        if f.lower().endswith((".pyd", ".dll", ".so")):
            nf = os.path.normcase(os.path.abspath(f))
            if nf.startswith(site) or not nf.startswith(base):
                out.append(f)
    return sorted(set(out))


# ───────────── 小工具：float32（MuPDF 用 float 算）、矩陣 ─────────────
_F32 = struct.Struct("f")
FLT_EPSILON = 1.1920928955078125e-07


def _f32(x: float) -> float:
    return _F32.unpack(_F32.pack(x))[0]


_IDENT = (1.0, 0.0, 0.0, 1.0, 0.0, 0.0)


def _mul(m, n):
    """m 再接 n（先套 m、再套 n），跟 MuPDF 的 fz_concat(m, n) 一樣。"""
    a, b, c, d, e, f = m
    A, B, C, D, E, F = n
    return (a * A + b * C, a * B + b * D, c * A + d * C, c * B + d * D, e * A + f * C + E, e * B + f * D + F)


def _vec(m, x, y):
    return (x * m[0] + y * m[2], x * m[1] + y * m[3])


def _num(x) -> float:
    try:
        return float(x)
    except (TypeError, ValueError):
        raise PdfLiteError(f"指令參數不是數字（{type(x).__name__}）")      # 不把原文放進訊息（訊息會進紀錄、推播）


class Rect(tuple):
    """跟 fitz.Rect 一樣可以用 x0、y0、x1、y1、width、height。"""
    def __new__(cls, x0, y0, x1, y1):
        return super().__new__(cls, (x0, y0, x1, y1))
    x0 = property(lambda s: s[0])
    y0 = property(lambda s: s[1])
    x1 = property(lambda s: s[2])
    y1 = property(lambda s: s[3])
    width = property(lambda s: s[2] - s[0])
    height = property(lambda s: s[3] - s[1])


# ───────────── 字型：Type0 / Identity-H ─────────────
_TOK = re.compile(rb"<[0-9A-Fa-f\s]*>|\[|\]|/[^\s/<>\[\]()%]+|[A-Za-z][A-Za-z0-9]*|-?\d+(?:\.\d+)?|\((?:\\.|[^\\)])*\)")


def _parse_tounicode(data: bytes) -> dict:
    """ToUnicode CMap → {code: 字串}（bfchar、bfrange 兩種寫法）。"""
    out = {}
    toks = [m.group(0) for m in _TOK.finditer(data)]
    mode, buf = None, []

    def val(t):
        if t.startswith(b"<"):
            return bytes.fromhex(re.sub(rb"\s", b"", t[1:-1]).decode("ascii"))
        return t

    def items(seq):
        res, i = [], 0
        while i < len(seq):
            if seq[i] == b"[":
                j = seq.index(b"]", i)
                res.append([val(t) for t in seq[i + 1:j]])
                i = j + 1
            else:
                res.append(val(seq[i]))
                i += 1
        return res

    def ucs(b):
        if not isinstance(b, bytes) or len(b) == 0 or len(b) % 2:
            return None
        return b.decode("utf-16-be", errors="surrogatepass")

    for t in toks:
        if t in (b"beginbfchar", b"beginbfrange"):
            mode, buf = t, []
        elif t == b"endbfchar" and mode == b"beginbfchar":
            it = items(buf)
            for src, dst in zip(it[0::2], it[1::2]):
                s = ucs(dst)
                if isinstance(src, bytes) and s:
                    out[int.from_bytes(src, "big")] = s
            mode = None
        elif t == b"endbfrange" and mode == b"beginbfrange":
            it = items(buf)
            for lo, hi, dst in zip(it[0::3], it[1::3], it[2::3]):
                if not (isinstance(lo, bytes) and isinstance(hi, bytes)):
                    continue
                a, b = int.from_bytes(lo, "big"), int.from_bytes(hi, "big")
                if b < a or b - a > 0xFFFF:
                    continue
                if isinstance(dst, list):
                    for k, d in enumerate(dst[: b - a + 1]):
                        s = ucs(d)
                        if s:
                            out[a + k] = s
                else:
                    s = ucs(dst)
                    if not s:
                        continue
                    base = list(s)
                    for k in range(b - a + 1):
                        out[a + k] = "".join(base[:-1]) + chr(ord(base[-1]) + k)
            mode = None
        elif mode is not None:
            buf.append(t)
    return out


def _parse_w(warr) -> dict:
    widths, i = {}, 0
    warr = list(warr or [])
    while i < len(warr):
        first = int(warr[i])
        nxt = warr[i + 1].get_object() if hasattr(warr[i + 1], "get_object") else warr[i + 1]
        if isinstance(nxt, list):
            for k, w in enumerate(nxt):
                widths[first + k] = _num(w)
            i += 2
        else:
            last, w = int(nxt), _num(warr[i + 2])
            for c in range(first, last + 1):
                widths[c] = w
            i += 3
    return widths


class _Font:
    def __init__(self, fobj):
        sub = fobj.get("/Subtype")
        if sub != "/Type0":
            raise PdfLiteError(f"不會讀這種字型：{sub}（只會 Type0）")
        enc = fobj.get("/Encoding")
        if enc != "/Identity-H":
            raise PdfLiteError(f"不會讀這種字型編碼：{enc}（只會 Identity-H）")
        df = fobj["/DescendantFonts"][0].get_object()
        self.dw = _num(df.get("/DW", 1000))
        self.w = _parse_w(df.get("/W"))
        fd = df.get("/FontDescriptor")
        fd = fd.get_object() if fd is not None else {}
        # MuPDF：字型描述檔的 Ascent／Descent（千分之一字高）；是 0 就用 0.8／-0.2
        a = _f32(_f32(_num(fd.get("/Ascent", 0))) / 1000.0)
        d = _f32(_f32(_num(fd.get("/Descent", 0))) / 1000.0)
        self.asc = a if a > 0 else _f32(0.8)
        self.desc = d if d < 0 else _f32(-0.2)
        tu = fobj.get("/ToUnicode")
        if tu is None:
            raise PdfLiteError("字型沒有 ToUnicode 對照表，讀不出字")
        self.tounicode = _parse_tounicode(tu.get_object().get_data())
        self.name = str(fobj.get("/BaseFont", ""))

    def width(self, cid: int) -> float:
        return self.w.get(cid, self.dw) / 1000.0


# ───────────── 字 → 行（照 MuPDF stext-device 的規則） ─────────────
SPACE_DIST = 0.15
SPACE_MAX_DIST = 0.8
BASE_MAX_DIST = 0.8
PARAGRAPH_DIST = 1.5


def _may_add_space(lastchar: int) -> bool:
    # 拉丁、希臘…一般標點、上下標、貨幣符號後面才補空白；中文字後面不補（所以「手續費交易稅」會黏在一起，跟 MuPDF 一樣）
    return lastchar != 32 and (lastchar < 0x700 or 0x2000 <= lastchar <= 0x20CF)


class _Stext:
    def __init__(self):
        self.blocks = []          # [ [line, …], … ]；line = {"dir": (x, y), "chars": [(c, bbox), …]}
        self.pen = (0.0, 0.0)
        self.lag_pen = (0.0, 0.0)
        self.start = (0.0, 0.0)
        self.lastchar = 0
        self.new_obj = False

    def begin_object(self):
        self.new_obj = True

    def _cur_line(self):
        if not self.blocks or not self.blocks[-1]:
            return None
        return self.blocks[-1][-1]

    def add_char(self, c: int, glyph_ok: bool, trm, adv: float, asc: float, desc: float):
        if 0x590 <= c <= 0x900:
            raise PdfLiteError("有由右到左的文字（希伯來／阿拉伯文），不會處理")
        dirx, diry = trm[0], trm[1]                       # (1,0) 轉過去
        ln = math.hypot(dirx, diry)
        if ln == 0:
            return
        ndir = (dirx / ln, diry / ln)
        size = math.sqrt(abs(trm[0] * trm[3] - trm[1] * trm[2]))
        p = (trm[4], trm[5])
        q = (trm[4] + adv * dirx, trm[5] + adv * diry)
        cur = self._cur_line()

        if cur is not None and not glyph_ok:
            self._append(cur, c, trm, size, self.pen, self.pen, asc, desc)
            self.lastchar = c
            return

        new_para, new_line, add_space = False, True, False
        if cur is None or (ndir[0] * cur["dir"][0] + ndir[1] * cur["dir"][1]) < 0.999:
            new_para = True
        else:
            if abs(q[0] - self.pen[0]) < FLT_EPSILON and abs(q[1] - self.pen[1]) < FLT_EPSILON and c == self.lastchar:
                return                                     # 同一個字在同一個位置印兩次（假粗體）
            dx, dy = p[0] - self.pen[0], p[1] - self.pen[1]
            spacing = (ndir[0] * dx + ndir[1] * dy) / size
            base_offset = (-ndir[1] * dx + ndir[0] * dy) / size
            if abs(base_offset) < BASE_MAX_DIST:
                if abs(spacing) < SPACE_DIST:
                    new_line = False
                elif -SPACE_MAX_DIST < spacing < 0 or 0 < spacing < SPACE_MAX_DIST:
                    add_space = _may_add_space(self.lastchar)
                    new_line = False
                # 其他（同一條基線、但跳很遠）＝新的一行、同一段
            elif abs(base_offset) <= PARAGRAPH_DIST:
                new_para = bool(self.new_obj and (p[0] - self.start[0]) > 0.5)
            else:
                new_para = True

        if new_para or not self.blocks:
            self.blocks.append([])
        if new_line or not self.blocks[-1]:
            self.blocks[-1].append({"dir": ndir, "chars": []})
            self.start = p
        line = self.blocks[-1][-1]
        if add_space:
            self._append(line, 32, trm, size, self.pen, p, asc, desc)
        self._append(line, c, trm, size, p, q, asc, desc)
        self.lastchar = c
        self.lag_pen = p
        self.pen = q
        self.new_obj = False

    @staticmethod
    def _append(line, c, trm, size, p, q, asc, desc):
        ax, ay = _vec(trm, 0.0, asc)
        dx, dy = _vec(trm, 0.0, desc)
        # PyMuPDF（JM_char_quad）：上下緣加起來不到 1 個字高 → 撐成剛好 1 個字高
        asc_dsc = _f32(_f32(asc - desc) + FLT_EPSILON)
        if asc_dsc >= 1:
            xs = (p[0] + dx, q[0] + dx, p[0] + ax, q[0] + ax)
            ys = (p[1] + dy, q[1] + dy, p[1] + ay, q[1] + ay)
            bbox = (min(xs), min(ys), max(xs), max(ys))
        else:
            if line["dir"] != (1.0, 0.0):
                raise PdfLiteError("有斜的或轉向的文字，不會處理")
            a2, d2 = asc / asc_dsc, desc / asc_dsc
            h = a2 - d2
            a2, d2 = a2 * size / h, d2 * size / h
            # 以字的原點為 (0,0)：上緣 = -a2、下緣 = -d2（y 往下）
            ox, oy = p
            llx = (p[0] + dx) - ox
            lrx = (q[0] + dx) - ox
            if llx < 0:
                llx = 0.0
            if lrx - llx < FLT_EPSILON:
                raise PdfLiteError("有寬度是 0 的字，不會處理")
            bbox = (ox + llx, oy - a2, ox + lrx, oy - d2)
        line["chars"].append((c, bbox))


# ───────────── 內容串流 → 每個字 ─────────────
class _Interp:
    def __init__(self, reader, stext: _Stext):
        self.reader = reader
        self.st = stext
        self.fonts = {}

    def font(self, resources, name):
        fonts = resources.get("/Font") if resources is not None else None
        if fonts is None or name not in fonts.get_object():
            raise PdfLiteError(f"找不到字型 {name}")
        ref = fonts.get_object().raw_get(name)
        key = (ref.idnum, ref.generation) if hasattr(ref, "idnum") else id(ref)
        if key not in self.fonts:
            self.fonts[key] = _Font(fonts.get_object()[name].get_object())
        return self.fonts[key]

    def run(self, contents, resources, ctm, depth=0, gs0=None):
        if depth > 12:
            raise PdfLiteError("Form 一層包一層太多層")
        cs = ContentStream(contents, self.reader)
        # 頁面從預設值開始；Form 照 PDF 規格繼承呼叫當下的整個狀態（gs0），只有座標換成 Form 自己的
        gs = dict(gs0) if gs0 is not None else {"Tc": 0.0, "Tw": 0.0, "Th": 1.0, "TL": 0.0, "font": None, "size": 0.0, "rise": 0.0}
        gs["ctm"] = ctm
        stack = []
        tm = tlm = None
        for operands, op in cs.operations:
            if op == b"q":
                stack.append(dict(gs))
            elif op == b"Q":
                if stack:
                    gs = stack.pop()
            elif op == b"cm":
                gs["ctm"] = _mul(tuple(_num(x) for x in operands[:6]), gs["ctm"])
            elif op == b"BT":
                tm = tlm = _IDENT
                self.st.begin_object()
            elif op == b"ET":
                tm = tlm = None
            elif op == b"Tc":
                gs["Tc"] = _num(operands[0])
            elif op == b"Tw":
                gs["Tw"] = _num(operands[0])
            elif op == b"Tz":
                gs["Th"] = _num(operands[0]) / 100.0
            elif op == b"TL":
                gs["TL"] = _num(operands[0])
            elif op == b"Ts":
                gs["rise"] = _num(operands[0])
            elif op == b"Tf":
                gs["font"] = self.font(resources, operands[0])
                gs["size"] = _num(operands[1])
            elif op in (b"Td", b"TD", b"Tm", b"T*", b"Tj", b"TJ", b"'", b'"'):
                if tm is None:
                    raise PdfLiteError("文字指令出現在 BT/ET 外面")
                if op == b"Td":
                    tlm = tm = _mul((1.0, 0.0, 0.0, 1.0, _num(operands[0]), _num(operands[1])), tlm)
                elif op == b"TD":
                    gs["TL"] = -_num(operands[1])
                    tlm = tm = _mul((1.0, 0.0, 0.0, 1.0, _num(operands[0]), _num(operands[1])), tlm)
                elif op == b"Tm":
                    tlm = tm = tuple(_num(x) for x in operands[:6])
                elif op == b"T*":
                    tlm = tm = _mul((1.0, 0.0, 0.0, 1.0, 0.0, -gs["TL"]), tlm)
                elif op == b"Tj":
                    tm = self.show(gs, tm, operands[0])
                elif op == b"'":
                    tlm = tm = _mul((1.0, 0.0, 0.0, 1.0, 0.0, -gs["TL"]), tlm)
                    tm = self.show(gs, tm, operands[0])
                elif op == b'"':
                    gs["Tw"], gs["Tc"] = _num(operands[0]), _num(operands[1])
                    tlm = tm = _mul((1.0, 0.0, 0.0, 1.0, 0.0, -gs["TL"]), tlm)
                    tm = self.show(gs, tm, operands[2])
                elif op == b"TJ":
                    for item in operands[0]:
                        if isinstance(item, (bytes, str)):
                            tm = self.show(gs, tm, item)
                        else:
                            tm = _mul((1.0, 0.0, 0.0, 1.0, -_num(item) / 1000.0 * gs["size"] * gs["Th"], 0.0), tm)
            elif op == b"Do":
                xobjs = resources.get("/XObject") if resources is not None else None
                if xobjs is None or operands[0] not in xobjs.get_object():
                    raise PdfLiteError(f"找不到 XObject {operands[0]}")
                xo = xobjs.get_object()[operands[0]].get_object()
                if xo.get("/Subtype") == "/Form":
                    m = tuple(_num(x) for x in xo.get("/Matrix", _IDENT))
                    res = xo.get("/Resources")
                    res = res.get_object() if res is not None else resources
                    saved = dict(gs)
                    self.run(xo, res, _mul(m, gs["ctm"]), depth + 1, gs)
                    gs = saved
            elif op == b"gs":
                egs = resources.get("/ExtGState") if resources is not None else None
                egs = egs.get_object() if egs is not None else None
                # 資源裡找不到這個名稱：MuPDF 當成語法錯誤跳過（等於沒有這個指令），所以這裡也不擋
                if egs is not None and operands[0] in egs and "/Font" in egs[operands[0]].get_object():
                    raise PdfLiteError("用 ExtGState 換字型，不會處理")
            elif op == b"BDC" and len(operands) > 1:
                props = operands[1]
                props = props.get_object() if hasattr(props, "get_object") else props
                if isinstance(props, str):          # 寫成名稱：字典放在資源的 /Properties 裡
                    table = resources.get("/Properties") if resources is not None else None
                    table = table.get_object() if table is not None else None
                    props = table[props].get_object() if table is not None and props in table else None   # 找不到＝沒有屬性
                if isinstance(props, dict) and "/ActualText" in props:
                    raise PdfLiteError("有 ActualText 標記，不會處理")

    def show(self, gs, tm, s):
        font = gs["font"]
        if font is None:
            raise PdfLiteError("還沒選字型就印字")
        if isinstance(s, str):
            raw = getattr(s, "original_bytes", None)
            if raw is None:
                raise PdfLiteError("讀不到字串的原始位元組")
        else:
            raw = bytes(s)
        if len(raw) % 2:
            raise PdfLiteError("Identity-H 字串長度是單數")
        size, th, rise = gs["size"], gs["Th"], gs["rise"]
        tsm = (size * th, 0.0, 0.0, size, 0.0, rise)
        for i in range(0, len(raw), 2):
            code = (raw[i] << 8) | raw[i + 1]
            w0 = font.width(code)
            trm = _mul(_mul(tsm, tm), gs["ctm"])
            u = font.tounicode.get(code)
            if not u:
                # 不可以拿字碼當字（字碼 0x30 會憑空變成「0」，金額就錯了）
                raise PdfLiteError(f"字碼 {code:04X} 在字型對照表（ToUnicode）裡查不到，讀不出字")
            # 控制字元（PDF 把 \r \n 也畫成字）一律當空白，跟 MuPDF 一樣（不然文字輸出會多斷行）
            cps = [32 if ord(ch) < 32 else ord(ch) for ch in u]
            self.st.add_char(cps[0], True, trm, w0, font.asc, font.desc)
            for extra in cps[1:]:
                self.st.add_char(extra, False, trm, 0.0, font.asc, font.desc)
            tm = _mul((1.0, 0.0, 0.0, 1.0, (w0 * size + gs["Tc"]) * th, 0.0), tm)
        return tm


# ───────────── 對外：Document / Page ─────────────
def _box(obj, key):
    v = obj.get(key)
    if v is None:
        return None
    v = [_num(x) for x in v.get_object()]
    return (min(v[0], v[2]), min(v[1], v[3]), max(v[0], v[2]), max(v[1], v[3]))


def _struct_has_actualtext(root) -> bool:
    """有標記的 PDF 可以把 ActualText 寫在結構樹上（內容裡只留編號）：MuPDF 會拿它取代讀到的字，這支不會 → 有就要說看不懂。
    只沿著 /K（子節點）走，不走 /P、/Pg（會繞回頁面）。"""
    if "/StructTreeRoot" not in root:
        return False
    todo, seen, steps = [root.raw_get("/StructTreeRoot")], set(), 0
    while todo:
        o = todo.pop()
        steps += 1
        if steps > 500000:
            raise PdfLiteError("結構樹太大，不會處理")
        if hasattr(o, "idnum"):
            key = (o.idnum, o.generation)
            if key in seen:
                continue
            seen.add(key)
            o = o.get_object()
        if isinstance(o, dict):
            if "/ActualText" in o:
                return True
            if "/K" in o:
                todo.append(o.raw_get("/K"))
        elif isinstance(o, list):
            todo.extend(o)
    return False


class Page:
    def __init__(self, doc, index):
        self.parent, self.number = doc, index
        self._pg = doc._reader.pages[index]
        rot = int(self._pg.get("/Rotate", 0) or 0) % 360
        if rot:
            raise PdfLiteError(f"第 {index + 1} 頁有旋轉 {rot} 度，不會處理")
        if _num(self._pg.get("/UserUnit", 1)) != 1:
            raise PdfLiteError("頁面有 UserUnit，不會處理")
        mb = _box(self._pg, "/MediaBox") or (0.0, 0.0, 612.0, 792.0)
        cb = _box(self._pg, "/CropBox")
        if cb:
            cb = (max(cb[0], mb[0]), max(cb[1], mb[1]), min(cb[2], mb[2]), min(cb[3], mb[3]))
            if cb[0] >= cb[2] or cb[1] >= cb[3]:
                cb = mb
        else:
            cb = mb
        self._box = cb
        self.rect = Rect(0.0, 0.0, cb[2] - cb[0], cb[3] - cb[1])
        self._stext = None

    @property
    def rotation(self):
        return 0

    def _check_annots(self):
        # 註解、表單欄位的字畫在它自己的「外觀串流」裡，不在頁面內容裡：這支不讀 → 有就說看不懂
        # （連結、便條的小視窗不算；隱藏的、面積是 0 的本來就不會畫出來，也不算）
        annots = self._pg.get("/Annots")
        annots = annots.get_object() if annots is not None else []
        for a in annots:
            a = a.get_object() if a is not None else None
            if not isinstance(a, dict):                    # null、指到不存在的物件：等於沒有
                continue
            if int(a.get("/F", 0) or 0) & (2 | 32):        # 隱藏／不顯示：不會畫出來
                continue
            r = _box(a, "/Rect")
            if r is None or r[2] - r[0] <= 0 or r[3] - r[1] <= 0:      # 面積是 0（例如看不見的數位簽章欄）
                continue
            if a.get("/Subtype") not in ("/Link", "/Popup") and a.get("/AP") is not None:
                raise PdfLiteError(f"第 {self.number + 1} 頁有註解或表單欄位（{a.get('/Subtype')}），上面的字不會讀")

    def _build(self):
        if self._stext is None:
            st = _Stext()
            ctm = (1.0, 0.0, 0.0, -1.0, -self._box[0], self._box[3])      # PDF → 左上角原點、y 往下
            try:
                self._check_annots()
                contents = self._pg.get_contents()
                if contents is not None:
                    res = self._pg.get("/Resources")
                    res = res.get_object() if res is not None else None
                    _Interp(self.parent._reader, st).run(contents, res, ctm)
            except PdfLiteError:
                raise
            except Exception as e:        # 格式壞掉（少參數、少欄位…）也一律說看不懂，不讓別種錯誤漏出去
                raise PdfLiteError(f"第 {self.number + 1} 頁的內容讀不懂：{type(e).__name__}") from e
            self._stext = st
        return self._stext

    def _visible_chars(self):
        x0, y0, x1, y1 = self.rect
        for bno, block in enumerate(self._build().blocks):
            for lno, line in enumerate(block):
                yield bno, lno, [(c, b) for c, b in line["chars"]
                                 if not (x0 >= b[2] or y0 >= b[3] or x1 <= b[0] or y1 <= b[1])]

    def get_text(self, option="text", **kwargs):
        if kwargs:
            raise PdfLiteError(f"get_text 不支援參數 {sorted(kwargs)}")
        if option == "words":
            return self._words()
        if option == "text":
            out = []
            for _, _, chars in self._visible_chars():
                s = "".join(chr(c) for c, _ in chars)
                if s and chars[-1][0] != 10:
                    s += "\n"
                out.append(s)
            return "".join(out)
        raise PdfLiteError(f"get_text 不支援 {option!r}")

    def _words(self):
        words = []
        for bno, lno, chars in self._visible_chars():
            wno, buf, box = 0, [], None
            for c, b in chars:
                if c == 0x200D and not buf:
                    continue
                delim = c <= 32 or c == 160 or 0x202A <= c <= 0x202E
                if delim:
                    if not buf:
                        continue
                    if box and box[0] < box[2] and box[1] < box[3]:
                        words.append((box[0], box[1], box[2], box[3], "".join(buf), bno, lno, wno))
                        wno += 1
                    buf, box = [], None
                    continue
                buf.append(chr(c))
                if b[0] < b[2] and b[1] < b[3]:
                    box = b if box is None else (min(box[0], b[0]), min(box[1], b[1]), max(box[2], b[2]), max(box[3], b[3]))
            if buf and box and box[0] < box[2] and box[1] < box[3]:
                words.append((box[0], box[1], box[2], box[3], "".join(buf), bno, lno, wno))
        return words


class Document:
    def __init__(self, data: bytes):
        try:
            self._reader = pypdf.PdfReader(io.BytesIO(data), strict=False)
        except Exception as e:
            raise PdfLiteError(f"PDF 結構讀不懂：{type(e).__name__}") from None
        self.is_encrypted = bool(self._reader.is_encrypted)
        self._unlocked = not self.is_encrypted
        if self.is_encrypted:
            self._check_crypt()
            if self._try(""):
                self._unlocked = True
        self.needs_pass = not self._unlocked
        self.is_closed = False
        self._doc_checked = False

    def _check_crypt(self):
        enc = self._reader.trailer.get("/Encrypt")
        enc = enc.get_object() if enc is not None else {}
        if enc.get("/Filter") != "/Standard" or int(enc.get("/V", 0)) not in (1, 2) or int(enc.get("/R", 0)) not in (2, 3):
            raise PdfLiteError(f"不會解這種加密（Filter={enc.get('/Filter')} V={enc.get('/V')} R={enc.get('/R')}；只會 RC4）")

    def _try(self, pw) -> int:
        try:
            r = self._reader.decrypt(pw)
        except Exception as e:
            raise PdfLiteError(f"解密失敗：{type(e).__name__}") from None
        return {1: 2, 2: 4}.get(int(r), 0)        # MuPDF：2＝使用者密碼、4＝擁有者密碼、0＝不對

    def authenticate(self, password) -> int:
        if not self.is_encrypted:
            return 1
        r = self._try(password or "")
        if r:
            self._unlocked = True
            self.needs_pass = False
        return r

    def _need_open(self):
        if self.is_closed:
            raise ValueError("document closed")
        if not self._unlocked:
            raise ValueError("document closed or encrypted")
        if not self._doc_checked:
            try:
                root = self._reader.trailer["/Root"].get_object()
                has_layers = "/OCProperties" in root
                has_actual = _struct_has_actualtext(root)
            except PdfLiteError:
                raise
            except Exception as e:
                raise PdfLiteError(f"PDF 結構讀不懂：{type(e).__name__}") from None
            if has_layers:
                raise PdfLiteError("有可以開關的圖層（Optional Content），不會處理")
            if has_actual:
                raise PdfLiteError("結構樹裡有 ActualText 標記，不會處理")
            self._doc_checked = True

    @property
    def page_count(self):
        self._need_open()
        try:
            return len(self._reader.pages)
        except Exception as e:
            raise PdfLiteError(f"PDF 結構讀不懂：{type(e).__name__}") from None

    def _page(self, i):
        try:
            return Page(self, i)
        except PdfLiteError:
            raise
        except Exception as e:
            raise PdfLiteError(f"第 {i + 1} 頁的結構讀不懂：{type(e).__name__}") from e

    def __len__(self):
        return self.page_count

    def __getitem__(self, i):
        n = self.page_count
        if i < 0:
            i += n
        if not 0 <= i < n:
            raise IndexError("page not in document")
        return self._page(i)

    def __iter__(self):
        for i in range(self.page_count):
            yield self._page(i)

    def close(self):
        self.is_closed = True

    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.close()


def open(filename=None, stream=None, filetype=None):  # noqa: A001 — 跟 fitz.open 同名
    if stream is None:
        if filename is None:
            raise PdfLiteError("open() 要給檔名或 stream")
        with io.open(filename, "rb") as fh:
            stream = fh.read()
    if filetype not in (None, "pdf"):
        raise PdfLiteError(f"只會讀 PDF，不是 {filetype}")
    return Document(bytes(stream))
