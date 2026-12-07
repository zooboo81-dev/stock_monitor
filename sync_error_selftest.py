# -*- coding: utf-8 -*-
r"""
對帳單同步「遇到看不懂的 PDF」的自我檢查 — 改了 sinopac_sync\sync_sinopac.py 的 fetch_new／rebuild、
cathay_sync\sync_cathay.py 的 check_password、或 pdf_lite.py 之後跑這支。

  py -3 -X utf8 sync_error_selftest.py        （約 10 秒；不連 Gmail、不寫任何正式檔，只印數量和對／錯）

檢查什麼：pdf_lite 對看不懂的 PDF 會丟錯（故意的）。同步程式要接得住：
  永豐：不整支當掉；那一份列成問題、那個月標成「用不了」、結果檔標成有問題；其他月份和明細檔不變。
  國泰：「密碼打不開」和「PDF 看不懂」要分開回報（不然會叫人去改沒錯的密碼）。
做法：輸出路徑全部換到暫存資料夾，用現場做的假 PDF（不含任何真資料）；結尾比對正式檔沒被碰。
這台電腦以外（沒有設定檔、沒有對帳單）會自動跳過。
"""
from __future__ import annotations

import hashlib
import io
import json
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))
import pdf_lite  # noqa: E402
import pdf_lite_selftest as T  # noqa: E402  只借它做假 PDF 的工具

fails = []


def check(ok, msg):
    print(("PASS  " if ok else "FAIL  ") + msg)
    if not ok:
        fails.append(msg)


def digest(p):
    return hashlib.sha256(p.read_bytes()).hexdigest() if p.exists() else None


def encrypt(data, user):
    w = pdf_lite.pypdf.PdfWriter(clone_from=pdf_lite.pypdf.PdfReader(io.BytesIO(data)))
    w.encrypt(user_password=user, owner_password="selftest-owner", algorithm="RC4-128")
    buf = io.BytesIO()
    w.write(buf)
    return buf.getvalue()


ROTATED = T.make_pdf(page_extra=b"/Rotate 90 ")        # 打得開，但一讀字就丟 PdfLiteError
_ZEROS = b"<" + b"00" * 32 + b">"
AES = T.make_pdf(trailer_extra=b"/Encrypt 13 0 R /ID [<00112233445566778899AABBCCDDEEFF> <00112233445566778899AABBCCDDEEFF>]",
                 extra_objs={13: b"<< /Filter /Standard /V 4 /R 4 /Length 128 /P -1028 "
                                 b"/CF << /StdCF << /CFM /AESV2 /AuthEvent /DocOpen /Length 16 >> >> "
                                 b"/StmF /StdCF /StrF /StdCF /O " + _ZEROS + b" /U " + _ZEROS + b" >>"})


def test_sinopac():
    print("── 永豐：重算（rebuild）──")
    folder = ROOT / "sinopac_sync"
    if not (folder / "設定.txt").exists() or not any((folder / "月對帳單").glob("*.pdf")):
        print("（這裡沒有永豐的設定檔或對帳單，跳過）")
        return
    sys.path.insert(0, str(folder))
    import sync_sinopac as SS
    check(SS.fitz is pdf_lite, "永豐同步用的是 pdf_lite")
    real_out = [SS.HOLDINGS_CSV, SS.CHECK_JSON]
    before = [digest(p) for p in real_out]
    s = SS.load_settings()
    tmp = Path(tempfile.mkdtemp(prefix="sinopac_selftest_"))
    try:
        pdf_dir = tmp / "月對帳單"
        shutil.copytree(SS.PDF_DIR, pdf_dir)
        SS.PDF_DIR, SS.OUT_DIR = pdf_dir, tmp / "out"
        SS.HOLDINGS_CSV, SS.CHECK_JSON = tmp / "out" / "h.csv", tmp / "out" / "c.json"
        SS.log = lambda *a, **k: None                   # 不寫正式的同步紀錄
        stmts, problems = SS.rebuild(s)
        info0 = json.loads(SS.CHECK_JSON.read_text(encoding="utf-8"))
        csv0 = SS.HOLDINGS_CSV.read_bytes()
        real_info = json.loads(real_out[1].read_text(encoding="utf-8")) if real_out[1].exists() else None
        if real_info is not None and real_info.get("ok") and real_out[0].exists():
            check(not problems and info0["ok"] and info0["statements"] == real_info["statements"]
                  and csv0 == real_out[0].read_bytes(), "正常情況：重算的結果檔和明細跟正式的一模一樣")
        else:
            check(True, "正常情況：重算得出來（正式的結果檔目前有問題或不存在，不比對）")
        (pdf_dir / "證券月對帳單_209901.pdf").write_bytes(ROTATED)
        (pdf_dir / "證券月對帳單_209913.pdf").write_bytes(ROTATED)        # 檔名的月份不合理：只記問題、不列月份
        stmts, problems = SS.rebuild(s)
        info1 = json.loads(SS.CHECK_JSON.read_text(encoding="utf-8"))
        last = info1["statements"][-1]
        check(len(problems) == len(info0["problems"]) + 2 and sum("讀不懂" in p and "旋轉" in p for p in problems) == 2,
              "多兩份看不懂的：不當掉，各列成 1 個問題、寫明原因")
        check(info1["ok"] is False and last["ym"] == "209901" and last["ok"] is False and last["n"] == 0
              and info1["latest_ym"] == info0["latest_ym"] and info1["statements"][:-1] == info0["statements"],
              "結果檔：整體標成有問題、那個月列成「用不了」、其他月份不變")
        check(SS.HOLDINGS_CSV.read_bytes() == csv0, "明細檔：看不懂的那份不寫進去，其他照舊")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    check([digest(p) for p in real_out] == before, "正式的結果檔、明細檔沒被碰")


def test_cathay():
    print("── 國泰：試開每一份（check_password）──")
    folder = ROOT / "cathay_sync"
    if not (folder / "設定.txt").exists():
        print("（這裡沒有國泰的設定檔，跳過）")
        return
    sys.path.insert(0, str(folder))
    import sync_cathay as SC
    check(SC.fitz is pdf_lite, "國泰同步用的是 pdf_lite")
    total = len(SC.pdf_files())
    if total:
        ok, bad, unread = SC.check_password(SC.load_settings().get("PDF密碼", ""))
        check(ok == total and not bad and not unread, "已下載的對帳單：都開得了、沒有密碼錯、沒有看不懂")
    tmp = Path(tempfile.mkdtemp(prefix="cathay_selftest_"))
    try:
        (tmp / "aes.pdf").write_bytes(AES)
        (tmp / "locked.pdf").write_bytes(encrypt(T.make_pdf(), "selftest-user"))
        (tmp / "plain.pdf").write_bytes(T.make_pdf())
        SC.pdf_files = lambda: [("trade", tmp / "aes.pdf"), ("trade", tmp / "locked.pdf"), ("trade", tmp / "plain.pdf")]
        ok, bad, unread = SC.check_password("wrong-password")
        check(ok == 1 and bad == ["locked.pdf"] and len(unread) == 1 and unread[0].startswith("aes.pdf") and "加密" in unread[0],
              "密碼錯的歸「密碼打不開」、看不懂的加密另外歸「讀不懂」並寫明原因")
        ok, bad, unread = SC.check_password("selftest-user")
        check(ok == 2 and not bad and len(unread) == 1, "密碼對了：只剩看不懂的那一份")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def main() -> int:
    for name, fn in (("永豐", test_sinopac), ("國泰", test_cathay)):
        try:
            fn()
        except Exception as e:
            check(False, f"{name}這段整個當掉：{type(e).__name__}: {e}")
    print(f"結果：{'全過' if not fails else str(len(fails)) + ' 項沒過'}")
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
