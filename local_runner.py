"""本機準時跑 — 讓這台 24 小時開著的電腦準時跑台股排程，不再靠 GitHub 的雲端定時器

為什麼要有這支（2026-11-24 查證）：
  GitHub 雲端排程（schedule）是「盡量準時」，實際上晚 7～12 小時才跑：
  - 晚上 22:20 的融資維持率／抄底計分卡，隔天早上 6～10 點才出來
  - 盤中每 5 分鐘的警示，一天只跑 2 次、而且都在收盤後（10/30 起等於沒作用）
  - 08:50 的晨間摘要下午才跑
  所以改成：Windows 工作排程器每 5 分鐘叫一次 `local_runner.py tick`，
  tick 看現在幾點、哪些工作到期 → 先跟 GitHub 同步 → 跑 → 把結果 commit＋push。
  雲端那幾個排程的定時觸發已關掉（只留手動 Run workflow），
  這台電腦是那些狀態檔的唯一寫入者（避免兩邊搶寫）。

用法：
  pythonw local_runner.py tick              # 排程用：到期的才跑（每 5 分鐘叫一次）
  python  local_runner.py run margin_fear   # 立刻跑一個工作（含同步＋推上 GitHub）
  python  local_runner.py run intraday --no-git   # 只跑、不碰 git
  python  local_runner.py sync              # 只跟 GitHub 同步
  python  local_runner.py status            # 每個工作上次什麼時候跑、成功沒、下次幾點
  python  local_runner.py selftest          # 在沙盒把每個工作試跑一遍（不推到手機），事先抓會當掉的

失敗與恢復（2026-11-24 起）：
  工作失敗 → 推「⚠️ 台股排程失敗」；之後重跑成功 → 記一筆「✅ 已恢復」。
  2026-12-18 起「✅ 已恢復」只寫進 local_runner.log、不推到手機（推播減量，老闆拍板；見 LOG_ONLY_TITLES）。
  同一項一天最多推 3 次失敗（時好時壞也不會一直吵；被 Windows 擋下、之後變成程式自己的錯時補推的「更正」不算在內）。
  被 Windows「智慧型應用程式控制」擋下（2026-12-04 起）：一開跑就被擋的那一輪不算失敗，5 分鐘後（下一輪）再試，
  最多試 1 小時（也不超過補跑時限，盤前的工作最晚試到 09:00）；期限到了還被擋才算一次失敗，
  推播寫明是 Windows 擋的（細節見 SAC_MARKS 那段）。
  每天 07:00、20:00 還會跑「排程試跑」（job_selftest.py）：程式、持股、設定有改過（或滿 7 天）就在沙盒
  ＋怪資料把每一項跑一遍，到時候會當掉的先推「🧪」提醒；什麼都沒改的話幾秒就跳過。

設定：data/local_schedule.json（記事本可改：每個工作的開關與時間）
紀錄：data/local_runner.log；狀態：data/local_runner_state.json（都不上 GitHub）
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import time as _time
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from pathlib import Path

# pythonw 排程沒有 stdout/stderr
for _s in ("stdout", "stderr"):
    if getattr(sys, _s) is None:
        setattr(sys, _s, open(os.devnull, "w", encoding="utf-8"))
for _s in ("stdout", "stderr"):
    try:
        getattr(sys, _s).reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

ROOT = Path(__file__).resolve().parent
os.chdir(ROOT)
DATA = ROOT / "data"
DATA.mkdir(exist_ok=True)
CONFIG_FILE = DATA / "local_schedule.json"
STATE_FILE = DATA / "local_runner_state.json"
LOG_FILE = DATA / "local_runner.log"
LOCK_FILE = DATA / "local_runner.lock"
HOLIDAY_FILE = DATA / "twse_holidays.json"

RUNNER_NAME = "本機準時跑"
RUNNER_EMAIL = "local-runner@stock-monitor.local"
SYNC_EVERY_MIN = 10          # 沒有工作要跑時，多久跟 GitHub 同步一次
NO_WINDOW = 0x08000000 if os.name == "nt" else 0   # 子程序不要跳黑窗

# 證交所休市日 API 只給「當年度」一張表，115 年的已經被換成 116 年 → 這裡補 115 年剩下的
SEED_CLOSED = {"2026-12-25"}


# ---------------------------------------------------------------- 工作清單
@dataclass
class Job:
    key: str
    label: str
    cmds: list                       # [[程式, 參數...], ...] 依序跑
    commit: list                     # 跑完要 commit＋push 的檔
    msg: str                         # commit 訊息
    times: list = field(default_factory=list)   # 每天這些時刻（"HH:MM"）
    every_min: int = 0               # >0：window 區間內每 N 分鐘跑一次
    window: tuple | None = None      # ("09:00", "13:35")
    catchup_min: int = 120           # 錯過時刻多久內還補跑（電腦剛好重開機時用）
    trading_day_only: bool = True    # 只在交易日跑（週末、休市日跳過）
    month_day: int = 0               # >0：每月這一天才跑
    timeout: int = 600               # 單一程式最多跑幾秒
    optional: tuple = ()             # 這幾個（第幾個指令）失敗不算整個工作失敗
    alert_after: int = 1             # 連續失敗幾次才推播
    max_attempts: int = 2            # 同一時刻最多試幾次
    expect: tuple | None = None      # (檔, 欄位, 最晚時刻)：過了這時刻欄位還不是今天 → 推播
    enabled: bool = True
    alert_title: str = ""            # 失敗推播的標題（空白＝「⚠️ 台股排程失敗：{label}」）
    alert_body: str = ""             # 失敗推播的開頭說明（空白＝「這台電腦跑「…」失敗」）
    alert_silent: bool = False       # 失敗／恢復推播不響（只進通知列表）
    selftest: bool = True            # False＝排程試跑（job_selftest）不跑這項（要連信箱、吃個資檔的工作）
    sac_retry: bool = True           # 被 Windows 智慧型應用程式控制擋下 → 不算失敗、下一輪再試（見 SAC_MARKS 那段）


_INTRADAY_FILES = ["data/intraday_state.json", "data/trailing_state.json"]
_MARGIN_FILES = ["data/margin_fear_history.json", "data/margin_fear_state.json",
                 "data/bottom_daily.json", "data/bottom_scorecard.json"]
_MARGIN_CMDS = [["margin_fear_gauge.py"], ["bottom_scorecard.py"]]

DEFAULT_JOBS = [
    Job("intraday", "盤中警示（每 5 分鐘）", [["intraday_alert.py"]], _INTRADAY_FILES,
        "chore: intraday alert", every_min=5, window=("09:00", "13:35"),
        timeout=240, alert_after=3),
    Job("intraday_close", "收盤後補檢查", [["intraday_alert.py", "--force"]], _INTRADAY_FILES,
        "chore: intraday alert", times=["14:30"], catchup_min=90, timeout=240),
    Job("morning_briefing", "晨間摘要", [["morning_briefing.py"]], [],
        "chore: morning briefing", times=["08:50"], catchup_min=90),
    Job("expiration_check", "持股到期檢查（T+10）", [["holding_expiration_check.py"]],
        ["data/expiration_checks.json"], "chore: T+10 expiration check",
        times=["09:00"], catchup_min=240),
    Job("taiex_ma", "大盤均線＋空頭加碼", [["taiex_ma_tracker.py"]], ["data/taiex_ma_state.json"],
        "chore: update TAIEX MA state", times=["14:10", "15:10"], catchup_min=480,
        expect=("data/taiex_ma_state.json", "date", "15:45")),
    Job("watchlist", "觀察名單", [["watchlist_check.py"]], [],
        "chore: watchlist check", times=["14:40"], catchup_min=300),
    Job("recs", "推薦快照", [["recs_snapshot.py"]],
        ["data/recs_history.jsonl", "data/recs_last_run.json"],
        "chore: update recs snapshot", times=["17:30"], catchup_min=360, timeout=1800),
    # 16:40 先更新當天的期貨／選擇權／外資／跌停（下午就公布了），
    # 21:35 起每半小時試一次融資（證交所約 21:30 公布，已處理過的日期程式自己會跳過）
    Job("margin_fear", "融資維持率＋恐慌指數＋抄底計分卡", _MARGIN_CMDS, _MARGIN_FILES,
        "chore: update margin & fear gauge",
        times=["16:40", "21:35", "22:05", "22:35", "23:30"], catchup_min=120,
        optional=(1,), alert_after=2,
        expect=("data/margin_fear_state.json", "last_date", "23:50")),
    # 前一晚證交所延後公布的話，隔天早上補一次（週末也跑：週五的資料週六早上補）
    Job("margin_fear_am", "融資／計分卡（早上補跑）", _MARGIN_CMDS, _MARGIN_FILES,
        "chore: update margin & fear gauge", times=["07:30"], catchup_min=60,
        trading_day_only=False, optional=(1,), alert_after=2),
    Job("allocation", "月度配置檢查（每月 1 號）", [["allocation_check.py"]], [],
        "chore: monthly allocation check", times=["08:50"], catchup_min=600,
        trading_day_only=False, month_day=1),
    # 事先試跑（2026-11-24 起，起因：晨間摘要遇到成本 0 的預留列當掉）：程式、持股、設定改過（或滿 7 天）
    # 就在沙盒＋怪資料把上面每一項跑一遍，「到時候會當掉」的先推播；什麼都沒改的話幾秒就跳過。
    # 07:00 在早上的工作（07:30 融資補跑、08:50 晨間摘要、09:00 開盤）之前；20:00 給白天改過的程式。
    Job("selftest", "排程試跑（事先抓會當掉的程式）", [["job_selftest.py", "--canary"]], [],
        "chore: selftest", times=["07:00", "20:00"], catchup_min=30, trading_day_only=False,
        timeout=2400, alert_after=2, alert_silent=True,
        sac_retry=False,             # 它是替別的工作試跑：輸出裡的「被擋」是別項的，不是它自己的
        alert_title="🧪 台股排程試跑：有工作到時候會失敗",
        alert_body="還沒真的出事——是排程時間之前先在沙盒試跑抓到的。把這則訊息給 Claude 看就能修。"),
    # 國泰美股（複委託）對帳單：Gmail → PDF → 入帳 CSV＋核對（cathay_sync\，資料都不進版控，所以 commit 清單是空的）。
    # 時間照實際寄達時間排（2026-11 量 65 封）：買賣報告書成交隔天 13:04～18:06 寄到（中位 13:31、九成 15:04 前），
    # 月對帳單每月 5～10 號、整天都可能寄。週末也跑（週五成交的報告書週六寄）。
    # 不進排程試跑：它要連信箱、讀上鎖的 PDF，而且 cathay_sync 整個資料夾不複製進沙盒。
    Job("cathay_us", "國泰美股對帳單同步", [["cathay_sync/sync_cathay.py"]], [],
        "chore: cathay us statement", times=["14:20", "18:30", "22:50"], catchup_min=180,
        trading_day_only=False, alert_after=2, selftest=False,
        alert_title="⚠️ 國泰美股對帳單同步失敗",
        alert_body="國泰美股對帳單這次沒同步成功（信箱連不上、PDF 打不開，或核對沒過）。"
                   "戰情室先顯示上次的資料。把這則訊息給 Claude 看就能查。"),
    # 美股收盤價快照（2026-11-24）：戰情室「🗽 美股對帳單」拿最近一個美股收盤日的價格算市值、未實現（戰情室自己不連網抓價）。
    # 美股 16:00 收盤＝台灣早上 5 點（夏令 4 點）→ 06:30 抓；15:00 再跑一次：補抓早上沒成功的、補上中午國泰同步新入帳的代號。
    # 已是最新（這個收盤日抓過、持股都有價）就不連網、幾秒結束，所以週日、週一跑到也沒關係。
    # 輸出在 data/trades（不進版控）→ commit 清單是空的；沙盒裡沒有交易檔，排程試跑時會直接正常結束。
    Job("us_quotes", "美股收盤價快照", [["us_quote_snapshot.py"]], [],
        "chore: us quotes", times=["06:30", "15:00"], catchup_min=180,
        trading_day_only=False, alert_after=2, alert_silent=True,
        alert_title="⚠️ 美股收盤價沒抓到",
        alert_body="美股收盤價快照這次沒更新成功（Yahoo 連不上，或交易檔讀不懂）。"
                   "戰情室「美股對帳單」先顯示上次的價格（有標日期）。把這則訊息給 Claude 看就能查。"),
    # 台股收盤價快照（2026-11-28）：戰情室「更新本月數字」的「台新 台股」一鍵帶入（台新交割明細推算的持股 × 官方收盤價）。
    # 證交所約 14:00～14:30 公布、櫃買中心晚一點 → 14:40 抓；16:10、19:30 補抓上櫃還沒更新的（兩邊都是今天的就不連網、幾秒結束）。
    # 存的是全市場公開行情、不讀持股檔；輸出在 data/trades（不進版控）→ commit 清單是空的。
    Job("tw_quotes", "台股收盤價快照", [["tw_quote_snapshot.py"]], [],
        "chore: tw quotes", times=["14:40", "16:10", "19:30"], catchup_min=180,
        trading_day_only=True, alert_after=2, alert_silent=True,
        alert_title="⚠️ 台股收盤價沒抓到",
        alert_body="台股收盤價快照這次沒更新成功（證交所連不上，或行情格式改了）。"
                   "戰情室「更新本月數字」的台新帶入先用上次的收盤價（有標日期）。把這則訊息給 Claude 看就能查。"),
    # 永豐金證券月對帳單同步（2026-11-28）：戰情室「更新本月數字」的「永豐 台股」一鍵帶入＝月底庫存 × 台股收盤價。
    # 永豐只有「當月有成交」才寄月對帳單，每月 4～7 號寄上個月的；沒有新信時只連一下信箱、幾秒結束。
    # 不進排程試跑：它要連信箱、讀上鎖的 PDF，而且 sinopac_sync 整個資料夾不複製進沙盒（比照 cathay_us）。
    # 時間刻意避開盤中（09:00～13:35 盤中警示每 5 分鐘一次、工作是一個接一個跑）：開盤前 08:20、晚上 21:10；補跑只給 30 分鐘。
    Job("sinopac", "永豐月對帳單同步", [["sinopac_sync/sync_sinopac.py"]], [],
        "chore: sinopac statement", times=["08:20", "21:10"], catchup_min=30,
        trading_day_only=False, alert_after=2, selftest=False,
        alert_title="⚠️ 永豐月對帳單同步失敗",
        alert_body="永豐月對帳單這次沒同步成功（信箱連不上、PDF 打不開，或核對沒過）。"
                   "戰情室「更新本月數字」的永豐帶入先用上次的庫存。把這則訊息給 Claude 看就能查。"),
    # 銀行綜合對帳單同步（2026-11-28）：戰情室「更新本月數字」的基金一鍵帶入＝對帳單上的基金單位數 × 最新官方淨值。
    # 每月一份（月初寄上個月底的）；沒有新信時只連一下信箱、幾秒結束。新的一份進來時會多查幾天官方淨值來對基金代號（只送日期）。
    # 不進排程試跑：它要連信箱、讀上鎖的 PDF，而且 yuanta_sync 整個資料夾不複製進沙盒（比照 sinopac）。時間一樣避開盤中。
    Job("yuanta", "銀行綜合對帳單同步", [["yuanta_sync/sync_yuanta.py"]], [],
        "chore: bank statement", times=["08:25", "21:15"], catchup_min=30,
        trading_day_only=False, alert_after=2, selftest=False,
        alert_title="⚠️ 銀行綜合對帳單同步失敗",
        alert_body="銀行綜合對帳單這次沒同步成功（信箱連不上、PDF 打不開、核對沒過，或官方淨值查不到）。"
                   "戰情室「更新本月數字」的基金帶入先用上次的庫存。把這則訊息給 Claude 看就能查。"),
    # 基金淨值快照（2026-11-28）：全市場基金的官方淨值（投信投顧公會公開資料），給上面那個基金帶入乘單位數用。
    # 各家投信公布的時間不一樣、海外型晚一兩天 → 每次往回看四個有資料的日子，每檔各自留最新的；早晚各抓一次（07:40、21:40）。
    # 2027-01-02 起多排 13:50、18:50、23:00 補抓：公會網站有時一壞就超過 5 分鐘，07:40 的 2 次會一起撲空、要等到晚上；
    # --if-needed＝前面已經完整抓到就不連網、直接結束。補抓也避開盤中。
    # 存的是全市場公開資料、不讀持股檔；輸出在 data/trades（不進版控）→ commit 清單是空的。排程試跑時只查一天。
    # 補跑只給 60 分鐘、最多跑 5 分鐘：公會網站很慢的時候不要拖到盤中（工作是一個接一個跑，會卡住盤中警示）。
    Job("fund_navs", "基金淨值快照", [["fund_nav_snapshot.py", "--if-needed"]], [],
        "chore: fund navs", times=["07:40", "13:50", "18:50", "21:40", "23:00"], catchup_min=60, timeout=300,
        trading_day_only=False, alert_after=2, alert_silent=True,
        alert_title="⚠️ 基金淨值沒抓到",
        alert_body="基金淨值快照這次沒更新成功（公會網站連不上，或頁面格式改了）。"
                   "戰情室「更新本月數字」的基金帶入先用上次的淨值（有標日期）。把這則訊息給 Claude 看就能查。"),
    # 持倉對帳提醒（2026-12-02，起因：一筆買進有進對帳單、portfolio.csv 漏改，停損警示跟著少算）：
    # 台新憑單（21:30 同步）＋永豐月對帳單（08:20／21:10）vs portfolio.csv，有新的不一致才推（同一組只推一次）。
    # 不連網；狀態在 data/trades（不進版控）→ commit 清單是空的；沙盒沒有對帳單檔會直接正常結束。
    # 2026-12-08 起開頭會先跑 holdings_autoapply.py：永豐有新的月對帳單就改 portfolio.csv 並自己 commit（用這支的身分，
    # 下一輪同步代推）。portfolio.csv 刻意不放進 commit 清單：放了會變成「跟 GitHub 撞到就用 GitHub 的蓋掉」的狀態檔。
    Job("holdings_check", "持倉對帳提醒", [["holdings_check.py"]], [],
        "chore: holdings check", times=["08:40", "21:50"], catchup_min=120,
        trading_day_only=False, alert_after=2, alert_silent=True,
        alert_title="⚠️ 持倉對帳提醒沒跑成",
        alert_body="比對「券商對帳單 vs 系統持倉」這次讀檔失敗（不是持倉不一致）。把這則訊息給 Claude 看就能查。"),
]


# ---------------------------------------------------------------- 小工具
def _now() -> datetime:
    return datetime.now()


def _iso(dt: datetime | None = None) -> str:
    return (dt or _now()).isoformat(timespec="seconds")


def _hm(s: str) -> time:
    h, m = s.strip().split(":")
    return time(int(h), int(m))


def _int(v) -> int:
    """狀態檔裡的次數（被手改成字串、空的 → 當 0，不能讓整輪出錯）"""
    return v if isinstance(v, int) and not isinstance(v, bool) else 0


def _after(a, b) -> bool:
    """時間 a 晚於 b（兩個都是存在狀態檔裡的時間字串；看不懂、格式對不上 → 當作不是）"""
    try:
        return datetime.fromisoformat(str(a)) > datetime.fromisoformat(str(b))
    except (TypeError, ValueError):
        return False


def _read_json(p: Path, default):
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return default


def _write_json(p: Path, obj) -> None:
    tmp = p.with_suffix(p.suffix + ".tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, p)


def log(msg: str) -> None:
    line = f"{_iso()} {msg}"
    try:
        print(line)
    except Exception:
        pass
    try:
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(line + "\n")
        if LOG_FILE.stat().st_size > 1_500_000:      # 太大就只留最後 4000 行
            lines = LOG_FILE.read_text(encoding="utf-8", errors="replace").splitlines()[-4000:]
            LOG_FILE.write_text("\n".join(lines) + "\n", encoding="utf-8")
    except Exception:
        pass


class Lock:
    """整支同時間只跑一份（tick 還沒跑完時，下一個 tick 直接結束；程序死掉系統會自動放鎖）"""

    def __init__(self, wait_sec: int = 0):
        self.wait_sec = wait_sec
        self.fh = None

    def __enter__(self):
        import msvcrt
        deadline = _time.time() + self.wait_sec
        self.fh = open(LOCK_FILE, "a+")
        while True:
            try:
                self.fh.seek(0)
                msvcrt.locking(self.fh.fileno(), msvcrt.LK_NBLCK, 1)
                return True
            except OSError:
                if _time.time() >= deadline:
                    self.fh.close()
                    self.fh = None
                    return False
                _time.sleep(2)

    def __exit__(self, *exc):
        if self.fh:
            try:
                import msvcrt
                self.fh.seek(0)
                msvcrt.locking(self.fh.fileno(), msvcrt.LK_UNLCK, 1)
            except Exception:
                pass
            self.fh.close()


# ---------------------------------------------------------------- 設定與狀態
def load_jobs() -> list:
    """程式內建時刻表 ＋ data/local_schedule.json 的覆寫（開關、時間）"""
    cfg = _read_json(CONFIG_FILE, {})
    over = cfg.get("jobs", {}) if isinstance(cfg, dict) else {}
    if not isinstance(over, dict):               # 被改成清單、字串 → 全部用內建值（不然每一輪都當掉、整個排程停擺）
        log(f"⚠️ 設定檔 {CONFIG_FILE.name} 的 jobs 看不懂（要是 {{\"工作代號\": {{...}}}} 的樣子），全部用內建值")
        over = {}
    jobs = []
    for j in DEFAULT_JOBS:
        o = over.get(j.key, {}) if isinstance(over.get(j.key, {}), dict) else {}
        try:
            if "enabled" in o:
                j.enabled = bool(o["enabled"])
            if "times" in o and not j.every_min:
                j.times = [f"{_hm(t):%H:%M}" for t in o["times"]]
            if "every_min" in o and j.every_min:
                j.every_min = max(1, int(o["every_min"]))
            if "window" in o and j.every_min:
                a, b = o["window"]
                j.window = (f"{_hm(a):%H:%M}", f"{_hm(b):%H:%M}")
        except Exception as e:
            log(f"⚠️ 設定檔 {CONFIG_FILE.name} 的 {j.key} 看不懂（{e}），這項用內建值")
        jobs.append(j)
    return jobs


def load_state() -> dict:
    st = _read_json(STATE_FILE, {})
    if not isinstance(st, dict):
        st = {}
    for k in ("jobs", "sync", "alerts"):        # 被手改成看不懂的樣子 → 換成空的，不能讓每一輪都當掉
        if not isinstance(st.get(k), dict):
            st[k] = {}
    for js in st["jobs"].values():
        # 12-04 晚換版前留下的被擋紀錄（那時還沒有 blocked_streak）→ 當作這一串全是被擋（跟換版前的說法一樣）
        if isinstance(js, dict) and isinstance(js.get("last_blocked"), dict) and "blocked_streak" not in js:
            js["blocked_streak"] = _int(js.get("fail_streak"))
    return st


def _done_of(st: dict, key: str, day: str) -> dict:
    """這個工作這一天哪些時刻跑過（狀態檔被手改成看不懂的樣子 → 換成空的重新記，不能讓整輪當掉）"""
    js = st["jobs"].get(key)
    if not isinstance(js, dict):
        js = st["jobs"][key] = {}
    alld = js.get("done")
    if not isinstance(alld, dict):
        alld = js["done"] = {}
    d = alld.get(day)
    if not isinstance(d, dict):
        d = alld[day] = {}
    return d


def save_state(st: dict) -> None:
    keep = {(date.today() - timedelta(days=i)).isoformat() for i in range(4)}
    for js in st["jobs"].values():
        if isinstance(js, dict):                 # 被手改壞的那一項不動（跑到它時 run_job 會換掉），不能讓存檔當掉
            alld = js.get("done")
            js["done"] = {d: v for d, v in alld.items() if d in keep} if isinstance(alld, dict) else {}
    st["alerts"] = {k: v for k, v in st["alerts"].items() if isinstance(v, str) and v in keep}
    _write_json(STATE_FILE, st)


# ---------------------------------------------------------------- 交易日
_CLOSED_MEMO: dict = {}


def _load_closed(today: date) -> set:
    """休市日（證交所官方表，抓過就存檔；抓不到就只當週末休市）"""
    if "v" not in _CLOSED_MEMO:
        _CLOSED_MEMO["v"] = _fetch_closed(today)
    return _CLOSED_MEMO["v"]


def _fetch_closed(today: date) -> set:
    cache = _read_json(HOLIDAY_FILE, {})
    if not isinstance(cache, dict):
        cache = {}
    closed = set(cache.get("closed", []))
    years = set(cache.get("years", []))
    want = {today.year} | ({today.year + 1} if today.month >= 11 else set())
    if not want <= years and cache.get("tried") != today.isoformat():
        cache["tried"] = today.isoformat()
        try:
            import requests
            try:
                import truststore
                truststore.inject_into_ssl()
            except Exception:
                pass
            rows = requests.get("https://openapi.twse.com.tw/v1/holidaySchedule/holidaySchedule",
                                timeout=15).json()
            for r in rows:
                d = str(r.get("Date", ""))
                if len(d) != 7 or not d.isdigit():
                    continue
                iso = f"{int(d[:3]) + 1911}-{d[3:5]}-{d[5:7]}"
                years.add(int(iso[:4]))
                name = str(r.get("Name", ""))
                # 表裡也列了「開始交易日」「最後交易日」，那些是有開盤的
                if "開始交易" in name or "最後交易" in name:
                    continue
                closed.add(iso)
        except Exception as e:
            log(f"ℹ️ 休市日表抓不到（{type(e).__name__}），先只當週末休市")
        cache["closed"] = sorted(closed)
        cache["years"] = sorted(years)
        try:
            _write_json(HOLIDAY_FILE, cache)
        except Exception:
            pass
    return closed | SEED_CLOSED


def is_trading_day(d: date) -> bool:
    return d.weekday() < 5 and d.isoformat() not in _load_closed(d)


# ---------------------------------------------------------------- 推播
MAX_FAIL_ALERTS_PER_DAY = 3      # 同一項工作一天最多推幾次「失敗」


# 2026-12-18 推播減量（老闆拍板「兩批一起做」）：
#   「✅ 台股排程恢復」內容本來就寫「不用處理」→ 只寫進 local_runner.log、不推到手機；失敗通知照推。
#   失敗通知裡原本那句「恢復正常時會再推「✅ 已恢復」」送出前改成 RECOVER_NOTE_NEW，免得等一則不會來的通知。
#   放在 _send（送出那一層）而不是 alert_job_recovered：排程器「什麼時候算失敗／恢復」的判斷完全沒變，
#   runner_selftest.py 會把 _send 整個換掉，所以它看到的「推播」＝排程器決定要發的通知（含恢復）；
#   真的會不會送到手機由這裡決定，另由 notify_reduce_selftest.py 驗。
LOG_ONLY_TITLES = ("✅ 台股排程恢復",)
RECOVER_NOTE_OLD = "恢復正常時會再推「✅ 已恢復」。"
RECOVER_NOTE_NEW = "好了不會另外通知（之後沒再收到失敗＝已恢復；紀錄在 data/local_runner.log）。"


def _send(title: str, body: str, silent: bool = False) -> None:
    if title.startswith(LOG_ONLY_TITLES):
        log(f"📝 只記錄、不推播：{title}｜{body[:200]}")
        return
    body = body.replace(RECOVER_NOTE_OLD, RECOVER_NOTE_NEW)
    log(f"📣 推播：{title}｜{body[:200]}")
    try:
        import telegram_notify
        telegram_notify.send(title, body, silent=silent)
    except Exception as e:
        log(f"⚠️ 推播失敗：{e}")


def alert_once(st: dict, key: str, title: str, body: str) -> bool:
    """同一件事一天只推一次。回傳這次有沒有推"""
    today = date.today().isoformat()
    if st["alerts"].get(key) == today:
        return False
    st["alerts"][key] = today
    _send(title, body)
    return True


# 這一輪排程（tick）幾點開始、是不是還在開頭結算被擋的時刻（sac_sweep）：推播講「今天還會不會再跑」要用（見 _more_today）
_TICK = {"t0": None, "sweeping": False}


def _more_today(job: "Job", js: dict, now: datetime) -> bool:
    """這個工作今天之後還會不會再跑：從「下一次有機會跑」的時間看，還有沒到的時刻、或還在補跑時限內又還沒用完的時刻
    （每 N 分鐘型看那時還在不在區間內）。「下一次」是：
    - 每輪開頭結算被擋的時刻時推（sac_sweep，還沒跑工作）→ 就是這一輪（還在等重試、還沒到期的時刻接著就會跑）
    - 跑完工作才推 → 這一輪開始之後的下一格。排程照格線叫：每 5 分的 :20 秒（00:00:20、00:05:20…，見
      create_runner_task.ps1）；電腦醒來補叫的那一輪不在格線上，下一格可能幾秒後就到，不能用「這一輪開始＋5 分」。
      每 N 分鐘型：這一輪用掉的那一段（區間代號）裡不會再跑，從下一段開始之後的那一格算。
      推播時已經過了「這一輪開始之後的第一格」10 秒以上（這一輪跑很久）→ 就當成「現在」（每 N 分鐘型：現在和下一段
      開始取晚的）：電腦醒著的話那一格被鎖擋掉，但如果是這一輪中途電腦睡著、那一格是睡著時錯過的，醒來會補叫
      （StartWhenAvailable），這一輪一結束就可能再跑；分不出來，寧可說還會再試（原始版一律這樣說），不能說「不會再補跑」
      結果又跑（12-05 第八輪審查；第九輪改看第一格：每 N 分鐘型的區段沒對齊 5 分鐘時，睡過的那格可能在下一段開始之前）
    - 手動 run（不是排程叫的）→ 現在：手動 run 拿著鎖跑完才推播，排程最早也在這之後（以前用現在＋5 分，等重試的時刻
      剛好在這 5 分鐘內到期、下一格其實還來得及的話，會說「不會再補跑」結果又跑；12-05 第九輪審查）
    補跑時限、區間結束是整分，排程在 :20 多秒叫，那一格永遠輪不到（12-05 第六、七輪審查）"""
    t0 = _TICK.get("t0")
    if _TICK.get("sweeping"):
        nxt = now
    elif isinstance(t0, datetime):
        nxt = t0.replace(minute=t0.minute - t0.minute % 5, second=20, microsecond=0)     # 這一輪所在那一格
        nb = t0
        if job.every_min:                 # 下一段的開始（跟 due_slots 的區間代號同一套算法）
            m = t0.hour * 60 + t0.minute
            nb = datetime.combine(t0.date(), time()) + timedelta(minutes=(m // job.every_min + 1) * job.every_min)
        g1 = nxt if nxt > t0 else nxt + timedelta(minutes=5)      # 這一輪開始之後的第一格
        while nxt <= t0 or nxt < nb:
            nxt += timedelta(minutes=5)
        if g1 + timedelta(seconds=10) <= now:
            nxt = max(now, nb)            # 這一輪跑的時候已經過了第一格（見上面說明）
    else:
        nxt = now
    if nxt.date() != now.date():
        return False
    if job.every_min:
        return bool(job.window) and nxt.time() <= _hm(job.window[1])
    day = now.date().isoformat()
    alld = js.get("done") if isinstance(js.get("done"), dict) else {}
    done = alld.get(day)
    done = done if isinstance(done, dict) else {}
    for t in job.times:
        at = datetime.combine(now.date(), _hm(t))
        if nxt > at + timedelta(minutes=job.catchup_min):
            continue
        v = done.get(t)
        if v == "ok" or (isinstance(v, int) and v >= job.max_attempts):
            continue
        if _sac_waiting(v) and _sac_expired(job, day, t, v, nxt) and _sac_used(job, v) >= job.max_attempts:
            continue                      # 等重試的時刻下一輪開頭就到期、結算成「用完」
        return True
    return False


def alert_job_failed(job: "Job", js: dict) -> None:
    """工作失敗推播：一次出事推一則（隔天還沒好會再提醒）；修好推過「已恢復」後再壞才會再推；
    一天最多 MAX_FAIL_ALERTS_PER_DAY 則，時好時壞也不會一直吵。
    例外：今天推的是「被 Windows 擋下、不用處理」，之後變成程式自己的錯 → 再推一則更正。更正不受每天上限、
    也不佔額度（同一段出事只佔 1 則，跟原本一樣；不然後面真正的錯會被擠掉沒推）。最壞一天 3 則＋3 則更正"""
    today = date.today().isoformat()
    lb = js.get("last_blocked")
    pure = isinstance(lb, dict) and _int(js.get("blocked_streak")) >= _int(js.get("fail_streak"))
    correct = js.get("alerted") == today and js.get("alerted_sac") == today and not pure
    if js.get("alerted") == today and not correct:
        return
    cnt = js.get("alert_count") if isinstance(js.get("alert_count"), dict) else {}
    n = _int(cnt.get(today))
    if n >= MAX_FAIL_ALERTS_PER_DAY and not correct:     # 更正不受上限：不然當天最後一則會停在「不用處理」
        return
    title = job.alert_title or f"⚠️ 台股排程失敗：{job.label}"
    intro = job.alert_body or f"這台電腦跑「{job.label}」失敗（連續 {js.get('fail_streak', 1)} 次）。"
    tail = "排程會自動再試；恢復正常時會再推「✅ 已恢復」。"
    detail = str(js.get("last_error") or "")[-500:]
    if isinstance(lb, dict):           # 最近這次失敗是被 Windows 擋下
        what = f"（{lb['what']}）" if lb.get("what") else ""
        tries = _int(lb.get("tries"))
        first = str(lb.get("first") or "")[11:16]
        again = f"{first} 起每 5 分鐘試一次，{tries} 次都被擋" if tries > 1 and first else ""
        if pure:
            # 這一串連續失敗全是被擋 → 照實講，不要讓人以為程式壞了
            detail = (detail.strip().splitlines() or [""])[-1]     # 只附 Windows 那行（前面幾句上面已經講了）
            more = _more_today(job, js, _now())
            intro = (f"「{job.label}」沒跑成：被 Windows「智慧型應用程式控制」擋下。沒有數位簽章的程式庫{what}"
                     f"有時會先被擋、過一陣子才放行，不是程式壞。{again + '。' if again else ''}"
                     + ("不用處理；如果一整天都這樣，再把這則訊息給 Claude 看。" if more else
                        "程式不用改，但今天這一份不會再自動補跑了；需要的話把這則訊息給 Claude，請它手動補跑一次。"))
            if not more:
                tail = "下一次排程時間會照常跑；恢復正常時會再推「✅ 已恢復」。"
        else:
            # 前面有程式自己的錯、最近才被擋 → 照原本的說法，附程式自己的那個錯（不能說「不是程式壞、不用處理」）
            real = str(js.get("real_error") or "")
            when = again or str(lb.get("gave_up") or "")[11:16]
            note = f"最近一次{('（' + when + '）') if when else ''}是被 Windows 智慧型應用程式控制擋下{what}"
            detail = (f"{real[-400:]}\n（{note}；上面是之前程式自己出的錯）" if real
                      else f"{detail}\n（{note}；之前幾次不是被 Windows 擋的，內容見 data/local_runner.log）")
    if correct:
        intro = "更正：今天稍早那則說是被 Windows 擋下、不用處理，但之後變成程式自己出錯，要處理。\n" + intro
        if not _more_today(job, js, _now()):
            tail = "今天這一份不會再自動補跑了；下一次排程時間會照常跑，恢復正常時會再推「✅ 已恢復」。"
    _send(title, f"{intro}\n{tail}\n\n{detail}", silent=job.alert_silent)
    js["alerted"] = today
    js["alert_count"] = {today: n + (0 if correct else 1)}     # 更正不佔額度（見上面說明）
    if pure:
        js["alerted_sac"] = today      # 記下今天推的是「不用處理」那種（之後變成程式自己的錯要能更正）
    else:
        js.pop("alerted_sac", None)


def alert_job_recovered(job: "Job", js: dict) -> None:
    """之前推過「失敗」的工作重跑成功 → 補一則「已恢復」，才知道不用處理了"""
    js.pop("alerted_sac", None)
    if not js.pop("alerted", None):
        return
    _send(f"✅ 台股排程恢復：{job.label}",
          f"「{job.label}」{_now():%H:%M} 重跑成功，已恢復正常，不用處理。", silent=job.alert_silent)


# ---------------------------------------------------------------- git
def _find_git() -> str:
    g = shutil.which("git")
    if g:
        return g
    for p in (r"C:\Program Files\Git\cmd\git.exe", r"C:\Program Files\Git\bin\git.exe"):
        if Path(p).exists():
            return p
    return "git"


GIT = _find_git()
_ENV = dict(os.environ, GCM_INTERACTIVE="Never", GIT_TERMINAL_PROMPT="0",
            PYTHONUTF8="1", PYTHONIOENCODING="utf-8", STOCK_RUNNER="1")


def git(*args, timeout: int = 120) -> tuple:
    try:
        r = subprocess.run([GIT, *args], cwd=ROOT, env=_ENV, capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=timeout,
                           creationflags=NO_WINDOW)
        return r.returncode, ((r.stdout or "") + (r.stderr or "")).strip()
    except subprocess.TimeoutExpired:
        return 124, f"git {args[0]} 超過 {timeout} 秒沒回應"
    except Exception as e:
        return 125, f"git 執行不了：{e}"


def repo_busy() -> str | None:
    gd = ROOT / ".git"
    if any((gd / n).exists() for n in ("rebase-merge", "rebase-apply", "MERGE_HEAD",
                                       "CHERRY_PICK_HEAD", "REVERT_HEAD")):
        return "資料夾裡有做到一半的合併"
    rc, br = git("rev-parse", "--abbrev-ref", "HEAD")
    if rc != 0:
        return f"git 讀不到目前分支（{br[:80]}）"
    if br != "main":
        return f"目前不在 main 分支（在 {br}）"
    return None


def ahead_behind() -> tuple:
    rc, out = git("rev-list", "--left-right", "--count", "HEAD...origin/main")
    try:
        a, b = out.split()
        return int(a), int(b)
    except Exception:
        return 0, 0


def only_runner_ahead() -> bool:
    """還沒推的 commit 是不是全都是這支自己產生的（有你手動改的就不代推）"""
    rc, out = git("log", "origin/main..HEAD", "--format=%ae")
    emails = [x.strip() for x in out.splitlines() if x.strip()]
    return rc == 0 and all(e == RUNNER_EMAIL for e in emails)


def _owned_files() -> set:
    return {f for j in DEFAULT_JOBS for f in j.commit}


def _pull(st: dict) -> tuple:
    """把 GitHub 上的新東西拉下來。回傳 (成功?, 說明)"""
    rc, dirty = git("diff", "--name-only", "HEAD")
    rc2, incoming = git("diff", "--name-only", "HEAD...origin/main")
    clash = set(dirty.split()) & set(incoming.split())
    if clash:
        mine = clash & _owned_files()
        other = clash - mine
        if other:
            return False, "本機改到一半的檔案跟 GitHub 新版撞到：" + "、".join(sorted(other))
        # 狀態檔（只有這支在寫）：本機那份是跑到一半留下的，備份後以 GitHub 為準
        bk = ROOT / "data_export" / f"pull_backup_{_now():%Y%m%d_%H%M%S}"
        bk.mkdir(parents=True, exist_ok=True)
        for f in mine:
            try:
                shutil.copy2(ROOT / f, bk / Path(f).name)
            except Exception:
                pass
        git("checkout", "--", *sorted(mine))
        log(f"ℹ️ 狀態檔跟 GitHub 新版撞到，本機那份備份到 {bk.name} 後改用 GitHub 的：{sorted(mine)}")
    rc, out = git("pull", "--rebase", "--autostash", "origin", "main", timeout=180)
    if rc != 0:
        git("rebase", "--abort")
        return False, "拉 GitHub 新版失敗：" + out[-300:]
    return True, ""


def _push(st: dict) -> tuple:
    for _ in range(3):
        ahead, _behind = ahead_behind()
        if not ahead:
            return True, ""
        if not only_runner_ahead():
            return False, "HUMAN"
        rc, out = git("push", "origin", "main", timeout=120)
        if rc == 0:
            return True, ""
        # 被擋通常是 GitHub 上有新東西 → 拉下來再推
        git("fetch", "origin", timeout=60)
        ok, why = _pull(st)
        if not ok:
            return False, why
    return False, "推上 GitHub 失敗：" + out[-300:]


def sync(st: dict) -> bool:
    """跟 GitHub 對齊：拉新的、推還沒推的。失敗只記錄＋一天推播一次，不影響工作照跑"""
    s = st["sync"]
    s["last"] = _iso()
    busy = repo_busy()
    if busy:
        s.update(ok=False, error=busy)
        log(f"⚠️ 同步跳過：{busy}")
        alert_once(st, "sync_busy", "⚠️ 台股自動同步暫停", f"{busy}，自動同步先不動它。\n處理完就會自己恢復。")
        return False
    rc, out = git("fetch", "origin", timeout=45)
    if rc != 0:
        s.update(ok=False, error="連不上 GitHub：" + out[-200:])
        s["fetch_fail"] = s.get("fetch_fail", 0) + 1
        log(f"⚠️ 連不上 GitHub（第 {s['fetch_fail']} 次）：{out[-200:]}")
        if s["fetch_fail"] >= 6:      # 連續半小時以上才吵你
            alert_once(st, "sync_fetch", "⚠️ 台股連不上 GitHub",
                       "已連續多次連不上 GitHub。資料照樣在這台電腦更新，只是雲端版儀表板不會跟著動。")
        return False
    s["fetch_fail"] = 0
    ahead, behind = ahead_behind()
    pulled = 0
    if behind:
        ok, why = _pull(st)
        if not ok:
            s.update(ok=False, error=why)
            log(f"⚠️ {why}")
            alert_once(st, "sync_pull", "⚠️ 台股自動同步卡住", why[:400])
            return False
        pulled = behind
        log(f"⬇️ 從 GitHub 拉了 {behind} 版")
    ok, why = _push(st)
    ahead, behind = ahead_behind()
    if not ok and why == "HUMAN":
        s.update(ok=True, error="", note=f"本機有 {ahead} 版還沒推（含你手動改的），不代推")
        alert_once(st, "sync_human", "ℹ️ 台股：有修改還沒推上 GitHub",
                   f"這台電腦有 {ahead} 版還沒推上 GitHub，裡面有手動改的內容，所以沒有自動推。\n"
                   f"開 GitHub Desktop 按 Push 就恢復（資料在這台電腦照常更新）。")
        return True
    if not ok:
        s.update(ok=False, error=why)
        log(f"⚠️ {why}")
        alert_once(st, "sync_push", "⚠️ 台股推不上 GitHub",
                   why[:300] + "\n（這台電腦的資料照常更新，只是雲端版儀表板不會跟著動）")
        return False
    s.update(ok=True, error="", note="", ahead=ahead, behind=behind, last_ok=_iso())
    if pulled:
        s["last_pull"] = _iso()
    return True


def commit_outputs(job: Job) -> str | None:
    """把這個工作寫出來的檔 commit 起來（只 commit 這幾個檔，不動你其他改到一半的東西）"""
    if not job.commit or repo_busy():
        return None
    files = [f for f in job.commit if (ROOT / f).exists()]
    if not files:
        return None
    git("add", "--", *files)
    rc, _ = git("diff", "--cached", "--quiet", "--", *files)
    if rc == 0:
        return None          # 沒變動
    rc, out = git("-c", f"user.name={RUNNER_NAME}", "-c", f"user.email={RUNNER_EMAIL}",
                  "commit", "-m", job.msg + "（本機）", "--", *files)
    if rc != 0:
        log(f"⚠️ {job.label} commit 失敗：{out[-200:]}")
        return None
    rc, sha = git("rev-parse", "--short", "HEAD")
    return sha


# ---------------------------------------------------------------- 被 Windows 擋下（2026-12-04）
# 這台電腦開著 Windows「智慧型應用程式控制」：沒有數位簽章的程式庫（.pyd）偶爾會被擋，過一陣子又放行。
# 起因：12-03、12-04 讀 PDF 的 PyMuPDF（_mupdf.pyd）在 08:20、08:25、14:20、18:30 這幾輪被擋，
# 對帳單同步一開頭 import 就停（還沒開始做事）。原本每個時刻只試 2 次（隔 5 分鐘），兩次都被擋就推「失敗」，
# 推播只附最後幾行，看到的是誤導人的「No module named 'mupdf'」（PyMuPDF 載入失敗後會改找外面的 mupdf）。
# 12-03 14:20 被擋、14:25 再試就過了 → 現在：被擋的那一輪不算失敗，下一輪（5 分鐘後）再試，
# 最多試到「第一次被擋＋SAC_RETRY_MIN 分鐘」，也不超過那個時刻的補跑時限（catchup_min）；
# 09:00 前的時刻（盤前的工作）最晚只試到 SAC_PREMARKET 開盤前，不拖進盤中。
# 期限到了還是被擋 → 下一輪開頭由 sac_sweep 結算成「一次失敗」，照原本的規則（連續幾次才推）推播，內容寫明是 Windows 擋的。
# 一個工作有好幾個時刻（例如融資 21:35、22:05、22:35）→ 各算各的期限，到期的才結算，其他的照樣繼續試。
# 被擋、還在等的時刻在 done 裡記成 {"sac": 第幾次, "first": 第一次被擋的時間, "line": 錯誤那行}（成功是 "ok"、失敗是次數）。
# 這個時刻已經照原本規則算過一次失敗（例如程式自己的錯）→ 之後再被擋就照原本規則算失敗
# （不然真正的錯會被「等重試」蓋掉、推播晚一小時，時好時壞還會一直重跑）。
# 第一次被擋時，下一輪就已經過了期限（09:00 後才補跑盤前的工作、補跑時限快到了）→ 也照原本規則（下一輪還能再試 1 次），
# 不然等重試反而比原本少試一次。等重試的時刻結算時記「實際試過幾次」，只試過 1 次（後面的輪次被跳過）也還有原本那第 2 次；
# 等重試中途改成照原本規則算失敗（程式自己的錯、跑很久才被擋）→ 前面被擋的那幾次也算一次失敗（12-04 晚兩輪審查）。
# 推播：這一串連續失敗全是被擋 → 寫明是 Windows 擋的、不用處理；前面有程式自己的錯 → 照原本說法，附那個錯
# （blocked_streak＝最近連續幾次是被擋、real_error＝被擋蓋掉之前的那個錯；沒被擋的日子這兩欄不會出現）。
# 等重試的時刻到期時（或中途改成照原本規則算失敗時），這個工作在第一次被擋之後已經跑成功過（別的時刻、手動 run、
# 時刻表改過）→ 前面被擋的那一串不算失敗、不推播；成功之後同一個時刻又被擋 → 當成新的一串，重新起算
# （重新起算也要看「下一輪就過了期限」那條，不然盤前的工作會拖進盤中）。
# 推播講「今天還會不會再跑」：每輪開頭結算時看這一輪、跑完工作才推看下一格（排程每 5 分的 :20 秒叫）；
# 「更正」不受每天 3 則的上限、也不佔額度（12-05 第五、六、七輪審查）。
# 重新起算時，前面那一串試過的次數記在 {"prior": n}（結算時加回去，一個時刻總共還是最多 max_attempts 次）；
# 同一輪前面的工作跑太久、輪到等重試的盤前時刻時已經開盤 → 照原本規則已經試滿的不跑、下一輪結算（只試過 1 次的照跑，
# 這個工作這一輪本來就要跑別的時刻也一起跑）；這一輪跑的時候已經過了下一格（可能中途睡著、醒來會補叫）、手動 run
# → 推播寧可說還會再試（12-05 第八、九輪審查）。
# 判斷只認 Windows 明寫的字樣（跟 txf-backtest\sac_retry.py 同一套）。單獨的「DLL load failed」不算：
# 少了 VC++ 執行環境、防毒擋檔也是這幾個字，再試也沒用。
SAC_MARKS = ("應用程式控制原則", "Application Control policy", "WinError 4551")
SAC_RETRY_MIN = 60
SAC_PREMARKET = "09:00"
# 只有「開跑沒多久就被擋」（一開頭 import 就被擋、還沒做什麼事；從這個工作開跑算起）才用這套；跑了很久才在中途被擋的
# 照原本規則（一個時刻最多試 2 次）——不然像推薦快照那種一跑 20 分鐘的，每 5 分鐘重跑會把後面的工作卡住一小時。
SAC_FAST_SEC = 120


def sac_block_line(out: str) -> str:
    """程式輸出裡有「被 Windows 智慧型應用程式控制擋下」→ 回那一行；沒有 → 空字串"""
    for line in (out or "").splitlines():
        if any(m in line for m in SAC_MARKS):
            return line.strip()[:200]
    return ""


def _sac_what(line: str) -> str:
    """錯誤那行裡被擋的程式庫名稱（DLL load failed while importing _mupdf: … → _mupdf）"""
    m = re.search(r"importing (\w+)", line or "")
    return m.group(1) if m else ""


def _sac_waiting(v) -> bool:
    """done 裡這個時刻是不是「被擋了、等下一輪再試」"""
    return isinstance(v, dict) and "sac" in v


def _sac_tries(v) -> int:
    """被擋的次數（狀態檔被手改成看不懂的值也不會出錯）"""
    n = v.get("sac") if isinstance(v, dict) else 0
    return n if isinstance(n, int) and n > 0 else 0


def _sac_prior(v) -> int:
    """重新起算之前那幾串試過的次數（見 run_job 等重試那段；狀態檔被手改成看不懂的值也不會出錯）"""
    p = v.get("prior") if isinstance(v, dict) else 0
    return p if isinstance(p, int) and p > 0 else 0


def _sac_used(job: Job, v) -> int:
    """這個時刻照原本規則算已經試過幾次：這一串被擋的次數＋重新起算之前那幾串（原本規則每次都算一次失敗），
    最多 max_attempts"""
    return min(_sac_tries(v) + _sac_prior(v), job.max_attempts)


def _sac_late(job: Job, st: dict, slots: list, day: str, now: datetime) -> list:
    """這次要跑的時刻裡，等重試中的盤前時刻（SAC_PREMARKET 前）現在已經過了 SAC_PREMARKET、而且照原本規則已經試滿
    max_attempts 次的（同一輪前面的工作跑太久，輪到它時已經開盤；原始版這時已經不會再跑）→ 見 tick 那段。
    只試過 1 次的不算：原始版這時會照跑第 2 次，拿掉反而比原始版少試（補跑時限短的元大、永豐，下一輪就過了時限；
    12-05 第九輪審查）。只讀狀態、不改（沒被擋的日子不會有等重試的時刻）"""
    js = st["jobs"].get(job.key)
    alld = js.get("done") if isinstance(js, dict) else None
    done = alld.get(day) if isinstance(alld, dict) else None
    if not isinstance(done, dict):
        return []
    out = []
    for s in slots:
        if not _sac_waiting(done.get(s)):
            continue
        try:
            at = datetime.combine(date.fromisoformat(day), _hm(s))
            if at < datetime.combine(at.date(), _hm(SAC_PREMARKET)) <= now and \
                    _sac_used(job, done.get(s)) >= job.max_attempts:
                out.append(s)
        except Exception:
            pass
    return out


def _sac_expired(job: Job, day: str, slot: str, v: dict, now: datetime) -> bool:
    """被擋之後的重試期限過了沒：第一次被擋＋SAC_RETRY_MIN，也不超過補跑時限（多給 1 分鐘，排程叫的秒數會飄）；
    09:00 前的時刻一到 SAC_PREMARKET 就算到期（不多給）。
    狀態檔裡有看不懂的值（被手改、格式不對）→ 一律當作已到期：結算掉，不卡著，也不能讓整輪排程出錯"""
    try:
        at = datetime.combine(date.fromisoformat(day), _hm(slot))
        opening = datetime.combine(at.date(), _hm(SAC_PREMARKET))
        if at < opening <= now:
            return True                   # 盤前的工作不拖進盤中
        try:
            first = datetime.fromisoformat(str(v.get("first")))
        except ValueError:
            first = at
        deadline = min(first + timedelta(minutes=SAC_RETRY_MIN), at + timedelta(minutes=job.catchup_min))
        return now > deadline + timedelta(minutes=1)
    except Exception:
        return True


def _keep_real_error(js: dict, prev: str) -> None:
    """「被擋」要蓋掉 last_error 之前：這一串連續失敗裡有程式自己的錯 → 先把那個錯另外留著，推播要附它
    （prev 本身就是被擋的訊息就不留：那不是程式自己的錯）"""
    if (prev and not prev.startswith("被 Windows 智慧型應用程式控制擋下") and "real_error" not in js
            and _int(js.get("fail_streak")) > _int(js.get("blocked_streak"))):
        js["real_error"] = prev


def _sac_last_chance(job: Job, day: str, slots: list, done: dict, t0: datetime, last_ok=None) -> bool:
    """這次第一次被擋的時刻裡，有沒有「下一輪（約 5 分鐘後）就過了重試期限」的。
    有 → 不進等重試、照原本規則（算 1 次失敗；還在補跑時限內的話，下一輪再試 1 次）。
    不然等重試反而比原本少試一次（例如電腦 09:00 後才開機、補跑盤前的工作）。
    「第一次被擋」也包括：上次被擋之後已經跑成功過（手動 run）、這次重新起算的時刻（run_job 那段）——
    不然盤前的工作 08:55 又被擋，09:00 會在盤中多跑一次（12-05 第七輪審查）"""
    nxt = t0 + timedelta(minutes=6)
    return any((not _sac_waiting(done.get(s)) or _after(last_ok, done[s].get("first")))
               and _sac_expired(job, day, s, {"first": _iso(t0)}, nxt) for s in slots)


def sac_sweep(jobs: list, st: dict, now: datetime) -> None:
    """被擋、還在等下一輪的時刻，重試期限過了 → 結算成「一次失敗」，照原本的規則推播。
    同一個工作同一輪有幾個時刻一起到期 → 合算一次失敗（跟原本一次跑好幾個時刻、失敗算一次一樣）；
    還沒到期的時刻不動，照樣繼續試。第一次被擋之後這個工作已經跑成功過 → 只收掉、不算失敗"""
    today = now.date().isoformat()
    for job in jobs:
        js = st["jobs"].get(job.key)
        if not isinstance(js, dict) or not isinstance(js.get("done"), dict):
            continue
        expired = [(d, s, v) for d, slots in js["done"].items() if isinstance(slots, dict)
                   for s, v in slots.items() if _sac_waiting(v) and _sac_expired(job, d, s, v, now)]
        if not expired:
            continue
        # 被擋之後這個工作已經跑成功過（別的時刻跑成了、時刻表改過）→ 資料已經更新，不算失敗、不推播
        ok_after = {(d, s) for d, s, v in expired if _after(js.get("last_ok"), v.get("first"))}
        for d, s, v in expired:
            # 不再等重試。記實際試過幾次（最多 max_attempts）：只試過 1 次（後面的輪次被跳過：電腦睡著、前一個工作跑太久）
            # → 還在補跑時限內的話，照原本規則再試 1 次，不會比原本少試
            js["done"][d][s] = job.max_attempts if (d, s) in ok_after else max(1, _sac_used(job, v))
        if ok_after:
            log(f"🛡️ {job.label}（{'、'.join(s for _d, s in sorted(ok_after))}）：被擋之後已經跑成功過 → 不算失敗")
        expired = [(d, s, v) for d, s, v in expired if (d, s) not in ok_after]
        if not expired:
            continue
        firsts = sorted(str(v.get("first")) for _d, _s, v in expired if v.get("first"))
        first = firsts[0] if firsts else ""
        tries = max(_sac_tries(v) for _d, _s, v in expired)       # 同一輪可能一次跑好幾個時刻：取最多的那個，不能加總
        line = next((str(v["line"]) for _d, _s, v in reversed(expired) if v.get("line")), "")
        _keep_real_error(js, str(js.get("last_error") or ""))
        js["fail_streak"] = _int(js.get("fail_streak")) + 1
        js["blocked_streak"] = _int(js.get("blocked_streak")) + 1
        js["last_blocked"] = {"first": first, "tries": tries, "what": _sac_what(line), "gave_up": _iso(now)}
        js["last_error"] = f"被 Windows 智慧型應用程式控制擋下：{first[11:16]} 起每 5 分鐘試一次，{tries} 次都被擋\n{line}"
        log(f"🛡️ {job.label}（{'、'.join(s for _d, s, _v in expired)}）：重試到期限還是被 Windows 擋下 → "
            f"算一次失敗（連續 {js['fail_streak']} 次）")
        # 前一天的時刻拖過午夜才結算（例如 22:50 那輪）→ 只記失敗、不推播，免得半夜響；今天再失敗才推（跟原本一樣）
        same_day = all(d == today for d, _s, _v in expired)
        if js["fail_streak"] >= job.alert_after and same_day:
            alert_job_failed(job, js)


# ---------------------------------------------------------------- 跑工作
def _python() -> str:
    exe = Path(sys.executable)
    cand = exe.with_name("python.exe")       # pythonw 啟動的話，子程序改用 python.exe 才收得到輸出
    return str(cand if cand.exists() else exe)


def run_cmd(cmd: list, timeout: int) -> tuple:
    try:
        r = subprocess.run([_python(), "-X", "utf8", *cmd], cwd=ROOT, env=_ENV,
                           capture_output=True, text=True, encoding="utf-8", errors="replace",
                           timeout=timeout, creationflags=NO_WINDOW)
        return r.returncode, ((r.stdout or "") + (r.stderr or "")).strip()
    except subprocess.TimeoutExpired as e:
        out = (e.stdout or b"")
        out = out.decode("utf-8", "replace") if isinstance(out, bytes) else out
        return 124, (out or "") + f"\n（超過 {timeout} 秒，已中止）"
    except Exception as e:
        return 125, f"啟動失敗：{e}"


def run_job(job: Job, st: dict, slots: list | None = None, use_git: bool = True, day: str | None = None) -> bool:
    """day＝這些時刻是哪一天的（tick 傳它算到期時的日期；跑到過午夜才結束，也記回那一天）"""
    js = st["jobs"].get(job.key)
    if not isinstance(js, dict):                 # 狀態檔被手改壞 → 這個工作重新記，不能讓整輪當掉
        js = st["jobs"][job.key] = {}
    t0 = _now()
    day = day or t0.date().isoformat()
    js["last_start"] = _iso(t0)
    prev_error = str(js.get("last_error") or "")
    ok, tail, blocked, blocked_fast = True, "", "", False
    for i, cmd in enumerate(job.cmds):
        rc, out = run_cmd(cmd, job.timeout)
        tail = "\n".join(out.splitlines()[-12:])
        for line in out.splitlines()[-25:]:
            log(f"   [{cmd[0]}] {line}")
        if rc != 0:
            if i in job.optional:
                log(f"⚠️ {job.label}：{cmd[0]} 失敗（rc={rc}），這步不擋其他")
                continue
            ok = False
            js["last_error"] = f"{cmd[0]} rc={rc}\n{tail}"
            # 逾時（rc=124）是程式卡住，不是被擋（就算輸出裡有一行被擋的警告）
            blocked = sac_block_line(out) if job.sac_retry and rc != 124 else ""
            # 從這個工作開跑算起：前面的指令已經跑很久才被擋的不算（重跑會把前面那段整個再跑一次）
            blocked_fast = bool(blocked) and (_now() - t0).total_seconds() <= SAC_FAST_SEC
            break
    sha = None
    if ok and use_git:
        sha = commit_outputs(job)
        if sha:
            pushed, why = _push(st)
            log(f"⬆️ {job.label} 已 commit {sha}" + ("、已推上 GitHub" if pushed else f"（還沒推上去：{why[:120]}）"))
            if not pushed and why != "HUMAN":
                st["sync"].update(ok=False, error=why)
    dur = (_now() - t0).total_seconds()
    js.update(last_end=_iso(), last_rc=0 if ok else 1, last_sec=round(dur, 1))
    done = _done_of(st, job.key, day)
    # 這次要跑的時刻裡，有沒有已經照原本規則算過一次失敗的（程式自己的錯，或已經照原本規則算過的被擋）
    tried = any(isinstance(done.get(s), int) and done.get(s) > 0 for s in slots or [])
    if ok:
        js.update(last_ok=_iso(), fail_streak=0, last_error="")
        for k in ("last_blocked", "blocked_streak", "real_error"):
            js.pop(k, None)
        if sha:
            js["last_commit"] = sha
        for s in slots or []:
            done[s] = "ok"
        alert_job_recovered(job, js)
    elif blocked_fast and slots and not tried and not _sac_last_chance(job, day, slots, done, t0, js.get("last_ok")):
        # 一開跑就被 Windows 擋下：這輪不算失敗、不推播，下一輪（5 分鐘後）再試；期限到了由 sac_sweep 結算
        _keep_real_error(js, prev_error)
        n = 0
        for s in slots:
            prev = done.get(s) if _sac_waiting(done.get(s)) else {}
            prior = _sac_prior(prev)
            if prev and _after(js.get("last_ok"), prev.get("first")):
                # 上次被擋之後已經跑成功過（手動 run）→ 這是新的一串，重新起算（不然之後的錯會被當成成功之前的、少推）；
                # 前面那一串試過的次數記在 prior：原本規則每次都算一次失敗，這個時刻總共還是最多試 max_attempts 次
                # （不然結算時只算新那一串，電腦睡過 09:00 的話盤前的工作會在盤中多跑一次；12-05 第八輪審查）
                prior = _sac_used(job, prev)
                prev = {}
            done[s] = {"sac": _sac_tries(prev) + 1, "first": prev.get("first") or _iso(t0), "line": blocked}
            if prior:
                done[s]["prior"] = prior
            n = max(n, done[s]["sac"])
        js["last_error"] = f"被 Windows 智慧型應用程式控制擋下（這個時刻第 {n} 次），5 分鐘後自動再試\n{blocked}"
        log(f"🛡️ {job.label}：被 Windows 智慧型應用程式控制擋下（{_sac_what(blocked) or '程式庫'}），"
            f"5 分鐘後再試（{dur:.0f} 秒）")
        return False
    else:
        waits = [done.get(s) for s in slots or [] if _sac_waiting(done.get(s))]
        # 被擋之後這個工作已經跑成功過（手動 run、別的時刻）→ 那一串被擋已經過去了，不再算失敗（跟 sac_sweep 的 ok_after 一樣）
        waits = [v for v in waits if not _after(js.get("last_ok"), v.get("first"))]
        if waits:
            # 這次要跑的時刻裡有「被擋、等下一輪」的，這次卻要照原本規則算失敗（程式自己的錯、跑很久才被擋…）
            # → 前面被擋的那幾次也結算成一次失敗；時刻記實際試過的次數。跟原本一樣：一個時刻最多試 max_attempts 次、
            # 每次失敗都算（不然會多試一次，盤前的工作會拖進盤中）
            _keep_real_error(js, prev_error)
            js["fail_streak"] = _int(js.get("fail_streak")) + 1
            js["blocked_streak"] = _int(js.get("blocked_streak")) + 1
        if blocked:
            # 被擋，但照原本規則算一次失敗：每 N 分鐘型、手動 run、跑很久才被擋、這個時刻已經算過一次失敗、
            # 下一輪就過了期限。記下是 Windows 擋的；這一串前面有程式自己的錯的話，推播照實講（見 alert_job_failed）
            _keep_real_error(js, prev_error)
            firsts = sorted(str(v.get("first")) for v in waits if v.get("first"))
            js["last_blocked"] = {"first": firsts[0] if firsts else _iso(t0),
                                  "tries": max([_sac_tries(v) for v in waits], default=0) + 1,
                                  "what": _sac_what(blocked), "gave_up": _iso()}
            js["last_error"] = f"被 Windows 智慧型應用程式控制擋下\n{blocked}"
            js["blocked_streak"] = _int(js.get("blocked_streak")) + 1
        else:
            for k in ("last_blocked", "blocked_streak", "real_error"):
                js.pop(k, None)
        js["fail_streak"] = _int(js.get("fail_streak")) + 1
        for s in slots or []:
            n = done.get(s, 0)
            done[s] = (min(_sac_used(job, n) + 1, job.max_attempts) if _sac_waiting(n)
                       else (n if isinstance(n, int) else 0) + 1)
        if js["fail_streak"] >= job.alert_after:
            alert_job_failed(job, js)
    log(f"{'✅' if ok else '❌'} {job.label}（{dur:.0f} 秒）")
    return ok


def due_slots(job: Job, st: dict, now: datetime, trading: bool) -> list | None:
    """這個工作現在該不該跑。回傳到期的時刻清單（每 N 分鐘型回傳 [區間代號]）；不用跑回傳 None"""
    if not job.enabled:
        return None
    if job.trading_day_only and not trading:
        return None
    if job.month_day and now.day != job.month_day:
        return None
    js = st["jobs"].get(job.key)
    today = now.date().isoformat()
    alld = js.get("done") if isinstance(js, dict) else None
    done = alld.get(today) if isinstance(alld, dict) else None
    if not isinstance(done, dict):                # 沒有紀錄，或狀態檔被手改成看不懂的樣子
        done = {}
    if job.every_min:
        a, b = _hm(job.window[0]), _hm(job.window[1])
        if not (a <= now.time() <= b):
            return None
        mins = now.hour * 60 + now.minute
        bucket = f"~{(mins // job.every_min) * job.every_min // 60:02d}:{(mins // job.every_min) * job.every_min % 60:02d}"
        return None if bucket in done else [bucket]
    out = []
    for t in job.times:
        at = datetime.combine(now.date(), _hm(t))
        if not (at <= now <= at + timedelta(minutes=job.catchup_min)):
            continue
        v = done.get(t)
        if v == "ok" or (isinstance(v, int) and v >= job.max_attempts):
            continue
        if _sac_waiting(v) and _sac_expired(job, today, t, v, now):
            continue                      # 被擋的重試期限過了（sac_sweep 會結算）
        out.append(t)
    return out or None


def check_expectations(jobs: list, st: dict, now: datetime, trading: bool) -> None:
    """該更新的資料到時間還沒更新 → 推播（一天一次）"""
    if not trading:
        return
    today = now.date().isoformat()
    for j in jobs:
        if not (j.enabled and j.expect):
            continue
        f, key, by = j.expect
        if now.time() < _hm(by):
            continue
        val = str(_read_json(ROOT / f, {}).get(key, ""))[:10]
        if val != today:
            extra = "明早 07:30 會自動再補一次。" if j.key == "margin_fear" else "下一個時刻會再試。"
            alert_once(st, f"stale:{j.key}", f"⚠️ 台股資料還沒更新：{j.label}",
                       f"到 {by} 資料還停在 {val or '（沒有）'}，不是今天 {today}。\n"
                       f"常見原因：證交所／期交所延後公布，或今天臨時休市。{extra}")


def tick() -> None:
    with Lock() as got:
        if not got:
            return                    # 上一輪還在跑
        jobs, st, now = load_jobs(), load_state(), _now()
        _TICK.update(t0=now, sweeping=True)   # 推播講「今天還會不會再跑」要用（見 _more_today）
        try:
            sac_sweep(jobs, st, now)          # 先結算「被擋、重試期限已過」的時刻
        except Exception as e:                # 出任何狀況都不能擋工作
            log(f"⚠️ 被擋重試的結算出錯：{type(e).__name__}: {e}")
        finally:
            _TICK["sweeping"] = False
        trading = is_trading_day(now.date())
        due = [(j, s) for j in jobs if (s := due_slots(j, st, now, trading))]
        last_sync = st["sync"].get("last", "")
        # 上次同步超過 SYNC_EVERY_MIN 分鐘（時間看不懂、格式不對也當作該同步了，不能讓整輪當掉）
        need_sync = bool(due) or not last_sync or \
            not _after(last_sync, (now - timedelta(minutes=SYNC_EVERY_MIN)).isoformat())
        try:
            if need_sync:
                try:
                    sync(st)
                except Exception as e:           # 同步出任何狀況都不能擋工作
                    log(f"⚠️ 同步出錯：{type(e).__name__}: {e}")
            for j, slots in due:
                # 等重試的盤前時刻：同一輪前面的工作跑太久，輪到它時已經開盤、照原本規則也已經試滿 → 不跑（下一輪開頭結算），
                # 盤前的工作不拖進盤中（12-05 第八輪審查）。這個工作這一輪本來就要跑別的時刻 → 一起跑（不會多跑一次；
                # 拆開的話那一串要等下一輪才結算，程式自己的錯推播會晚、接著關機就整天沒推；第九輪審查）。
                # 只看等重試中的時刻：沒被擋的日子跟原始版一模一樣
                late = [] if j.every_min else _sac_late(j, st, slots, now.date().isoformat(), _now())
                if late and len(late) == len(slots):
                    log(f"🛡️ {j.label}（{'、'.join(late)}）：輪到它時已經過了 {SAC_PREMARKET}，被擋等重試的盤前時刻不在盤中跑"
                        f"（下一輪結算）")
                    continue
                log(f"▶️ {j.label}（{'、'.join(slots)}）")
                try:
                    # 每 N 分鐘型：先記「這個區間跑過了」，失敗也不在同一區間重試
                    if j.every_min:
                        _done_of(st, j.key, now.date().isoformat())[slots[0]] = "ok"
                        run_job(j, st, [], day=now.date().isoformat())
                    else:
                        run_job(j, st, slots, day=now.date().isoformat())
                except Exception as e:
                    log(f"❌ {j.label} 出錯：{type(e).__name__}: {e}")
                save_state(st)
            check_expectations(jobs, st, _now(), trading)
        finally:
            _TICK.update(t0=None, sweeping=False)
            st["tick"] = _iso()
            save_state(st)


# ---------------------------------------------------------------- 指令
def _next_due(job: Job, now: datetime) -> str:
    if not job.enabled:
        return "（已關閉）"
    if job.every_min:
        return f"{job.window[0]}～{job.window[1]} 每 {job.every_min} 分鐘"
    for add in range(0, 40):
        d = now.date() + timedelta(days=add)
        if job.trading_day_only and not is_trading_day(d):
            continue
        if job.month_day and d.day != job.month_day:
            continue
        for t in sorted(job.times):
            at = datetime.combine(d, _hm(t))
            if at > now:
                return f"{at:%m/%d %H:%M}"
    return "—"


def status() -> None:
    jobs, st, now = load_jobs(), load_state(), _now()
    print(f"現在 {now:%Y-%m-%d %H:%M}｜今天{'是' if is_trading_day(now.date()) else '不是'}交易日"
          f"｜排程最後一次檢查 {st.get('tick', '（還沒跑過）')}")
    s = st["sync"]
    if not s.get("last"):
        print("GitHub 同步：還沒跑過")
    else:
        print(f"GitHub 同步：{'正常' if s.get('ok') else '有狀況'}｜最後 {s.get('last', '—')}"
              f"｜{s.get('error') or s.get('note') or '本機與 GitHub 一致'}")
    print("-" * 100)
    for j in jobs:
        js = st["jobs"].get(j.key)
        js = js if isinstance(js, dict) else {}
        res = "—" if "last_rc" not in js else ("成功" if js["last_rc"] == 0 else "失敗")
        print(f"{j.label:<22}｜上次成功 {js.get('last_ok', '—'):<19}｜上次結果 {res}"
              f"｜下次 {_next_due(j, now)}")
        if js.get("last_error"):
            print("    ↳ " + js["last_error"].splitlines()[0][:120])
    t = _read_json(DATA / "selftest_last.json", {})
    if isinstance(t, dict) and t.get("at"):
        bad = [str(r.get("label", "")) for r in (t.get("results") or []) if r.get("status") == "fail"]
        bad += [str(b) for b in (t.get("syntax_errors") or [])]
        print("-" * 100)
        print(f"排程試跑（沙盒＋怪資料）：{str(t['at'])[:16].replace('T', ' ')}｜"
              + ("全部通過" if t.get("ok") else "有問題：" + "、".join(bad)[:150])
              + ("（只試了部分項目）" if t.get("only") else "")
              + "｜立刻再試：py -3 -X utf8 job_selftest.py")


def main() -> None:
    args = sys.argv[1:]
    cmd = args[0] if args else "status"
    if cmd == "tick":
        tick()
    elif cmd == "status":
        status()
    elif cmd == "sync":
        with Lock(wait_sec=180) as got:
            if not got:
                print("另一份還在跑，等不到")
                return
            st = load_state()
            ok = sync(st)
            save_state(st)
            print("同步完成" if ok else f"同步有狀況：{st['sync'].get('error')}")
    elif cmd == "selftest":
        import job_selftest
        sys.exit(job_selftest.main(args[1:]))
    elif cmd == "run" and len(args) >= 2:
        jobs = {j.key: j for j in load_jobs()}
        if args[1] not in jobs:
            print("沒有這個工作。可用的：" + "、".join(jobs))
            return
        use_git = "--no-git" not in args
        with Lock(wait_sec=300) as got:
            if not got:
                print("另一份還在跑，等不到")
                return
            st = load_state()
            if use_git:
                sync(st)
            ok = run_job(jobs[args[1]], st, [], use_git=use_git)
            save_state(st)
            sys.exit(0 if ok else 1)
    else:
        print(__doc__)


if __name__ == "__main__":
    main()
