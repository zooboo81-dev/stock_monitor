r"""
元大銀行「綜合對帳單」自動同步（2026-11-28 新增）

第一步　抓信：從 Gmail 把元大銀行每月寄來的「綜合對帳單」PDF 存到 對帳單\綜合對帳單_YYYYMM.pdf
第二步　入帳：parse_yuanta.py 把每一份的「一般基金總覽」（信託買的基金）讀出來、核對加總
第三步　對代號：對帳單上只有銀行自己取的基金簡稱 → match_yuanta.py 用「好幾份對帳單的淨值日＋淨值」去對官方代號
          （基金對投信投顧公會的淨值；透過信託買的 ETF 印的是市價，對證交所收盤價）。
          查官方資料只送「日期」，不送任何持股資訊；查回來的表存在 淨值快取\，同一天不會查第二次。
寫出：
          stock_monitor\data\trades\yuanta_funds.csv    每份對帳單的基金庫存（名稱、單位數、本金、月底市值、對到的代號）
          stock_monitor\data\trades\yuanta_check.json   有哪幾份、各自的基準日、核對有沒有過、哪幾檔對不到代號
          （戰情室「更新本月數字」的「元大 台股」一鍵帶入讀的就是這兩個檔，再乘上 fund_navs.json 的最新淨值）

重點：
  - 對帳單是月底的庫存；月底之後才申購、贖回的，要等下個月的對帳單才會反映。
  - PDF 有上鎖。密碼先看 設定.txt 的「PDF密碼」；留空就用「沿用PDF密碼設定」指到的那個設定檔裡的 PDF密碼。
    程式不會把密碼印出來。
  - 核對沒過的那一份不會寫進庫存檔（寧可缺、不要錯）：版面看不懂、加總對不上、有外幣計價的基金都算沒過。
  - 對不到代號的基金照樣寫進庫存檔（代號留空）：戰情室那一筆會先用對帳單上的月底市值算，並寫出是哪一筆。

用法：
  雙擊「執行同步.bat」                      → 抓信＋入帳＋核對＋對代號
  py -3 -X utf8 sync_yuanta.py --test       → 只列出會抓哪些信，不寫檔、不推播
  py -3 -X utf8 sync_yuanta.py --reparse    → 不連 Gmail，只用已下載的 PDF 重算一次（對代號需要時還是會查官方資料）
  py -3 -X utf8 sync_yuanta.py --dump 對帳單\綜合對帳單_YYYYMM.pdf   → 印出 PDF 解開後的文字（除錯用，會有金額）

排程：由 stock_monitor\local_runner.py（本機準時跑）每天叫（工作代號 yuanta）。
  有新的對帳單入帳 → 推播；抓信失敗、PDF 打不開、核對沒過、官方資料查不到 → 回傳失敗，由本機準時跑推「失敗／已恢復」。
"""
import csv
import email
import email.utils
import hashlib
import imaplib
import json
import os
import re
import socket
import ssl
import sys
import time
import urllib.parse
import urllib.request
from datetime import date, datetime
from email.header import decode_header
from pathlib import Path

# 讀 PDF 用上一層的 pdf_lite.py（純 Python）。不再用 PyMuPDF：它沒簽章的 _mupdf.pyd 一直被 Windows
# 「智慧型應用程式控制」擋，同步早上、下午一直失敗（2026-12-04 改；原因見 pdf_lite.py 開頭）
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import pdf_lite as fitz  # noqa: E402
del sys.path[0]

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(1, str(HERE.parent))
import match_yuanta as mt  # noqa: E402
import parse_yuanta as py_  # noqa: E402

SETTINGS_FILE = HERE / "設定.txt"
LOG_FILE = HERE / "同步紀錄.txt"
SEEN_FILE = HERE / "已下載清單.txt"
PDF_DIR = HERE / "對帳單"
CACHE_DIR = HERE / "淨值快取"
OUT_DIR = HERE.parent / "data" / "trades"
FUNDS_CSV = OUT_DIR / "yuanta_funds.csv"
CHECK_JSON = OUT_DIR / "yuanta_check.json"
SENDER = "bill01u.yuantabank.tw"
SUBJECT_KEY = "綜合對帳單"
DEFAULT_SINCE = "2026-03-01"     # 更早的對帳單是舊版面（這支讀不懂），不抓
CSV_HEADER = ["as_of", "ym", "name", "cur", "units", "cost", "ref_nav", "nav_date", "ref_value", "kind", "codes"]
NOTIFY_TITLE = "元大銀行對帳單"
MATCH_STATEMENTS = 6             # 對代號時最多看最近幾份對帳單
MIN_FUND_TABLE = 1000            # 公會那一天的淨值少於這麼多檔＝還沒公布完（或頁面改版），不拿來對
MIN_STOCK_TABLE = 500
FUND_CUR = {"NTD": "TWD"}        # 對帳單的幣別寫法 → 公會的寫法


# ───────────────────────── 小工具 ─────────────────────────
def log(msg):
    line = f"{datetime.now():%Y-%m-%d %H:%M} {msg}"
    try:
        print(msg)
    except Exception:
        pass
    try:
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass


def read_kv(path):
    s = {}
    if not path or not Path(path).exists():
        return s
    for raw in Path(path).read_text(encoding="utf-8-sig").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        s[k.strip()] = v.strip()
    return s


def load_settings():
    """Gmail 帳密留空 → 順著「沿用Gmail設定」一路找；PDF 密碼留空 → 用「沿用PDF密碼設定」那個檔的。"""
    s = read_kv(SETTINGS_FILE)
    s.setdefault("GMAIL帳號", "")
    s.setdefault("應用程式密碼", "")
    nxt, hops = s.get("沿用Gmail設定", ""), 0
    while (not s["GMAIL帳號"] or not s["應用程式密碼"]) and nxt and hops < 4:
        other = read_kv(nxt)
        s["GMAIL帳號"] = s["GMAIL帳號"] or other.get("GMAIL帳號", "")
        s["應用程式密碼"] = s["應用程式密碼"] or other.get("應用程式密碼", "")
        nxt, hops = other.get("沿用Gmail設定", ""), hops + 1
    s["應用程式密碼"] = s["應用程式密碼"].replace(" ", "")
    pw = s.get("PDF密碼", "").strip()
    if not pw:
        pw = read_kv(s.get("沿用PDF密碼設定", "")).get("PDF密碼", "").strip()
    s["PDF密碼"] = pw
    return s


def decode_str(value):
    if not value:
        return ""
    out = []
    for part, enc in decode_header(value):
        out.append(part.decode(enc or "utf-8", errors="replace") if isinstance(part, bytes) else part)
    return "".join(out)


def pushover(settings, msg):
    if os.environ.get("STOCK_DRY_RUN") == "1":
        log(f"  （試跑，不推播）{msg}")
        return
    path = settings.get("Pushover設定檔", "")
    if not path or not Path(path).exists():
        return
    try:
        cfg = json.loads(Path(path).read_text(encoding="utf-8"))
        if not cfg.get("enabled", True):
            return
        body = urllib.parse.urlencode({
            "token": cfg["api_token"], "user": cfg["user_key"],
            "title": NOTIFY_TITLE, "message": msg, "priority": -1}).encode()
        urllib.request.urlopen("https://api.pushover.net/1/messages.json", body, timeout=15)
    except Exception as e:
        log(f"  Pushover 推播失敗：{type(e).__name__}")


def open_pdf(data, password):
    """打得開回 doc，打不開回 None（密碼原樣、全大寫各試一次）。"""
    doc = fitz.open(stream=data, filetype="pdf")
    if not doc.needs_pass:
        return doc
    for p in dict.fromkeys([password, password.upper()]):
        if p and doc.authenticate(p):
            return doc
    return None


def all_mail_folder(M):
    """找 Gmail『所有郵件』資料夾（名稱會因介面語言不同，用 \\All 旗標找）"""
    typ, folders = M.list()
    for f in folders or []:
        line = f.decode(errors="replace")
        if "\\All" in line:
            m = re.search(r'"([^"]+)"\s*$', line) or re.search(r"(\S+)\s*$", line)
            return '"' + m.group(1) + '"'
    return "INBOX"


def write_atomic(path, text):
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text, encoding="utf-8", newline="\n")
    tmp.replace(path)


# ───────────────────────── 第一步：抓信 ─────────────────────────
def fetch_new(settings, test_mode):
    """回傳 (這次新存的檔名清單, 錯誤訊息清單)。"""
    user, pwd, pdf_pw = settings["GMAIL帳號"], settings["應用程式密碼"], settings["PDF密碼"]
    since = settings.get("起始日期", DEFAULT_SINCE).replace("-", "/")
    seen = set()
    if SEEN_FILE.exists():
        seen = {l.strip() for l in SEEN_FILE.read_text(encoding="utf-8").splitlines() if l.strip()}
    saved, errors = [], []
    M = imaplib.IMAP4_SSL("imap.gmail.com", timeout=60)
    M.login(user, pwd)
    try:
        M.select(all_mail_folder(M), readonly=True)
        # X-GM-RAW 不能放中文，主旨用 Python 再分
        typ, data = M.search(None, "X-GM-RAW", f'"from:{SENDER} after:{since}"')
        ids = data[0].split() if data and data[0] else []
        todo = []
        for mid in ids:
            typ, hd = M.fetch(mid, "(BODY.PEEK[HEADER.FIELDS (SUBJECT DATE MESSAGE-ID)])")
            h = email.message_from_bytes(hd[0][1])
            if SUBJECT_KEY not in decode_str(h.get("Subject")):
                continue
            key = hashlib.sha256((h.get("Message-ID") or h.get("Date") or "").encode()).hexdigest()[:20]
            try:
                sent = email.utils.parsedate_to_datetime(h.get("Date")).date()
            except Exception:
                sent = None
            todo.append((mid, key, sent))
        new = [(mid, key, sent) for mid, key, sent in todo if key not in seen]
        log(f"[Gmail] {since} 起共 {len(todo)} 封綜合對帳單，其中 {len(new)} 封還沒抓過")
        for mid, key, sent in new:
            if test_mode:
                log(f"  （試跑）會抓：{sent} 寄的那一封")
                continue
            typ, full = M.fetch(mid, "(BODY.PEEK[])")
            msg = email.message_from_bytes(full[0][1])
            pdfs = []
            for part in msg.walk():
                payload = part.get_payload(decode=True) if part.get_filename() else None
                if payload and payload[:4] == b"%PDF":
                    pdfs.append(payload)
            if not pdfs:
                errors.append(f"{sent} 寄的信沒有 PDF 附件")
                continue
            ok_all = True
            for data_pdf in pdfs:
                try:
                    doc = open_pdf(data_pdf, pdf_pw)
                    ym = py_.parse_statement(doc)["ym"] if doc is not None else None
                except Exception as e:  # noqa: BLE001  附件壞掉、版面讀到當掉：記成問題，下次再抓
                    errors.append(f"{sent} 寄的 PDF 讀不了（{type(e).__name__}）")
                    ok_all = False
                    continue
                if doc is None:
                    errors.append(f"{sent} 寄的 PDF 打不開（密碼不對？請看 設定.txt 的「PDF密碼」）")
                    ok_all = False
                    continue
                ym = ym or (f"{sent:%Y%m}_寄件日" if sent else "未知")
                PDF_DIR.mkdir(exist_ok=True)
                target = PDF_DIR / f"綜合對帳單_{ym}.pdf"
                n = 2
                while target.exists() and target.read_bytes() != data_pdf:   # 同月份第二份（更正版）不蓋掉舊的
                    target = PDF_DIR / f"綜合對帳單_{ym}_{n}.pdf"
                    n += 1
                if not target.exists():
                    tmp = target.with_suffix(".tmp")
                    tmp.write_bytes(data_pdf)
                    tmp.replace(target)             # 先寫暫存再換名，不會留下寫到一半的 PDF
                    saved.append(target.name)
                    log(f"  存好 {target.name}")
            if ok_all:
                with open(SEEN_FILE, "a", encoding="utf-8") as f:
                    f.write(key + "\n")
    finally:
        try:
            M.logout()
        except Exception:
            pass
    return saved, errors


# ───────────────────────── 第三步：對代號（查官方資料，有快取）─────────────────────────
class Official:
    """官方的淨值表／收盤價表，一天一個檔存在 淨值快取\\。查詢只送日期。"""

    def __init__(self):
        self.sitca = None
        self.session = None
        self.asked_twse = False

    def _cache(self, kind, d):
        return CACHE_DIR / f"{kind}_{d:%Y%m%d}.json"

    def _load(self, kind, d):
        p = self._cache(kind, d)
        if not p.exists():
            return None
        try:
            v = json.loads(p.read_text(encoding="utf-8"))
            return v if isinstance(v, dict) and v else None
        except (OSError, ValueError):
            return None

    def _save(self, kind, d, table):
        CACHE_DIR.mkdir(exist_ok=True)
        write_atomic(self._cache(kind, d), json.dumps(table, ensure_ascii=False))

    # 兩個查表函式都回 (表, 查不到的原因, 要不要當成失敗)：
    #   連不上、頁面改版 → 當成失敗（排程會推播，下次再試）
    #   那一天本來就沒有資料（假日）→ 不當失敗：那一檔就是對不到，天天重試也一樣，不要每天吵
    def fund_table(self, d: date):
        """公會那一天的全市場淨值 → ({代號: {name, price, cur, company}}, 原因, 算不算失敗)"""
        t = self._load("sitca2", d)
        if t is not None:
            return t, "", False
        import fund_nav_snapshot as fn
        self.sitca = self.sitca or fn.Sitca()
        raw, why = self.sitca.day(d)
        if why:
            return None, why, True
        if not raw:
            return None, f"公會 {d:%m/%d} 沒有淨值資料（那天不是營業日）", False
        if len(raw) < MIN_FUND_TABLE:
            # 有資料但少得不正常：不是假日，是還沒公布完或頁面讀漏了 → 算失敗（不存快取，下次再查），不可以當成「那天沒資料」
            return None, f"公會 {d:%m/%d} 的淨值只有 {len(raw)} 檔（平常四千多檔），資料不完整", True
        t = {c: {"name": v["name"], "price": v["nav"], "cur": v["cur"], "company": v.get("company", "")} for c, v in raw.items()}
        self._save("sitca2", d, t)
        return t, "", False

    def stock_table(self, d: date):
        """證交所那一天的全市場收盤價 → ({代號: {name, price}}, 原因, 算不算失敗)"""
        t = self._load("twse", d)
        if t is not None:
            return t, "", False
        import tw_quote_snapshot as tq
        self.session = self.session or tq.make_session()
        if self.asked_twse:
            time.sleep(tq.TWSE_GAP)
        self.asked_twse = True
        try:
            j = self.session.get(tq.TWSE_URL.format(ymd=d.strftime("%Y%m%d")), timeout=30).json()
        except Exception as e:  # noqa: BLE001
            return None, f"{d:%m/%d} 連不上證交所（{type(e).__name__}）", True
        if not isinstance(j, dict):
            return None, f"證交所 {d:%m/%d} 回傳的格式看不懂", True
        if j.get("stat") != "OK":
            return None, f"證交所 {d:%m/%d} 沒有收盤行情（那天不是交易日）", False
        q = tq.parse_twse(j, d)
        if len(q) < MIN_STOCK_TABLE:
            # 證交所說有資料、我們卻只讀出一點點：格式改了 → 算失敗，不可以當成「那天沒資料」
            return None, f"證交所 {d:%m/%d} 的行情只讀出 {len(q)} 檔，格式可能改了", True
        t = {c: {"name": v["name"], "price": v["close"]} for c, v in q.items()}
        self._save("twse", d, t)
        return t, "", False


def build_matches(stmts_ok, official=None):
    """最近幾份（核對有過的）對帳單 → {(名稱, 幣別): {"kind", "codes"}}、問題清單（官方資料連不上）、對不到的名稱。
    只處理「最新那一份裡有的基金」；同一檔在前幾份也出現的話，每一份的淨值都要對得上。
    只在一份對帳單出現過的（剛買的）先不對：一個淨值日的巧合太容易發生，等第二份來再對。"""
    if not stmts_ok or not stmts_ok[-1]["funds"]:
        return {}, [], []
    official = official or Official()
    recent = stmts_ok[-MATCH_STATEMENTS:]
    keys = list(dict.fromkeys((f["name"], f["cur"]) for f in recent[-1]["funds"]))
    obs = {k: {} for k in keys}
    n_statements = {k: 0 for k in keys}            # 這檔基金出現在幾「份」對帳單（同一份裡有好幾筆只算一次）
    conflict = set()
    for st in recent:
        seen_here = set()
        for f in st["funds"]:
            k = (f["name"], f["cur"])
            if k not in obs or f["nav_date"] is None:
                continue
            d = f["nav_date"]
            if d in obs[k] and abs(obs[k][d] - f["ref_nav"]) > mt.PRICE_TOL:
                conflict.add(k)                    # 同一天同一個名字有兩種淨值＝其實是兩檔不同的基金，不猜
            obs[k][d] = f["ref_nav"]
            seen_here.add(k)
        for k in seen_here:
            n_statements[k] += 1
    matches, problems = {}, []
    todo = [k for k in keys if k not in conflict and len(obs[k]) >= mt.MIN_OBSERVATIONS
            and n_statements[k] >= mt.MIN_OBSERVATIONS]

    def tables_for(ks, getter):
        """把這幾檔需要的日子都查回來 → (查到的表, 沒查到的日子)。只有「連不上／頁面改版」才記成問題。"""
        tables, bad = {}, set()
        for d in sorted({d for k in ks for d in obs[k]}):
            t, why, is_failure = getter(d)
            if t is None:
                bad.add(d)
                if is_failure and why not in problems:
                    problems.append(why)
            else:
                tables[d] = t
        return tables, bad

    # 第一條路：一般基金，對公會的淨值
    fund_tables, bad = tables_for(todo, official.fund_table)
    companies = mt.companies_of(fund_tables)
    undecided = set()        # 公會的資料不齊、還不能下結論的：不可以丟去 ETF 那條路（收盤價的鎖比較鬆，會亂對）
    for k in todo:
        if any(d in bad for d in obs[k]):
            undecided.add(k)
            continue
        codes = mt.match(k[0], obs[k], fund_tables, cur=FUND_CUR.get(k[1], k[1]), kind="fund", companies=companies)
        if codes:
            matches[k] = {"kind": "fund", "codes": codes}
    # 第二條路：透過信託買的 ETF（對帳單印市價）。只收「公會資料齊全、確定對不到」而且是台幣計價的。
    # 價格用證交所的收盤價；候選只收「公會那一天的表裡也有」的代號（＝真的是 ETF，不是一般股票），名字用公會的正式名稱比。
    rest = [k for k in todo if k not in matches and k not in undecided and k[1] in FUND_CUR]
    if rest:
        px_tables, bad = tables_for(rest, official.stock_table)
        merged = {}
        for d, px in px_tables.items():
            ft = fund_tables.get(d) or {}
            merged[d] = {c: {"name": ft[c].get("name", ""), "company": ft[c].get("company", ""), "price": v.get("price")}
                         for c, v in px.items() if c in ft}
        for k in rest:
            if any(d in bad for d in obs[k]):
                continue
            codes = mt.match(k[0], obs[k], merged, kind="etf", companies=companies)
            if codes:
                matches[k] = {"kind": "etf", "codes": codes}
    unmatched = [k[0] for k in keys if k not in matches]
    return matches, problems, unmatched


# ───────────────────────── 第二步：入帳 ─────────────────────────
def _csv_data_rows(path) -> int:
    """明細檔目前有幾列資料（不含表頭）；檔案不在或讀不了算 0。"""
    try:
        with open(path, encoding="utf-8", newline="") as f:
            return max(0, sum(1 for _ in csv.reader(f)) - 1)
    except OSError:
        return 0


def mark_failed(reason: str) -> None:
    """程式中途出錯時用：把結果檔標成有問題（原本的對帳單清單留著），戰情室和健康度才不會以為一切正常。"""
    try:
        info = json.loads(CHECK_JSON.read_text(encoding="utf-8")) if CHECK_JSON.exists() else {}
        if not isinstance(info, dict):
            info = {}
        info.setdefault("statements", [])
        info["ok"] = False
        info["checked_at"] = datetime.now().isoformat(timespec="seconds")
        info["problems"] = [reason]
        OUT_DIR.mkdir(parents=True, exist_ok=True)
        write_atomic(CHECK_JSON, json.dumps(info, ensure_ascii=False, indent=1))
    except Exception:  # noqa: BLE001
        pass


def _file_order(path):
    """綜合對帳單_YYYYMM.pdf、_YYYYMM_2.pdf、_YYYYMM_10.pdf → 照月份、再照後面的數字排。"""
    m = re.search(r"_([0-9]{6})(?:_([0-9]+))?[.]pdf$", path.name)
    return (m.group(1), int(m.group(2) or 1)) if m else (path.name, 0)


def rebuild(settings, write=True, fetch_errors=(), official=None):
    """用已下載的全部 PDF 重算。回傳 (statements, problems, warnings)。statements＝[{ym, as_of, funds, ok, file}]（舊→新）。
    fetch_errors：這次抓信遇到的問題，一起寫進結果檔（戰情室的燈號才看得到）。"""
    pdf_pw = settings.get("PDF密碼", "")
    by_ym, problems = {}, []
    paths = sorted(PDF_DIR.glob("綜合對帳單_*.pdf"), key=_file_order) if PDF_DIR.exists() else []
    for path in paths:
        try:
            doc = open_pdf(path.read_bytes(), pdf_pw)
            if doc is None:
                problems.append(f"{path.name} 打不開（密碼不對？）")
                continue
            st = py_.parse_statement(doc)
        except Exception as e:  # noqa: BLE001  壞掉的 PDF、讀不懂的版面：記成問題，其他份照樣處理（不可以整支當掉）
            problems.append(f"{path.name} 讀不了（{type(e).__name__}）")
            continue
        bad = [k for k, v in st["checks"].items() if not v]
        if bad:
            problems.append(f"{path.name} 核對沒過：{'、'.join(bad)}")
        if st["ym"]:
            st["file"], st["ok"] = path.name, not bad
            by_ym.setdefault(st["ym"], []).append(st)
    for ym, items in by_ym.items():
        st = items[-1]                    # 同月份有 _2 時先拿檔名排在後面的那一份
        sigs = {(len(s["funds"]), s["total_cost"], s["total_value"], s["ok"]) for s in items}
        if len(sigs) > 1:
            # 同一個月有兩份內容不一樣的（更正版？兩個帳戶各一份？同一封信兩個附件？）：我們分不出該用哪一份，
            # 自己挑一份可能讓另一份的基金整份消失 → 那個月先不採用，列成問題
            problems.append(f"{ym[:4]} 年 {int(ym[4:])} 月有 {len(items)} 份內容不一樣的對帳單，分不出該用哪一份：這個月先不採用")
            st["ok"] = False
        by_ym[ym] = st
    stmts = sorted(by_ym.values(), key=lambda s: s["as_of"])
    # 上一份還有基金、這一份卻讀成「沒有基金」：可能是真的全部贖回，也可能是銀行改了版面被我們誤判。
    # 分不出來 → 先不採用、列成問題；真的全部贖回的話，在 設定.txt 加一行「確認沒有基金的月份=YYYYMM」（多個用逗號隔開）
    confirmed_empty = {x.strip() for x in str(settings.get("確認沒有基金的月份", "")).replace("，", ",").split(",") if x.strip()}
    had_funds = _csv_data_rows(FUNDS_CSV) > 0
    for st in stmts:
        if not st["ok"]:
            continue
        if st["funds"]:
            had_funds = True
        elif had_funds and st["ym"] not in confirmed_empty:
            problems.append(f"{st['ym'][:4]} 年 {int(st['ym'][4:])} 月的對帳單讀成「沒有基金」，但之前是有的：真的全部贖回了嗎？"
                            f"是的話請在 設定.txt 加一行「確認沒有基金的月份={st['ym']}」；確認前這一份不採用")
            st["ok"] = False
    for st in stmts:
        log(f"  {st['ym']}：基金 {len(st['funds'])} 筆（基準日 {st['as_of']}），核對{'全過' if st['ok'] else '沒過'}")
    good = [s for s in stmts if s["ok"]]
    # 上一次有資料、這次卻一份可用的都沒有（PDF 全部打不開、資料夾被搬走…）→ 明細檔保留上一次的，不可以清成空的
    keep_old = not good and _csv_data_rows(FUNDS_CSV) > 0
    if keep_old:
        problems.append("這次沒有任何一份對帳單讀得出來（PDF 打不開，或「對帳單」資料夾是空的）：基金明細檔保留上一次的")
    matches, match_problems, unmatched = build_matches(good, official)
    problems += ["對代號：" + p for p in match_problems]
    warnings = []
    if good and good[-1]["funds"]:
        n_keys = len({(f["name"], f["cur"]) for f in good[-1]["funds"]})
        log(f"  對代號：最新一份有 {n_keys} 檔基金，對到 {n_keys - len(unmatched)} 檔")
        if unmatched and not match_problems:
            # 基金名稱只寫進結果檔（unmatched），不寫進這一行：紀錄的最後幾行在排程失敗時會被帶進推播
            warnings.append(f"{len(unmatched)} 檔基金還對不到官方代號（剛買的基金要等第二份對帳單才對得到；那幾筆先用對帳單上的月底市值算）")
    if write:
        OUT_DIR.mkdir(parents=True, exist_ok=True)
        if not keep_old:
            tmp = FUNDS_CSV.with_suffix(".tmp")
            with open(tmp, "w", encoding="utf-8", newline="") as f:
                w = csv.writer(f, lineterminator="\n")
                w.writerow(CSV_HEADER)
                for st in good:                          # 核對沒過的那一份不寫（寧可缺，不要錯）
                    for fd in st["funds"]:
                        m = matches.get((fd["name"], fd["cur"])) or {}
                        w.writerow([st["as_of"].isoformat(), st["ym"], fd["name"], fd["cur"], fd["units"],
                                    int(round(fd["cost"])), fd["ref_nav"], fd["nav_date"].isoformat(),
                                    int(round(fd["ref_value"])), m.get("kind", ""), "|".join(m.get("codes", []))])
            tmp.replace(FUNDS_CSV)
        info = {
            "_說明": "元大銀行綜合對帳單同步結果（sync_yuanta.py 寫的，戰情室只讀）。每月一份，月初寄上個月底的。",
            "ok": not problems and not fetch_errors,
            "checked_at": datetime.now().isoformat(timespec="seconds"),
            "statements": [{"ym": s["ym"], "as_of": s["as_of"].isoformat(), "n": len(s["funds"]), "ok": s["ok"]} for s in stmts],
            "latest_ym": good[-1]["ym"] if good else None,
            "latest_as_of": good[-1]["as_of"].isoformat() if good else None,
            "unmatched": unmatched,
            "warnings": warnings,
            "problems": list(problems) + ["抓信：" + str(e) for e in fetch_errors],
        }
        write_atomic(CHECK_JSON, json.dumps(info, ensure_ascii=False, indent=1))
    return stmts, problems, warnings


# ───────────────────────── 主流程 ─────────────────────────
def main():
    argv = sys.argv[1:]
    s = load_settings()
    if "--dump" in argv:
        doc = open_pdf(Path(argv[argv.index("--dump") + 1]).read_bytes(), s["PDF密碼"])
        if doc is None:
            print("打不開（密碼不對？）")
            return 1
        print("\f".join(p.get_text("text") for p in doc))
        return 0
    test_mode = "--test" in argv
    if not s["PDF密碼"]:
        log("❌ 找不到 PDF 密碼：設定.txt 的「PDF密碼」是空的，「沿用PDF密碼設定」指的檔裡也沒有。")
        return 1
    errors, saved = [], []
    if "--reparse" not in argv:
        if not s["GMAIL帳號"] or not s["應用程式密碼"]:
            log("❌ 設定.txt 還沒填 Gmail 帳號或應用程式密碼（也找不到可沿用的設定）")
            return 1
        try:
            saved, errors = fetch_new(s, test_mode)
        except imaplib.IMAP4.error as e:
            log(f"❌ Gmail 登入或讀信失敗：{type(e).__name__}")
            return 1
        except (TimeoutError, ConnectionError, ssl.SSLError, socket.gaierror) as e:
            log(f"❌ 連不上 Gmail：{type(e).__name__}")
            return 1
        except OSError as e:                         # 例如對帳單資料夾寫不進去
            log(f"❌ 存檔失敗（{type(e).__name__}）：請看 yuanta_sync 資料夾能不能寫入")
            return 1
    if test_mode:
        log("（試跑：沒有寫任何檔）")
        return 0
    stmts, problems, warnings = rebuild(s, fetch_errors=errors)
    for p in errors + problems:
        log(f"⚠ {p}")
    for w in warnings:
        log(f"ℹ {w}")
    # 只講「這次新存、而且核對有過」的那幾份；核對沒過的不說已入帳（那種會回傳失敗，由排程另外推播）
    new_ok = [x for x in stmts if x["ok"] and x.get("file") in saved]
    if new_ok:
        last = new_ok[-1]
        head = f"{last['ym'][:4]} 年 {int(last['ym'][4:])} 月的對帳單已入帳（基金 {len(last['funds'])} 筆）。"
        if errors or problems:
            tail = "不過這次同步還有問題沒解決，戰情室的元大那格先照 App 填。"
        elif warnings:
            tail = "其中有基金還對不到官方代號（那幾筆先用月底市值算），戰情室的元大那格帶入前看一下說明。"
        else:
            tail = "戰情室「更新本月數字」的元大那格可以按帶入。"
        pushover(s, head + tail)
    log(f"完成：新存 {len(saved)} 份；目前共 {len(stmts)} 份對帳單" + ("" if not (errors or problems) else f"；有 {len(errors) + len(problems)} 個問題"))
    return 1 if (errors or problems) else 0


if __name__ == "__main__":
    try:
        _code = main()
    except Exception as _e:  # noqa: BLE001  沒料到的錯：留紀錄、把結果檔標成有問題、回傳失敗（排程會推播）
        log(f"❌ 同步程式出錯（{type(_e).__name__}）")
        mark_failed(f"同步程式出錯（{type(_e).__name__}），結果可能不是最新的")
        _code = 1
    sys.exit(_code)
