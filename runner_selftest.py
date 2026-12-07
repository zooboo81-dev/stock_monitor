# -*- coding: utf-8 -*-
"""排程器（local_runner.py）「被 Windows 智慧型應用程式控制擋下就下一輪再試」的自我檢查。

改了 local_runner.py（尤其被擋重試、時刻表、失敗推播那幾段）之後跑這支，全過才換上／commit：
  py -3 -X utf8 runner_selftest.py
做法：假時鐘每 5 分鐘叫一次 tick，模擬 12-03、12-04 那種被擋（輸出用當天真實的錯誤訊息）、
真的錯、兩者交錯、跨午夜、盤前、多時刻、狀態檔被手改等情境，檢查重試次數、結算時間、推播內容；
再拿 git 最新版（改之前的版本）當對照，沒被擋的日子新舊版要一模一樣（24 組隨機情境逐筆比對）。
不連網、不推播、不碰正式狀態檔與排程鎖（全部在暫存資料夾）；git 只讀（git show HEAD:local_runner.py）。
約 1～2 分鐘。
"""
from __future__ import annotations

import contextlib
import hashlib
import importlib.util
import io
import json
import shutil
import subprocess
import sys
import tempfile
from datetime import date, datetime, timedelta
from pathlib import Path

HERE = Path(__file__).resolve().parent
# 2026-12-04 永豐 08:25、國泰 18:35 被擋時的真實輸出（路徑改成通用的）
BLOCK_SINOPAC = r"""Traceback (most recent call last):
  File "C:\Python314\Lib\site-packages\pymupdf\__init__.py", line 395, in <module>
    from . import mupdf
  File "C:\Python314\Lib\site-packages\pymupdf\mupdf.py", line 10, in <module>
    from . import _mupdf
ImportError: DLL load failed while importing _mupdf: 應用程式控制原則已封鎖此檔案。

During handling of the above exception, another exception occurred:

Traceback (most recent call last):
  File "C:\stock_monitor\sinopac_sync\sync_sinopac.py", line 44, in <module>
    import fitz  # PyMuPDF
    ^^^^^^^^^^^
  File "C:\Python314\Lib\site-packages\fitz\__init__.py", line 2, in <module>
    from pymupdf import *
  File "C:\Python314\Lib\site-packages\pymupdf\__init__.py", line 397, in <module>
    import mupdf
ModuleNotFoundError: No module named 'mupdf'"""
BLOCK_CATHAY = r"""Traceback (most recent call last):
  File "C:\Python314\Lib\site-packages\pymupdf\__init__.py", line 395, in <module>
    from . import mupdf
  File "C:\Python314\Lib\site-packages\pymupdf\mupdf.py", line 10, in <module>
    from . import _mupdf
ImportError: DLL load failed while importing _mupdf: 應用程式控制原則已封鎖此檔案。

During handling of the above exception, another exception occurred:

Traceback (most recent call last):
  File "C:\stock_monitor\cathay_sync\sync_cathay.py", line 44, in <module>
    import fitz  # PyMuPDF
    ^^^^^^^^^^^
  File "C:\Python314\Lib\site-packages\fitz\__init__.py", line 2, in <module>
    from pymupdf import *
  File "C:\Python314\Lib\site-packages\pymupdf\__init__.py", line 397, in <module>
    import mupdf
ModuleNotFoundError: No module named 'mupdf'"""
NOT_SAC_DLL = ("Traceback (most recent call last):\n  File \"x.py\", line 1, in <module>\n"
               "ImportError: DLL load failed while importing _multiarray_umath: 找不到指定的模組。")
REAL_FAIL = "Traceback (most recent call last):\n  File \"x.py\", line 9, in main\nValueError: boom"

FAILS = []


def check(name, cond, extra=""):
    print(("  OK   " if cond else "  FAIL ") + name + ("" if cond or not extra else f"\n         → {extra}"))
    if not cond:
        FAILS.append(name)


class Clock:
    now = datetime(2026, 12, 7, 0, 0, 22)


CLOCK = Clock()


class FakeDate(date):
    @classmethod
    def today(cls):
        d = CLOCK.now.date()
        return cls(d.year, d.month, d.day)


def load(file: Path, name: str):
    spec = importlib.util.spec_from_file_location(name, file)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    with contextlib.redirect_stdout(io.StringIO()):
        spec.loader.exec_module(mod)
    return mod


class Sim:
    """把一個 local_runner 模組接上假時鐘、假執行、假推播；狀態檔放在自己的暫存資料夾"""

    def __init__(self, mod, outcome, work: Path):
        self.mod, self.outcome = mod, outcome
        self.runs, self.pushes, self.logs = [], [], []
        if work.exists():
            shutil.rmtree(work)
        work.mkdir(parents=True)
        mod.STATE_FILE = work / "state.json"
        mod.LOG_FILE = work / "log.txt"
        mod.LOCK_FILE = work / "lock"
        mod.CONFIG_FILE = work / "no_config.json"
        mod.HOLIDAY_FILE = work / "holidays.json"
        mod._now = lambda: CLOCK.now
        mod.date = FakeDate
        mod.is_trading_day = lambda d: d.weekday() < 5
        mod.sync = lambda st: True
        mod.commit_outputs = lambda job: None
        mod._push = lambda st: (True, "")
        mod.check_expectations = lambda *a, **k: None    # 沒改到的功能；沙盒沒有那些資料檔，不關掉會每天推「資料還沒更新」
        mod.log =lambda msg: self.logs.append(f"{CLOCK.now:%m-%d %H:%M:%S} {msg}")

        def run_cmd(cmd, timeout):
            self.runs.append((CLOCK.now.strftime("%m-%d %H:%M:%S"), cmd[0]))
            return self.outcome(cmd, CLOCK.now)

        def send(title, body, silent=False):
            self.pushes.append((CLOCK.now.strftime("%m-%d %H:%M:%S"), title, body, silent))

        mod.run_cmd = run_cmd
        mod._send = send

    def go(self, start: datetime, end: datetime, skip=lambda t: False):
        CLOCK.now = start
        while CLOCK.now < end:
            if not skip(CLOCK.now):
                self.mod.tick()
            CLOCK.now += timedelta(minutes=5)
        return self

    def state(self) -> dict:
        return json.loads(self.mod.STATE_FILE.read_text(encoding="utf-8"))

    def runs_of(self, prefix):
        return [t for t, c in self.runs if c.startswith(prefix)]

    def pushes_of(self, word):
        return [p for p in self.pushes if word in p[1] or word in p[2]]


TMP = Path(tempfile.mkdtemp(prefix="sac_runner_"))
NEW = load(HERE / "local_runner.py", "lr_new")
_head = subprocess.run([NEW.GIT, "-C", str(HERE), "show", "HEAD:local_runner.py"], capture_output=True)
if _head.returncode != 0 or not _head.stdout:
    sys.exit("拿不到 git 最新版的 local_runner.py（要拿它當對照）：" + _head.stderr.decode("utf-8", "replace")[-300:])
(TMP / "git_head").mkdir()
(TMP / "git_head" / "local_runner.py").write_bytes(_head.stdout)
OLD = load(TMP / "git_head" / "local_runner.py", "lr_old")
print("對照：git 最新版" + ("（還沒有被擋重試）" if not hasattr(OLD, "sac_sweep") else "（已經有被擋重試）")
      + ("；工作中的版本跟它一樣" if (HERE / "local_runner.py").read_bytes() == _head.stdout else "；工作中的版本有改"))
MON = datetime(2026, 12, 7, 0, 0, 22)          # 星期一（假的交易日判斷：週一～五）


def block_when(prefix, start, end, text=BLOCK_CATHAY):
    """prefix 開頭的程式在 [start, end) 之間被擋，其他一律成功"""
    def f(cmd, now):
        if cmd[0].startswith(prefix) and start <= now < end:
            return 1, text
        return 0, "ok"
    return f


def hm(day: datetime, s: str) -> datetime:
    h, m = s.split(":")
    return day.replace(hour=int(h), minute=int(m), second=0)


def times(lst):
    return [t[6:11] for t in lst]


# ════════════════════════════════════════════════════════════ 1. 認字
print("\n【1】認得被擋的訊息")
for tag, text in (("永豐 08:25 真實輸出", BLOCK_SINOPAC), ("國泰 18:35 真實輸出", BLOCK_CATHAY)):
    line = NEW.sac_block_line(text)
    check(f"{tag}：抓到那一行、程式庫名稱是 _mupdf",
          "應用程式控制原則" in line and NEW._sac_what(line) == "_mupdf", line)
check("英文版、錯誤代碼也認得", bool(NEW.sac_block_line("x\nAn Application Control policy has blocked this file."))
      and bool(NEW.sac_block_line("OSError: [WinError 4551] blah")))
check("別種 DLL 錯誤（找不到模組）、一般錯誤、空的都不算", not NEW.sac_block_line(NOT_SAC_DLL)
      and not NEW.sac_block_line(REAL_FAIL) and not NEW.sac_block_line("") and not NEW.sac_block_line(None))

# ════════════════════════════════════════════════════════════ 2. 情境
print("\n【2】國泰：14:20 被擋、14:25 就過（12-03 實際發生的樣子）")
s = Sim(NEW, block_when("cathay", hm(MON, "14:20"), hm(MON, "14:25")), TMP / "A").go(MON, MON + timedelta(days=1))
check("跑了 14:20、14:25、18:30、22:50", times(s.runs_of("cathay")) == ["14:20", "14:25", "18:30", "22:50"],
      times(s.runs_of("cathay")))
check("一則推播都沒有", not s.pushes, s.pushes)
js = s.state()["jobs"]["cathay_us"]
check("14:20 記成成功、連續失敗 0、沒有留被擋紀錄",
      js["done"]["2026-12-07"]["14:20"] == "ok" and js["fail_streak"] == 0 and "last_blocked" not in js, js)
o = Sim(OLD, block_when("cathay", hm(MON, "14:20"), hm(MON, "14:25")), TMP / "A_old").go(MON, MON + timedelta(days=1))
check("（對照）舊版同一天也一樣跑 4 次、不推播", times(o.runs_of("cathay")) == times(s.runs_of("cathay")) and not o.pushes)

print("\n【3】國泰：14:20～15:30 一直被擋（今天 12-04 那種）")
s = Sim(NEW, block_when("cathay", hm(MON, "14:20"), hm(MON, "15:30")), TMP / "B").go(MON, MON + timedelta(days=1))
exp = [f"{14 + (20 + 5 * i) // 60}:{(20 + 5 * i) % 60:02d}" for i in range(13)] + ["18:30", "22:50"]
check("14:20～15:20 每 5 分鐘試一次（13 次），之後照常 18:30、22:50", times(s.runs_of("cathay")) == exp,
      times(s.runs_of("cathay")))
check("期間一則推播都沒有（第一次期限到只算 1 次失敗，要連 2 次才推）", not s.pushes, s.pushes)
log_sweep = [l for l in s.logs if "算一次失敗" in l]
check("15:25 那輪結算成 1 次失敗", len(log_sweep) == 1 and log_sweep[0].startswith("12-07 15:25"), log_sweep)
js = s.state()["jobs"]["cathay_us"]
check("14:20 用完（記 2）、18:30 成功後連續失敗歸 0", js["done"]["2026-12-07"]["14:20"] == 2
      and js["done"]["2026-12-07"]["18:30"] == "ok" and js["fail_streak"] == 0, js)
if not hasattr(OLD, "sac_sweep"):        # 對照組還是加重試之前的版本才比
    o = Sim(OLD, block_when("cathay", hm(MON, "14:20"), hm(MON, "15:30")), TMP / "B_old").go(MON, MON + timedelta(days=1))
    check("（對照）舊版：14:20、14:25 兩次就放棄並推「失敗」（顯示的是誤導人的 No module named 'mupdf'）",
          times(o.runs_of("cathay")) == ["14:20", "14:25", "18:30", "22:50"] and len(o.pushes) == 2
          and "No module named 'mupdf'" in o.pushes[0][2], [p[:2] for p in o.pushes])

print("\n【4】國泰：連兩天整天被擋，第二天 18:00 才放行")
end_block = hm(MON + timedelta(days=1), "18:00")
s = Sim(NEW, block_when("cathay", hm(MON, "00:00"), end_block), TMP / "C").go(MON, MON + timedelta(days=2))
fails = [p for p in s.pushes if "失敗" in p[1]]
recov = [p for p in s.pushes if "恢復" in p[1]]
check("推「失敗」2 次：第一天 19:35（14:20、18:30 兩輪都放棄）、第二天 15:25",
      [p[0] for p in fails] == ["12-07 19:35:22", "12-08 15:25:22"], [p[0] for p in fails])
check("第二天 18:30 放行 → 推「✅ 已恢復」", [p[0] for p in recov] == ["12-08 18:30:22"], [p[0] for p in recov])
body = fails[0][2] if fails else ""
check("推播內容：寫明是 Windows 擋的、哪個程式庫、幾點起試了幾次、附上真正那行；不再出現誤導的 No module",
      "智慧型應用程式控制" in body and "（_mupdf）" in body and "18:30 起每 5 分鐘試一次，13 次都被擋" in body
      and "應用程式控制原則已封鎖此檔案" in body and "No module named" not in body
      and "不是程式壞" in body, body)
check("標題照舊（⚠️ 國泰美股對帳單同步失敗）", bool(fails) and fails[0][1] == "⚠️ 國泰美股對帳單同步失敗")
night = [p for p in s.pushes if p[0][6:8] in ("00", "01", "02", "03", "04", "05", "06")]
check("半夜沒有推播（22:50 那輪拖過午夜才結算 → 只記不推）", not night, night)
check("22:50 那輪也每 5 分鐘試到 23:50（13 次）",
      times([t for t in s.runs_of("cathay") if t.startswith("12-07 2")]) ==
      [f"{22 + (50 + 5 * i) // 60}:{(50 + 5 * i) % 60:02d}" for i in range(13)])
print("    推播長這樣：\n      " + (fails[0][1] + "\n      " + body.replace("\n", "\n      ") if fails else "（沒有）"))

print("\n【5】永豐 08:20、元大 08:25 被擋到 09:00（盤前工作不能拖進盤中）")
def morning(cmd, now):
    if cmd[0].startswith(("sinopac", "yuanta")) and hm(MON, "08:00") <= now < hm(MON, "09:00"):
        return 1, BLOCK_SINOPAC
    return 0, "ok"
s = Sim(NEW, morning, TMP / "D").go(MON, MON + timedelta(days=1))
check("永豐：08:20～08:45 試 6 次（補跑時限 08:50 之後不再試），晚上 21:10 照跑",
      times(s.runs_of("sinopac")) == ["08:20", "08:25", "08:30", "08:35", "08:40", "08:45", "21:10"],
      times(s.runs_of("sinopac")))
check("元大：08:25～08:50 試 6 次，晚上 21:15 照跑",
      times(s.runs_of("yuanta")) == ["08:25", "08:30", "08:35", "08:40", "08:45", "08:50", "21:15"],
      times(s.runs_of("yuanta")))
late = [t for t, c in s.runs if c.startswith(("sinopac", "yuanta")) and "09:00" <= t[6:11] <= "13:35"]
check("盤中（09:00～13:35）一次都沒跑這兩項", not late, late)
check("沒推播（各只算 1 次失敗，晚上成功就歸 0）", not s.pushes, s.pushes)

print("\n【6】不是被擋的失敗：跟舊版一模一樣")
for tag, text in (("一般錯誤", REAL_FAIL), ("別種 DLL 錯誤（找不到模組）", NOT_SAC_DLL)):
    f = block_when("cathay", hm(MON, "14:20"), hm(MON, "14:30"), text)
    s = Sim(NEW, f, TMP / "E_new").go(MON, MON + timedelta(days=1))
    o = Sim(OLD, f, TMP / "E_old").go(MON, MON + timedelta(days=1))
    check(f"{tag}：執行時間、推播、狀態檔都跟舊版相同（14:20、14:25 兩次就推）",
          s.runs == o.runs and s.pushes == o.pushes and s.state() == o.state()
          and times(s.runs_of("cathay"))[:2] == ["14:20", "14:25"] and len(s.pushes) == 2,
          (times(s.runs_of("cathay")), [p[:2] for p in s.pushes]))

print("\n【7】被擋一次、接著是真的錯")
def mixed(cmd, now):
    if cmd[0].startswith("cathay"):
        if now == hm(MON, "14:20").replace(second=22):
            return 1, BLOCK_CATHAY
        if hm(MON, "14:25") <= now < hm(MON, "15:00"):
            return 1, REAL_FAIL
    return 0, "ok"
s = Sim(NEW, mixed, TMP / "F").go(MON, MON + timedelta(days=1))
o = Sim(OLD, mixed, TMP / "F_old").go(MON, MON + timedelta(days=1))
fails = [p for p in s.pushes if "失敗" in p[1]]
check("14:20 被擋 → 14:25 真的錯：跟舊版一模一樣（這個時刻試 2 次就停、14:25 推），內容是原本的說明（不是 Windows 那段）",
      s.runs == o.runs and s.pushes == o.pushes
      and times(s.runs_of("cathay")) == ["14:20", "14:25", "18:30", "22:50"] and [p[0] for p in fails] == ["12-07 14:25:22"]
      and "智慧型應用程式控制" not in fails[0][2] and "ValueError: boom" in fails[0][2],
      (times(s.runs_of("cathay")), times(o.runs_of("cathay")), [p[:2] for p in s.pushes], [p[:2] for p in o.pushes]))

print("\n【8】盤中警示（每 5 分鐘型）被擋：照舊每輪算失敗，3 次才推，但內容寫明是 Windows 擋的")
f = block_when("intraday_alert", hm(MON, "09:00"), hm(MON, "09:20"), BLOCK_SINOPAC)
s = Sim(NEW, f, TMP / "H").go(MON, MON + timedelta(days=1))
o = Sim(OLD, f, TMP / "H_old").go(MON, MON + timedelta(days=1))
check("執行次數、時間跟舊版一樣", s.runs == o.runs)
fails = [p for p in s.pushes if "失敗" in p[1]]
check("09:10（第 3 次）推一則，內容講 Windows 擋下", [p[0] for p in fails] == ["12-07 09:10:22"]
      and "智慧型應用程式控制" in fails[0][2], [p[:2] for p in s.pushes])
check("09:20 恢復推「✅ 已恢復」（跟舊版同時間）",
      [p[0] for p in s.pushes if "恢復" in p[1]] == [p[0] for p in o.pushes if "恢復" in p[1]] == ["12-07 09:20:22"])

print("\n【9】輸出裡有「被擋」但不該重試的：排程試跑、選擇性步驟 → 跟舊版一模一樣")
def ignore_cases(cmd, now):
    if cmd[0] == "job_selftest.py" and now.hour in (7, 20):
        return 1, "某項試跑失敗：\n" + BLOCK_SINOPAC
    if cmd[0] == "bottom_scorecard.py":
        return 1, BLOCK_SINOPAC
    return 0, "ok"
s = Sim(NEW, ignore_cases, TMP / "I").go(MON, MON + timedelta(days=2))
o = Sim(OLD, ignore_cases, TMP / "I_old").go(MON, MON + timedelta(days=2))
check("執行、推播、紀錄、狀態檔全部相同", s.runs == o.runs and s.pushes == o.pushes and s.logs == o.logs
      and s.state() == o.state(), (len(s.runs), len(o.runs), len(s.pushes), len(o.pushes)))

print("\n【10】融資 23:30 那輪被擋過午夜")
f = block_when("margin_fear_gauge", hm(MON, "23:30"), hm(MON + timedelta(days=1), "07:00"), BLOCK_SINOPAC)
s = Sim(NEW, f, TMP / "K").go(MON, MON + timedelta(days=2))
mf = [t for t, c in s.runs if c == "margin_fear_gauge.py"]
check("23:30～23:55 試 6 次，午夜後不再試；隔天 07:30 早上補跑、16:40 照常",
      [t for t in mf if t.startswith("12-07 23")] == [f"12-07 23:{m:02d}:22" for m in range(30, 60, 5)]
      and not [t for t in mf if "12-08 00" <= t < "12-08 07"], mf[-10:])
check("沒有推播（第一次結算在 00:35，跨日只記不推）", not s.pushes, s.pushes)
check("00:35 結算", any(l.startswith("12-08 00:35") and "算一次失敗" in l for l in s.logs),
      [l for l in s.logs if "算一次失敗" in l])

print("\n【11】電腦關機錯過時刻、16:00 才補跑又被擋 → 從補跑那次起算 1 小時")
f = block_when("cathay", hm(MON, "00:00"), hm(MON, "17:30"))
s = Sim(NEW, f, TMP / "L").go(MON, MON + timedelta(days=1), skip=lambda t: hm(MON, "14:00") <= t < hm(MON, "16:00"))
c = times(s.runs_of("cathay"))
check("16:00～17:00 試 13 次，17:05 結算；18:30 成功", c[:13] == [f"{16 + (5 * i) // 60}:{(5 * i) % 60:02d}" for i in range(13)]
      and c[13:] == ["18:30", "22:50"] and any(l.startswith("12-07 17:05") and "算一次失敗" in l for l in s.logs), c)

print("\n【12】手動 run、狀態檔被手改、結算出錯都不會卡住")
s = Sim(NEW, block_when("cathay", hm(MON, "00:00"), hm(MON, "23:59")), TMP / "M")
CLOCK.now = hm(MON, "10:00")
st = NEW.load_state()
ok = NEW.run_job(next(j for j in NEW.DEFAULT_JOBS if j.key == "cathay_us"), st, [], use_git=False)
js = st["jobs"]["cathay_us"]
check("手動 run 被擋：算 1 次失敗、記下是 Windows 擋的", ok is False and js["fail_streak"] == 1
      and js["last_blocked"]["what"] == "_mupdf" and js["last_error"].startswith("被 Windows"), js)
st["jobs"]["cathay_us"]["done"] = {"2026-12-07": {"14:20": {"sac": "x", "first": "亂寫"}}}
NEW.save_state(st)
s.go(hm(MON, "14:25"), hm(MON, "16:00"))
st2 = s.state()["jobs"]["cathay_us"]
check("看不懂的被擋紀錄：照樣再試、到期結算，不當掉", "⚠️ 被擋重試的結算出錯" not in "\n".join(s.logs)
      and st2["done"]["2026-12-07"]["14:20"] == 2
      and [t for t in times(s.runs_of("cathay")) if t >= "14:00"]
      == [f"{14 + (25 + 5 * i) // 60}:{(25 + 5 * i) % 60:02d}" for i in range(12)],
      (st2["done"], times(s.runs_of("cathay"))))
st = NEW.load_state()
st["jobs"]["cathay_us"]["done"]["2026-12-06"] = {"亂": {"sac": 1}, "25:99": {"sac": 2, "first": 5}}
NEW.save_state(st)
s.go(hm(MON, "16:00"), hm(MON, "16:05"))
st2 = s.state()["jobs"]["cathay_us"]
check("時刻欄位看不懂：直接結算掉（記實際試過幾次），不當掉", "⚠️ 被擋重試的結算出錯" not in "\n".join(s.logs)
      and st2["done"]["2026-12-06"] == {"亂": 1, "25:99": 2}, st2["done"])
real_sweep = NEW.sac_sweep
NEW.sac_sweep = lambda *a: 1 / 0
n0 = len(s.runs)
s.go(hm(MON, "18:30"), hm(MON, "18:35"))
NEW.sac_sweep = real_sweep
check("結算本身出錯：記一行，工作照跑（國泰 18:30 照樣有跑）",
      ("12-07 18:30:00", "cathay_sync/sync_cathay.py") in s.runs[n0:] and any("結算出錯" in l for l in s.logs),
      s.runs[n0:])
buf = io.StringIO()
with contextlib.redirect_stdout(buf):
    NEW.status()
check("status 指令照常印（被擋中的工作那行寫「被 Windows…」）", "國泰美股對帳單同步" in buf.getvalue()
      and "被 Windows" in buf.getvalue(), buf.getvalue()[-600:])

print("\n【12b】跑了很久才在中途被擋（例如推薦快照跑 7 分鐘後）：不用「每 5 分鐘重跑」，照原本規則")
s = Sim(NEW, lambda cmd, now: (0, "ok"), TMP / "N")
CLOCK.now = hm(MON, "17:30").replace(second=22)
def slow_block(cmd, timeout):
    s.runs.append((CLOCK.now.strftime("%m-%d %H:%M:%S"), cmd[0]))
    CLOCK.now += timedelta(seconds=420)
    return 1, BLOCK_SINOPAC
NEW.run_cmd = slow_block
st = NEW.load_state()
NEW.run_job(next(j for j in NEW.DEFAULT_JOBS if j.key == "recs"), st, ["17:30"])
js = st["jobs"]["recs"]
check("算 1 次失敗（時刻記次數 1，不是「等下一輪」），但寫明是 Windows 擋的",
      js["done"]["2026-12-07"]["17:30"] == 1 and js["fail_streak"] == 1
      and js["last_error"].startswith("被 Windows") and js["last_blocked"]["what"] == "_mupdf", js)
CLOCK.now = hm(MON, "17:30").replace(second=22)
def fast_block(cmd, timeout):
    CLOCK.now += timedelta(seconds=110)
    return 1, BLOCK_SINOPAC
NEW.run_cmd = fast_block
st = NEW.load_state()
st["jobs"] = {}
NEW.run_job(next(j for j in NEW.DEFAULT_JOBS if j.key == "recs"), st, ["17:30"])
check("110 秒內被擋：照新規則「等下一輪」", NEW._sac_waiting(st["jobs"]["recs"]["done"]["2026-12-07"]["17:30"])
      and st["jobs"]["recs"].get("fail_streak", 0) == 0, st["jobs"]["recs"])

print("\n【14】第二輪審查找到的 6 種狀況（12-04 修正）")
def real_then_sac(cmd, now):
    if cmd[0].startswith("cathay"):
        if now == hm(MON, "14:20").replace(second=22):
            return 1, REAL_FAIL
        if hm(MON, "14:25") <= now < hm(MON, "16:00"):
            return 1, BLOCK_CATHAY
    return 0, "ok"
s = Sim(NEW, real_then_sac, TMP / "P1").go(MON, MON + timedelta(days=1))
o = Sim(OLD, real_then_sac, TMP / "P1_old").go(MON, MON + timedelta(days=1))
fails = [p for p in s.pushes if "失敗" in p[1]]
check("14:20 真的錯、14:25 重試被擋：跟舊版一樣 14:25 就推（不拖一小時），推播放真正的錯＋註明重試被擋",
      s.runs == o.runs and [p[0] for p in s.pushes] == [p[0] for p in o.pushes]
      and [p[0] for p in fails] == ["12-07 14:25:22"] and "ValueError: boom" in fails[0][2]
      and "最近一次（14:25）是被 Windows 智慧型應用程式控制擋下（_mupdf）" in fails[0][2]
      and "沒跑成" not in fails[0][2] and "不是程式壞" not in fails[0][2],
      (times(s.runs_of("cathay")), [p[:2] for p in s.pushes], fails[0][2] if fails else ""))

def sac_real_sac(cmd, now):
    if cmd[0].startswith("cathay") and hm(MON, "14:20") <= now < hm(MON, "16:00"):
        return (1, REAL_FAIL) if now == hm(MON, "14:25").replace(second=22) else (1, BLOCK_CATHAY)
    return 0, "ok"
s = Sim(NEW, sac_real_sac, TMP / "P2").go(MON, MON + timedelta(days=1))
o = Sim(OLD, sac_real_sac, TMP / "P2_old").go(MON, MON + timedelta(days=1))
fails = [p for p in s.pushes if "失敗" in p[1]]
check("被擋 → 真的錯 → （之後還會被擋）：跟舊版一樣試 2 次就停、14:25 推，推播放真正的錯（不會多試一次）",
      s.runs == o.runs and [p[:2] for p in s.pushes] == [p[:2] for p in o.pushes]
      and [t for t in times(s.runs_of("cathay")) if t < "16:00"] == ["14:20", "14:25"]
      and [p[0] for p in fails] == ["12-07 14:25:22"] and "ValueError: boom" in fails[0][2],
      (times(s.runs_of("cathay")), [p[:2] for p in s.pushes], [p[:2] for p in o.pushes]))

def alternating(cmd, now):
    if cmd[0].startswith("cathay") and hm(MON, "14:20") <= now < hm(MON, "17:30"):
        return (1, BLOCK_CATHAY) if (now.minute // 5) % 2 == 0 else (1, REAL_FAIL)
    return 0, "ok"
s = Sim(NEW, alternating, TMP / "P3").go(MON, MON + timedelta(days=1))
o = Sim(OLD, alternating, TMP / "P3_old").go(MON, MON + timedelta(days=1))
fails = [p for p in s.pushes if "失敗" in p[1]]
check("被擋、真的錯輪流出現：不會無限重跑（舊問題：14:20～17:15 跑了 36 次），跟舊版一樣 2 次就停、推 1 則",
      s.runs == o.runs and [p[:2] for p in s.pushes] == [p[:2] for p in o.pushes]
      and [t for t in times(s.runs_of("cathay")) if t < "17:30"] == ["14:20", "14:25"] and len(fails) == 1,
      (times(s.runs_of("cathay")), [p[:2] for p in s.pushes], [p[:2] for p in o.pushes]))

def morning_block(cmd, now):
    if not cmd[0].startswith("intraday") and hm(MON, "06:00") <= now < hm(MON, "12:00"):
        return 1, BLOCK_SINOPAC
    return 0, "ok"
s = Sim(NEW, morning_block, TMP / "P4").go(MON, hm(MON, "14:00"))
PRE = {"morning_briefing.py", "holdings_check.py", "sinopac_sync/sync_sinopac.py", "yuanta_sync/sync_yuanta.py",
       "fund_nav_snapshot.py", "us_quote_snapshot.py", "margin_fear_gauge.py"}
inmkt = [(t, c) for t, c in s.runs if "09:00" <= t[6:11] <= "13:35" and c in PRE]
check("盤前的工作（09:00 前的時刻）被擋：最晚試到 08:55，盤中一次都不跑（舊問題：拖到 09:50）",
      not inmkt and "12-07 08:55:22" in [t for t, c in s.runs if c == "morning_briefing.py"], inmkt)
mb = [p for p in s.pushes if p[1].endswith("晨間摘要")]
check("晨間摘要（失敗 1 次就推）09:00 推一則，寫明是 Windows 擋的",
      [p[0] for p in mb] == ["12-07 09:00:22"] and "智慧型應用程式控制" in mb[0][2], [p[:2] for p in s.pushes])
exp = times(s.runs_of("holding_expiration_check"))
check("09:00 的到期檢查（本來就是開盤時刻）照規則最多試 1 小時：09:00～10:00、13 次",
      exp == [f"{9 + (5 * i) // 60:02d}:{(5 * i) % 60:02d}" for i in range(13)], exp)

f = block_when("margin_fear_gauge", hm(MON, "21:30"), hm(MON, "22:38"), BLOCK_SINOPAC)
s = Sim(NEW, f, TMP / "P5").go(MON, MON + timedelta(days=1))
o = Sim(OLD, f, TMP / "P5_old").go(MON, MON + timedelta(days=1))
mf = [t for t in times([t for t, c in s.runs if c == "margin_fear_gauge.py"]) if t >= "21:00"]
mf_old = [t for t in times([t for t, c in o.runs if c == "margin_fear_gauge.py"]) if t >= "21:00"]
done = s.state()["jobs"]["margin_fear"]["done"]["2026-12-07"]
check("融資好幾個時刻一起被擋：21:35 到期才結算它自己，22:05、22:35 在 22:40 放行時補跑成功（跟舊版一樣 22:40 有資料）",
      "22:40" in mf and "22:40" in mf_old and done.get("21:35") == 2 and done.get("22:05") == "ok"
      and done.get("22:35") == "ok" and not [p for p in s.pushes if "失敗" in p[1]], (mf, done))

f = block_when("margin_fear_gauge", hm(MON, "21:30"), hm(MON, "23:00"), BLOCK_SINOPAC)
s = Sim(NEW, f, TMP / "P6").go(MON, hm(MON, "22:41"))
js = s.state()["jobs"]["margin_fear"]
nb = len([1 for t, c in s.runs if c == "margin_fear_gauge.py" and "21:35" <= t[6:11] <= "22:35"])
sweeps = [l for l in s.logs if "算一次失敗" in l]
check("結算時「試了幾次」算對（同一輪跑好幾個時刻不重複加；舊問題：13 次寫成 21 次），只結算到期的 21:35",
      nb == 13 and js["last_blocked"]["tries"] == 13 and js["last_blocked"]["first"].endswith("21:35:22")
      and len(sweeps) == 1 and "（21:35）" in sweeps[0] and sweeps[0].startswith("12-07 22:40"),
      (nb, js.get("last_blocked"), sweeps))
s.go(hm(MON, "22:45").replace(second=22), MON + timedelta(days=1))
done = s.state()["jobs"]["margin_fear"]["done"]["2026-12-07"]
check("　接著 23:00 放行：22:05、22:35 那兩個時刻 23:00 就補跑成功，不用等 23:30",
      "23:00" in times([t for t, c in s.runs if c == "margin_fear_gauge.py"]) and done.get("22:05") == "ok"
      and done.get("22:35") == "ok" and not [p for p in s.pushes if "失敗" in p[1]], done)

s = Sim(NEW, lambda c, n: (0, "ok"), TMP / "P7")
CLOCK.now = hm(MON, "14:30").replace(second=22)
st = NEW.load_state()
st["jobs"]["cathay_us"] = {"done": {"2026-12-07": {"14:20": {"sac": 1, "first": "2026-12-07T14:20:22+08:00"}}}}
NEW.save_state(st)
try:
    NEW.tick()
    err = ""
except Exception as e:
    err = f"{type(e).__name__}: {e}"
st2 = s.state()
check("被擋紀錄的時間帶時區（格式不同）：整輪照跑不當掉，那個時刻直接結算成「試過 1 次」、同一輪補上第 2 次（跑成功）"
      "（舊問題：每一輪都當掉、所有工作停擺）",
      not err and "tick" in st2 and not any("出錯" in l for l in s.logs)
      and "12-07 14:30:22" in s.runs_of("cathay") and st2["jobs"]["cathay_us"]["done"]["2026-12-07"]["14:20"] == "ok"
      and st2["jobs"]["cathay_us"]["fail_streak"] == 0 and not s.pushes,
      (err, s.logs[-3:], st2["jobs"].get("cathay_us")))

s = Sim(NEW, lambda c, n: (0, "ok"), TMP / "P8")
CLOCK.now = hm(MON, "17:30").replace(second=22)
def two_step(cmd, timeout):
    if cmd[0] == "a.py":
        CLOCK.now += timedelta(seconds=400)
        return 0, "ok"
    return 1, BLOCK_SINOPAC
NEW.run_cmd = two_step
st = NEW.load_state()
NEW.run_job(NEW.Job("two", "兩段工作", [["a.py"], ["b.py"]], [], "x", times=["17:30"]), st, ["17:30"])
js = st["jobs"]["two"]
check("兩段的工作，第一段跑了 400 秒、第二段才被擋：從開跑算超過 120 秒 → 照原本規則算 1 次失敗（不會每 5 分鐘整段重跑）",
      js["done"]["2026-12-07"]["17:30"] == 1 and js["fail_streak"] == 1, js)

print("\n【15】第三輪審查確認的 4 個問題＋狀態檔怪值（12-04 晚修正）")
# A. 09:00 後才開機（或 08:55 才開機）、補跑盤前的工作時被擋：要跟舊版一樣試 2 次（舊問題：只試 1 次就結算、當天沒產出）
for tag, boot, blk_end in (("09:30 才開機、只擋 09:30 那一次", "09:30", "09:31"),
                           ("08:55 才開機、只擋 08:55 那一次", "08:55", "08:56"),
                           ("09:30 才開機、一直擋到 10:30", "09:30", "10:30")):
    f = block_when(("morning_briefing", "holdings_check"), hm(MON, boot), hm(MON, blk_end), BLOCK_SINOPAC)
    skip = lambda t, b=boot: t < hm(MON, b)
    s = Sim(NEW, f, TMP / "Q1").go(MON, hm(MON, "12:00"), skip=skip)
    o = Sim(OLD, f, TMP / "Q1_old").go(MON, hm(MON, "12:00"), skip=skip)
    two = [hm(MON, boot), hm(MON, boot) + timedelta(minutes=5)]
    done = s.state()["jobs"]["morning_briefing"]["done"]["2026-12-07"]
    check(f"{tag}：晨間摘要、持倉對帳都試 2 次（跟舊版一樣），推播時間、標題跟舊版一樣"
          + ("，第二次就跑成功" if blk_end != "10:30" else ""),
          times(s.runs_of("morning_briefing")) == times(o.runs_of("morning_briefing")) == [f"{t:%H:%M}" for t in two]
          and times(s.runs_of("holdings_check")) == times(o.runs_of("holdings_check")) == [f"{t:%H:%M}" for t in two]
          and [p[:2] for p in s.pushes] == [p[:2] for p in o.pushes]
          and (done.get("08:50") == "ok" if blk_end != "10:30" else done.get("08:50") == 2),
          (times(s.runs_of("morning_briefing")), times(o.runs_of("morning_briefing")), done,
           [p[:2] for p in s.pushes], [p[:2] for p in o.pushes]))
    if tag.startswith("09:30 才開機、只擋"):
        mb = [p for p in s.pushes if p[1].endswith("晨間摘要") and "失敗" in p[1]]
        check("　那則失敗推播寫明是 Windows 擋的，而且真的有再試（09:35 推「✅ 已恢復」）",
              len(mb) == 1 and "智慧型應用程式控制" in mb[0][2]
              and [p[0] for p in s.pushes if "恢復" in p[1] and p[1].endswith("晨間摘要")] == ["12-07 09:35:22"],
              [p[:2] for p in s.pushes])

# B. 連續失敗前幾次是程式自己的錯、最後才被擋：不能說「不是程式壞、不用處理」，要附程式自己的錯
def intraday_mixed(cmd, now):
    if cmd[0] == "intraday_alert.py" and hm(MON, "09:00") <= now < hm(MON, "10:00"):
        return (1, BLOCK_SINOPAC) if f"{now:%H:%M}" == "09:10" else (1, REAL_FAIL)
    return 0, "ok"
s = Sim(NEW, intraday_mixed, TMP / "Q2").go(MON, hm(MON, "12:00"))
o = Sim(OLD, intraday_mixed, TMP / "Q2_old").go(MON, hm(MON, "12:00"))
fails = [p for p in s.pushes if "失敗" in p[1]]
body = fails[0][2] if fails else ""
check("盤中警示：09:00、09:05 程式自己的錯、09:10 剛好被擋 → 照原本說法（失敗連續 3 次）＋附程式自己的錯＋註明最近一次被擋；"
      "不說「不是程式壞、不用處理」；推播時間跟舊版一樣",
      [p[:2] for p in s.pushes] == [p[:2] for p in o.pushes] and [p[0] for p in fails] == ["12-07 09:10:22"]
      and "失敗（連續 3 次）" in body and "ValueError: boom" in body and "是被 Windows 智慧型應用程式控制擋下" in body
      and "不是程式壞" not in body and "不用處理" not in body and "沒跑成" not in body, [p[:3] for p in s.pushes])

def cathay_real_then_block(cmd, now):
    if cmd[0].startswith("cathay"):
        if hm(MON, "22:50") <= now < hm(MON, "23:00"):
            return 1, REAL_FAIL
        if hm(MON + timedelta(days=1), "14:20") <= now < hm(MON + timedelta(days=1), "15:30"):
            return 1, BLOCK_CATHAY
    return 0, "ok"
s = Sim(NEW, cathay_real_then_block, TMP / "Q3").go(MON, MON + timedelta(days=2))
fails = [p for p in s.pushes if "失敗" in p[1]]
body = fails[1][2] if len(fails) > 1 else ""
js = s.state()["jobs"]["cathay_us"]
check("國泰：前一晚 22:50、22:55 程式自己的錯（22:55 推過），隔天 14:20 起被擋到期限 → 15:25 結算推的那則"
      "附前一晚的錯、註明之後被擋了幾次，不說「不是程式壞」；18:30 成功推已恢復、被擋相關紀錄清掉",
      [p[0] for p in fails] == ["12-07 22:55:22", "12-08 15:25:22"] and "ValueError: boom" in body
      and "14:20 起每 5 分鐘試一次，13 次都被擋" in body and "不是程式壞" not in body and "沒跑成" not in body
      and [p[0] for p in s.pushes if "恢復" in p[1]] == ["12-08 18:30:22"]
      and not {"last_blocked", "blocked_streak", "real_error"} & set(js), ([p[:2] for p in s.pushes], body, js))

# C. 午夜前開始的那輪拖過午夜才跑到被擋的重試：要記回前一天（舊問題：記到隔天 → 隔天 23:30 整個不跑、凌晨 01:00 推播）
f = block_when("margin_fear_gauge", hm(MON, "23:30"), hm(MON + timedelta(days=1), "07:00"), BLOCK_SINOPAC)
s = Sim(NEW, f, TMP / "Q4")
late_tick = hm(MON, "23:55").replace(second=22)
def slow_sync(st):
    if CLOCK.now == late_tick:
        CLOCK.now += timedelta(seconds=188)          # GitHub 同步拖了 3 分多鐘 → 融資 23:58:30 才開跑
    return True
sim_run = NEW.run_cmd
def run_slow(cmd, timeout):
    r = sim_run(cmd, timeout)
    if cmd[0] == "margin_fear_gauge.py" and late_tick < CLOCK.now < hm(MON, "23:59").replace(second=59):
        CLOCK.now += timedelta(seconds=100)          # 100 秒後被擋，結束時已經過午夜（00:00:10）
    return r
NEW.sync, NEW.run_cmd = slow_sync, run_slow
s.go(MON, MON + timedelta(days=2))
mf = [t for t, c in s.runs if c == "margin_fear_gauge.py"]
done1 = s.state()["jobs"]["margin_fear"]["done"]
night = [p for p in s.pushes if "12-08 00" <= p[0] < "12-08 08"]
sweeps = [l for l in s.logs if "算一次失敗" in l]
check("融資 23:58 才開跑、00:00 過後才被擋：記回 12-07 的 23:30，00:35 結算一次、不推播；12-08 晚上 23:30 照跑",
      "12-07 23:58:30" in mf and any(t.startswith("12-08 23:30") for t in mf) and not night and not s.pushes
      and len(sweeps) == 1 and sweeps[0].startswith("12-08 00:35") and done1.get("2026-12-08", {}).get("23:30") == "ok",
      (mf[-8:], sweeps, [p[:2] for p in s.pushes], done1.get("2026-12-08")))

# D. 等重試的時刻到期時，這個工作已經跑成功過：不算失敗、不推「沒跑成」
mb_job = next(j for j in NEW.DEFAULT_JOBS if j.key == "morning_briefing")
saved_times = list(mb_job.times)
s = Sim(NEW, block_when("morning_briefing", hm(MON, "08:50"), hm(MON, "08:51"), BLOCK_SINOPAC), TMP / "Q5")
s.go(hm(MON, "08:50").replace(second=22), hm(MON, "08:51"))
NEW.CONFIG_FILE.write_text(json.dumps({"jobs": {"morning_briefing": {"times": ["08:55"]}}}), encoding="utf-8")
s.go(hm(MON, "08:55").replace(second=22), hm(MON, "10:00"))
mb_job.times = saved_times                          # load_jobs 會改到共用的工作清單 → 還原，免得影響後面的情境
js = s.state()["jobs"]["morning_briefing"]
check("晨間摘要 08:50 被擋、改設定成 08:55 後跑成功：舊的 08:50 不算失敗、不推播（舊問題：09:00 推「沒跑成」）",
      not s.pushes and js["fail_streak"] == 0 and js["done"]["2026-12-07"].get("08:55") == "ok"
      and js["done"]["2026-12-07"].get("08:50") == 2 and any("被擋之後已經跑成功過" in l for l in s.logs),
      ([p[:2] for p in s.pushes], js))

f = block_when("taiex_ma", hm(MON, "21:00"), hm(MON, "22:10"), BLOCK_SINOPAC)
s = Sim(NEW, f, TMP / "Q6").go(MON, MON + timedelta(days=1), skip=lambda t: t < hm(MON, "21:10"))
js = s.state()["jobs"]["taiex_ma"]
check("大盤均線 21:10 才開機、被擋到 22:10：22:10 那輪 15:10 跑成功 → 22:15 到期的 14:10 不算失敗、不推播"
      "（舊問題：已經跑成功還推「沒跑成」）",
      not [p for p in s.pushes if "失敗" in p[1]] and js["fail_streak"] == 0
      and js["done"]["2026-12-07"].get("15:10") == "ok" and js["done"]["2026-12-07"].get("14:10") == 2
      and any("被擋之後已經跑成功過" in l for l in s.logs), ([p[:2] for p in s.pushes], js))

# E. 狀態檔被手改成各種怪樣子：每一輪照跑、不當掉（舊版這幾種會每一輪都當掉）
s = Sim(NEW, lambda c, n: (0, "ok"), TMP / "Q7")
NEW.STATE_FILE.write_text(json.dumps({"jobs": {
    "cathay_us": {"done": "亂寫"},
    "morning_briefing": {"done": {"2026-12-07": None}},
    "intraday": {"done": {"2026-12-07": [1, 2]}},
    "taiex_ma": [],
    "margin_fear": {"fail_streak": "3", "done": {"2026-12-07": {"16:40": {"sac": 2, "first": "2026-12-07T12:00:00"}}}},
}}, ensure_ascii=False), encoding="utf-8")
try:
    s.go(hm(MON, "14:20").replace(second=22), hm(MON, "14:30"))
    err = ""
except Exception as e:
    err = f"{type(e).__name__}: {e}"
st2 = s.state()
check("done 不是表、某天是 None／清單、整項是清單、連續失敗是字串：照跑不當掉，國泰、大盤均線照常跑，被擋紀錄照樣結算",
      not err and not any("出錯" in l for l in s.logs) and "tick" in st2
      and "12-07 14:20:22" in [t for t, c in s.runs if c.startswith("cathay")]
      and "12-07 14:20:22" in [t for t, c in s.runs if c.startswith("taiex_ma")]
      and st2["jobs"]["margin_fear"]["fail_streak"] == 1 and st2["jobs"]["margin_fear"]["done"]["2026-12-07"]["16:40"] == 2,
      (err, [l for l in s.logs if "出錯" in l], st2["jobs"].get("margin_fear")))
s = Sim(NEW, lambda c, n: (0, "ok"), TMP / "Q7b")
NEW.STATE_FILE.write_text(json.dumps({"jobs": [], "sync": "x", "alerts": None}), encoding="utf-8")
try:
    s.go(hm(MON, "14:20").replace(second=22), hm(MON, "14:25"))
    err = ""
except Exception as e:
    err = f"{type(e).__name__}: {e}"
check("　整份狀態檔的欄位型別都不對：照跑不當掉", not err and "12-07 14:20:22" in [t for t, c in s.runs if c.startswith("cathay")],
      err)

# F. 逾時（rc=124）就算輸出裡有一行被擋的警告，也照一般失敗算
s = Sim(NEW, lambda c, n: (124, "⚠️ 推播錯誤：DLL load failed while importing _cffi_backend: 應用程式控制原則已封鎖此檔案。"
                                "\n（超過 600 秒，已中止）"), TMP / "Q8")
CLOCK.now = hm(MON, "14:20").replace(second=22)
st = NEW.load_state()
NEW.run_job(next(j for j in NEW.DEFAULT_JOBS if j.key == "cathay_us"), st, ["14:20"], use_git=False)
js = st["jobs"]["cathay_us"]
check("逾時（程式卡住）：算 1 次失敗、不等重試、不寫成 Windows 擋的",
      js["done"]["2026-12-07"]["14:20"] == 1 and js["fail_streak"] == 1 and "last_blocked" not in js
      and "rc=124" in js["last_error"], js)

print("\n【16】第四輪審查找到的 7 種狀況（12-04 晚修正）")
# S1. 等重試時中間的輪次被跳過（電腦睡著、前一個工作跑太久）：結算時記「實際試過幾次」，原本那第 2 次還在
#     （舊問題：結算成「用完」→ 比原本少試一次、當天沒產出）
f = block_when("morning_briefing", hm(MON, "08:50"), hm(MON, "08:51"), BLOCK_SINOPAC)
skip = lambda t: hm(MON, "08:55") <= t < hm(MON, "09:00")
s = Sim(NEW, f, TMP / "S1").go(MON, hm(MON, "12:00"), skip=skip)
o = Sim(OLD, f, TMP / "S1_old").go(MON, hm(MON, "12:00"), skip=skip)
done = s.state()["jobs"]["morning_briefing"]["done"]["2026-12-07"]
mb = [p for p in s.pushes if "失敗" in p[1] and p[1].endswith("晨間摘要")]
check("晨間摘要 08:50 被擋、08:55 那輪沒跑到：跟舊版一樣 09:00 再試一次就成功（所有工作的執行時間跟舊版完全相同），"
      "失敗、恢復各推一則（跟舊版一樣）",
      s.runs == o.runs and times(s.runs_of("morning_briefing")) == ["08:50", "09:00"] and done.get("08:50") == "ok"
      and len(mb) == 1 and [p[0] for p in s.pushes if "恢復" in p[1]] == ["12-07 09:00:22"]
      and len(s.pushes) == len(o.pushes),
      (times(s.runs_of("morning_briefing")), times(o.runs_of("morning_briefing")), done, [p[:2] for p in s.pushes]))
f = block_when("cathay", hm(MON, "14:20"), hm(MON, "14:21"))
skip = lambda t: hm(MON, "14:25") <= t < hm(MON, "15:25")
s = Sim(NEW, f, TMP / "S1b").go(MON, MON + timedelta(days=1), skip=skip)
o = Sim(OLD, f, TMP / "S1b_old").go(MON, MON + timedelta(days=1), skip=skip)
done = s.state()["jobs"]["cathay_us"]["done"]["2026-12-07"]
check("國泰 14:20 被擋、14:25～15:20 電腦睡著：15:25 結算後照原本規則補上第 2 次（跑成功）、不推播，跟舊版完全相同",
      s.runs == o.runs and s.pushes == o.pushes == [] and done.get("14:20") == "ok"
      and times(s.runs_of("cathay")) == ["14:20", "15:25", "18:30", "22:50"],
      (times(s.runs_of("cathay")), times(o.runs_of("cathay")), done, [p[:2] for p in s.pushes]))

# S2. 等重試中途改成照原本規則算失敗（程式自己的錯、跑很久才被擋）：前面被擋的也算一次，一個時刻最多試 2 次
#     （舊問題：盤前的工作會試第 3 次、拖進盤中）
def pend_then_real(cmd, now):
    if cmd[0] == "morning_briefing.py":
        if now == hm(MON, "08:50").replace(second=22):
            return 1, BLOCK_SINOPAC
        if now == hm(MON, "08:55").replace(second=22):
            return 1, REAL_FAIL
    return 0, "ok"
s = Sim(NEW, pend_then_real, TMP / "S2").go(MON, hm(MON, "12:00"))
o = Sim(OLD, pend_then_real, TMP / "S2_old").go(MON, hm(MON, "12:00"))
mb = [p for p in s.pushes if "失敗" in p[1] and p[1].endswith("晨間摘要")]
check("晨間摘要 08:50 被擋（等重試）、08:55 程式自己的錯：跟舊版一樣只試這 2 次（09:00 不再跑），08:55 推一則、附程式自己的錯",
      s.runs == o.runs and times(s.runs_of("morning_briefing")) == ["08:50", "08:55"]
      and [p[0] for p in mb] == ["12-07 08:55:22"] and "ValueError: boom" in mb[0][2]
      and "智慧型應用程式控制" not in mb[0][2],
      (times(s.runs_of("morning_briefing")), [p[:2] for p in s.pushes]))

def slow_second(mod, tag):
    """08:50 一開跑就被擋（等重試），08:55 那次跑了 2 分半才被擋（超過 120 秒 → 照原本規則算失敗）"""
    sim = Sim(mod, lambda c, n: (0, "ok"), TMP / tag)
    base = mod.run_cmd
    def run(cmd, timeout):
        if cmd[0] == "morning_briefing.py" and CLOCK.now.hour == 8 and CLOCK.now.minute in (50, 55):
            sim.runs.append((CLOCK.now.strftime("%m-%d %H:%M:%S"), cmd[0]))
            if CLOCK.now.minute == 55:
                CLOCK.now += timedelta(seconds=150)
            return 1, BLOCK_SINOPAC
        return base(cmd, timeout)
    mod.run_cmd = run
    sim.go(MON, hm(MON, "08:55"))
    sim.go(hm(MON, "08:55").replace(second=22), hm(MON, "08:56"))
    sim.go(hm(MON, "09:00").replace(second=22), hm(MON, "12:00"))
    return sim
s, o = slow_second(NEW, "S2b"), slow_second(OLD, "S2b_old")
mb = [p for p in s.pushes if "失敗" in p[1] and p[1].endswith("晨間摘要")]
body = mb[0][2] if mb else ""
check("晨間摘要 08:50 被擋（等重試）、08:55 跑了 2 分半才被擋：跟舊版一樣只試 2 次（不跑進盤中），"
      "推一則講明是 Windows 擋的、2 次都被擋、今天這一份不會再自動補跑",
      times(s.runs_of("morning_briefing")) == times(o.runs_of("morning_briefing")) == ["08:50", "08:55"]
      and len(mb) == 1 and "08:50 起每 5 分鐘試一次，2 次都被擋" in body and "不會再自動補跑" in body
      and "排程會自動再試" not in body,
      (times(s.runs_of("morning_briefing")), [p[:2] for p in s.pushes], body))

# S3. 今天推過「被 Windows 擋下、不用處理」，之後變成程式自己的錯：再推一則更正（舊問題：當天就不再推，以為不用處理）
def intraday_sac_then_real(cmd, now):
    if cmd[0] == "intraday_alert.py":
        if hm(MON, "09:00") <= now < hm(MON, "09:15"):
            return 1, BLOCK_SINOPAC
        if hm(MON, "09:15") <= now < hm(MON, "09:30"):
            return 1, REAL_FAIL
    return 0, "ok"
s = Sim(NEW, intraday_sac_then_real, TMP / "S3").go(MON, hm(MON, "12:00"))
o = Sim(OLD, intraday_sac_then_real, TMP / "S3_old").go(MON, hm(MON, "12:00"))
fails = [p for p in s.pushes if "失敗" in p[1] and "盤中警示" in p[1]]
rec = [p for p in s.pushes if "恢復" in p[1] and "盤中警示" in p[1]]
check("盤中警示 09:00～09:10 被擋（09:10 推「不用處理」）、09:15 起程式自己的錯：09:15 再推一則「更正：…要處理」附那個錯，"
      "之後不再推；09:30 好了推「✅ 已恢復」；執行時間跟舊版相同",
      s.runs == o.runs and [p[0] for p in fails] == ["12-07 09:10:22", "12-07 09:15:22"]
      and "不用處理" in fails[0][2] and fails[1][2].startswith("更正：") and "要處理" in fails[1][2]
      and "ValueError: boom" in fails[1][2] and [p[0] for p in rec] == ["12-07 09:30:22"],
      [p[:3] for p in s.pushes])

# S4. 只剩今天這一個時刻、已經用完：推播不能說「排程會自動再試」
f = block_when("morning_briefing", hm(MON, "08:50"), hm(MON, "09:30"), BLOCK_SINOPAC)
s = Sim(NEW, f, TMP / "S4").go(MON, MON + timedelta(days=1, hours=12))
mb = [p for p in s.pushes if "失敗" in p[1] and p[1].endswith("晨間摘要")]
body = mb[0][2] if mb else ""
check("晨間摘要（一天只有 08:50 一個時刻）被擋到 09:00 結算：推播講「今天這一份不會再自動補跑」、不說「排程會自動再試」；"
      "隔天 08:50 照跑、推「✅ 已恢復」",
      [p[0] for p in mb] == ["12-07 09:00:22"] and "不會再自動補跑" in body and "下一次排程時間會照常跑" in body
      and "排程會自動再試" not in body and "08:50 起每 5 分鐘試一次，2 次都被擋" in body
      and [p[0] for p in s.pushes if "恢復" in p[1] and p[1].endswith("晨間摘要")] == ["12-08 08:50:22"],
      [p[:3] for p in s.pushes])

# S5. 換版前留下的被擋紀錄（那時還沒有 blocked_streak）：當作這一串全是被擋（跟換版前的說法一樣）
s = Sim(NEW, block_when("cathay", hm(MON, "18:00"), hm(MON, "20:00")), TMP / "S5")
blk = NEW.sac_block_line(BLOCK_CATHAY)
NEW.STATE_FILE.write_text(json.dumps({"jobs": {"cathay_us": {
    "fail_streak": 1, "last_rc": 1,
    "last_blocked": {"first": "2026-12-07T14:20:22", "tries": 13, "what": "_mupdf", "gave_up": "2026-12-07T15:25:22"},
    "last_error": f"被 Windows 智慧型應用程式控制擋下：14:20 起每 5 分鐘試一次，13 次都被擋\n{blk}",
    "done": {"2026-12-07": {"14:20": 2}}}}}, ensure_ascii=False), encoding="utf-8")
s.go(hm(MON, "18:30").replace(second=22), hm(MON, "20:00"))
fails = [p for p in s.pushes if "失敗" in p[1]]
body = fails[0][2] if fails else ""
check("換版前的被擋紀錄、接著 18:30 又被擋到期限：19:35 推「不是程式壞」那種，不會誤說「之前幾次不是被 Windows 擋的」",
      [p[0] for p in fails] == ["12-07 19:35:22"] and "不是程式壞" in body and "18:30 起每 5 分鐘試一次，13 次都被擋" in body
      and "之前幾次不是被 Windows 擋的" not in body and "程式自己出的錯" not in body, body)
js = {"fail_streak": 2, "blocked_streak": 1}
NEW._keep_real_error(js, f"被 Windows 智慧型應用程式控制擋下\n{blk}")
ok1 = "real_error" not in js
NEW._keep_real_error(js, "x.py rc=1\nValueError: boom")
check("留「程式自己的錯」時，被擋的訊息本身不算（只留真正的錯）", ok1 and js.get("real_error") == "x.py rc=1\nValueError: boom", js)

# S6. 狀態檔：推播紀錄裡有清單、上次同步時間看不懂，又剛好沒有工作要跑（舊版這兩種每一輪都當掉）
s = Sim(NEW, lambda c, n: (0, "ok"), TMP / "S6")
NEW.STATE_FILE.write_text(json.dumps({"jobs": {}, "sync": {"last": "亂寫"},
                                      "alerts": {"stale:x": [1, 2], "stale:y": "2026-12-07"}}), encoding="utf-8")
try:
    s.go(hm(MON, "03:00").replace(second=22), hm(MON, "03:05"))
    err = ""
except Exception as e:
    err = f"{type(e).__name__}: {e}"
st2 = s.state()
check("推播紀錄裡有清單、上次同步時間看不懂、沒有工作要跑：照跑不當掉、存得進去（怪的那筆推播紀錄丟掉）",
      not err and str(st2.get("tick", "")).startswith("2026-12-07T03:00") and st2["alerts"] == {"stale:y": "2026-12-07"},
      (err, st2))

print("\n【17】第五輪審查找到的狀況（12-05 修正）")
# T1. 等重試中有人手動 run 成功，下一輪重試變成程式自己的錯／跑很久才被擋：被擋那一串已經被手動 run 補上，只算這 1 次
#     （舊問題：把被擋那串也算一次 → 只錯 1 次就推「連續 2 次」，或推「3 次都被擋」但中間明明成功過）
def manual_then(mod, tag, third, manual=True):
    """國泰 14:20、14:25 一開跑就被擋（等重試）→ 14:27 手動 run（manual）→ 14:30 那輪重試的結果由 third() 決定 → 之後都正常"""
    sim = Sim(mod, lambda c, n: (0, "ok"), TMP / tag)
    base = mod.run_cmd
    def run(cmd, timeout):
        if cmd[0].startswith("cathay") and CLOCK.now.date() == MON.date() and \
                CLOCK.now.strftime("%H:%M") in ("14:20", "14:25", "14:30"):
            sim.runs.append((CLOCK.now.strftime("%m-%d %H:%M:%S"), cmd[0]))
            return (1, BLOCK_CATHAY) if CLOCK.now.minute != 30 else third()
        return base(cmd, timeout)
    mod.run_cmd = run
    sim.go(MON, hm(MON, "14:26"))
    if manual:
        CLOCK.now = hm(MON, "14:27")
        st = mod.load_state()
        mod.run_job(next(j for j in mod.DEFAULT_JOBS if j.key == "cathay_us"), st, [], use_git=False)
        mod.save_state(st)
    sim.go(hm(MON, "14:30").replace(second=22), hm(MON, "14:31"))     # 分開跑：跑 200 秒那次會把假時鐘往後推
    sim.go(hm(MON, "14:35").replace(second=22), MON + timedelta(days=1))
    return sim
def slow_blocked():
    CLOCK.now += timedelta(seconds=200)
    return 1, BLOCK_CATHAY
for tag, third, what in (("T1a", lambda: (1, REAL_FAIL), "程式自己的錯"), ("T1b", slow_blocked, "跑 200 秒才被擋")):
    s = manual_then(NEW, tag, third)
    done = s.state()["jobs"]["cathay_us"]["done"]["2026-12-07"]
    check(f"國泰 14:20、14:25 被擋 → 14:27 手動 run 成功 → 14:30 重試{what}：只算 1 次失敗（國泰連續 2 次才推）→ 不推播；"
          "14:20 這個時刻用完 2 次、18:30 照跑",
          s.pushes == [] and times(s.runs_of("cathay")) == ["14:20", "14:25", "14:27", "14:30", "18:30", "22:50"]
          and done.get("14:20") == 2 and done.get("18:30") == "ok",
          (times(s.runs_of("cathay")), done, [p[:3] for p in s.pushes]))
s = manual_then(NEW, "T1c", lambda: (1, REAL_FAIL), manual=False)
fails = [p for p in s.pushes if "失敗" in p[1]]
check("對照組（沒有手動 run）：14:20、14:25 被擋、14:30 程式自己的錯 → 照樣 14:30 推一則、附程式自己的錯（設計本意不變）",
      [p[0] for p in fails] == ["12-07 14:30:22"] and "ValueError: boom" in fails[0][2] and "不用處理" not in fails[0][2],
      [p[:3] for p in s.pushes])

# T2. 今天第 3 則（上限）剛好是「被 Windows 擋下、不用處理」，之後變成程式自己的錯：更正不受上限，照推
#     （舊問題：被上限擋掉 → 當天最後一則停在「不用處理」，程式真的壞了也不再通知；原始版最後一則是一般「失敗」）
def cap_then_real(cmd, now):
    if cmd[0] == "intraday_alert.py" and now.date() == MON.date():
        t = now.strftime("%H:%M")
        if t in ("09:00", "09:05", "09:10", "09:20", "09:25", "09:30", "09:55"):
            return 1, REAL_FAIL
        if t in ("09:40", "09:45", "09:50"):
            return 1, BLOCK_SINOPAC
    return 0, "ok"
s = Sim(NEW, cap_then_real, TMP / "T2").go(MON, hm(MON, "12:00"))
fails = [p for p in s.pushes if "失敗" in p[1] and "盤中警示" in p[1]]
rec = [p for p in s.pushes if "恢復" in p[1] and "盤中警示" in p[1]]
check("盤中警示：09:10、09:30 程式自己的錯（各推一則）、09:50 被擋（第 3 則「不用處理」）、09:55 程式自己的錯 → "
      "09:55 照推「更正：…要處理」（第 4 則），10:00 好了推「✅ 已恢復」",
      [p[0] for p in fails] == ["12-07 09:10:22", "12-07 09:30:22", "12-07 09:50:22", "12-07 09:55:22"]
      and "不用處理" in fails[2][2] and fails[3][2].startswith("更正：") and "ValueError: boom" in fails[3][2]
      and [p[0] for p in rec] == ["12-07 09:15:22", "12-07 09:35:22", "12-07 10:00:22"],
      [p[:3] for p in s.pushes])

# T3. 最後一次機會被擋：推播要說「今天這一份不會再自動補跑」，不能說「不用處理…排程會自動再試」
#     （舊問題：補跑時限、區間結束那一格永遠輪不到，卻還當作下一輪會再試）
f = block_when("intraday_alert", hm(MON, "13:20"), hm(MON, "13:31"), BLOCK_SINOPAC)
s = Sim(NEW, f, TMP / "T3a").go(MON, MON + timedelta(days=1, hours=10))
fails = [p for p in s.pushes if "失敗" in p[1] and "盤中警示" in p[1]]
body = fails[0][2] if fails else ""
check("盤中警示 13:20、13:25、13:30（最後一輪）被擋 → 13:30 推「今天這一份不會再自動補跑」、不說「排程會自動再試」；"
      "隔天 09:00 好了推「✅ 已恢復」",
      [p[0] for p in fails] == ["12-07 13:30:22"] and "不會再自動補跑" in body and "下一次排程時間會照常跑" in body
      and "排程會自動再試" not in body and "不用處理" not in body
      and [p[0] for p in s.pushes if "恢復" in p[1] and "盤中警示" in p[1]] == ["12-08 09:00:22"],
      [p[:3] for p in s.pushes])
f = block_when("intraday_alert", hm(MON, "13:15"), hm(MON, "13:26"), BLOCK_SINOPAC)
s = Sim(NEW, f, TMP / "T3b").go(MON, hm(MON, "14:00"))
fails = [p for p in s.pushes if "失敗" in p[1] and "盤中警示" in p[1]]
body = fails[0][2] if fails else ""
check("對照組：13:15、13:20、13:25 被擋 → 13:25 推的是「不用處理」（13:30 還有一輪），13:30 好了推「✅ 已恢復」",
      [p[0] for p in fails] == ["12-07 13:25:22"] and "不用處理" in body and "不會再自動補跑" not in body
      and [p[0] for p in s.pushes if "恢復" in p[1] and "盤中警示" in p[1]] == ["12-07 13:30:22"],
      [p[:3] for p in s.pushes])
f = block_when("morning_briefing", hm(MON, "10:15"), hm(MON, "10:16"), BLOCK_SINOPAC)
s = Sim(NEW, f, TMP / "T3c").go(MON, hm(MON, "12:00"), skip=lambda t: t < hm(MON, "10:15"))
mb = [p for p in s.pushes if "失敗" in p[1] and p[1].endswith("晨間摘要")]
body = mb[0][2] if mb else ""
check("電腦 10:15 才醒、晨間摘要（08:50，補跑到 10:20）一跑就被擋：只剩這一次機會 → 推「今天這一份不會再自動補跑」",
      times(s.runs_of("morning_briefing")) == ["10:15"] and [p[0] for p in mb] == ["12-07 10:15:22"]
      and "不會再自動補跑" in body and "排程會自動再試" not in body,
      (times(s.runs_of("morning_briefing")), [p[:3] for p in s.pushes]))

# T4. 更正推播：今天已經沒有時刻可以再跑 → 結尾不說「排程會自動再試」
def last_round_real(cmd, now):
    if cmd[0] == "intraday_alert.py" and now.date() == MON.date():
        if hm(MON, "13:15") <= now < hm(MON, "13:26"):
            return 1, BLOCK_SINOPAC
        if hm(MON, "13:30") <= now < hm(MON, "13:31"):
            return 1, REAL_FAIL
    return 0, "ok"
s = Sim(NEW, last_round_real, TMP / "T4").go(MON, hm(MON, "14:00"))
fails = [p for p in s.pushes if "失敗" in p[1] and "盤中警示" in p[1]]
body = fails[1][2] if len(fails) > 1 else ""
check("盤中警示 13:25 推「不用處理」、13:30（最後一輪）程式自己的錯 → 更正的結尾說「今天這一份不會再自動補跑了」",
      [p[0] for p in fails] == ["12-07 13:25:22", "12-07 13:30:22"] and body.startswith("更正：")
      and "今天這一份不會再自動補跑了" in body and "排程會自動再試" not in body and "ValueError: boom" in body,
      [p[:3] for p in s.pushes])

# T5. 設定檔的 jobs 被改成清單／字串：全部用內建值照跑（原始版每一輪都當掉、整個排程停擺）
for tag, bad in (("T5a", '{"jobs": []}'), ("T5b", '{"jobs": "亂寫"}')):
    s = Sim(NEW, lambda c, n: (0, "ok"), TMP / tag)
    NEW.CONFIG_FILE.write_text(bad, encoding="utf-8")
    buf = io.StringIO()
    try:
        s.go(hm(MON, "08:50").replace(second=22), hm(MON, "08:55"))
        with contextlib.redirect_stdout(buf):
            NEW.status()
        err = ""
    except Exception as e:
        err = f"{type(e).__name__}: {e}"
    check(f"設定檔 jobs＝{bad[9:-1]}：照內建時刻跑（晨間摘要 08:50 照跑）、記一行「看不懂」，status 也照印，不當掉",
          not err and times(s.runs_of("morning_briefing")) == ["08:50"] and any("jobs 看不懂" in l for l in s.logs)
          and "晨間摘要" in buf.getvalue(), (err, s.logs[:3]))

print("\n【18】第六輪審查找到的狀況（12-05 修正）")
# 改設定檔的情境各用一份新載入的模組：load_jobs 會直接改內建時刻表（正式執行每輪都是新的程序，沒差），不能影響別的情境
CFG1 = load(HERE / "local_runner.py", "lr_new_cfg1")
CFG2 = load(HERE / "local_runner.py", "lr_new_cfg2")

# T6. 每輪開頭結算被擋的時刻時推播：同一輪接著還要跑另一個等重試的時刻 → 要說「不用處理」（今天還會再跑）
#     （舊問題：用「現在＋5 分」判斷，把同一輪接著就跑的時刻算成不會再跑 → 說「今天不會再自動補跑」，幾秒後又跑、推「已恢復」）
f = block_when("taiex_ma", MON, hm(MON, "16:10"), BLOCK_SINOPAC)
s = Sim(NEW, f, TMP / "T6a").go(MON, hm(MON, "18:00"), skip=lambda t: hm(MON, "14:06") <= t < hm(MON, "15:05"))
fails = [p for p in s.pushes if "失敗" in p[1] and "大盤均線" in p[1]]
body = fails[0][2] if fails else ""
check("大盤均線（14:10、15:10）：電腦 14:06～15:05 睡著、之後一直被擋到 16:10 → 16:10 開頭結算 14:10 那個時刻，推的是"
      "「不用處理」（15:10 那個時刻同一輪接著就跑），接著跑成功推「✅ 已恢復」；跑完這一輪的暫存紀錄清掉",
      [p[0] for p in fails] == ["12-07 16:10:22"] and "不用處理" in body and "不會再自動補跑" not in body
      and [p[0] for p in s.pushes if "恢復" in p[1] and "大盤均線" in p[1]] == ["12-07 16:10:22"]
      and times(s.runs_of("taiex"))[-1:] == ["16:10"] and getattr(NEW, "_TICK", None) == {"t0": None, "sweeping": False},
      ([p[:3] for p in s.pushes], times(s.runs_of("taiex")), getattr(NEW, "_TICK", None)))
s = Sim(CFG1, block_when("taiex_ma", MON, hm(MON, "15:15"), BLOCK_SINOPAC), TMP / "T6b")
CFG1.CONFIG_FILE.write_text('{"jobs": {"taiex_ma": {"times": ["14:10", "14:15"]}}}', encoding="utf-8")
s.go(MON, hm(MON, "18:00"))
fails = [p for p in s.pushes if "失敗" in p[1] and "大盤均線" in p[1]]
body = fails[0][2] if fails else ""
check("設定檔把大盤均線改成 14:10、14:15（電腦沒睡），一直被擋到 15:15 → 15:15 推「不用處理」，同一輪跑 14:15 那個時刻成功、推「✅ 已恢復」",
      [p[0] for p in fails] == ["12-07 15:15:22"] and "不用處理" in body and "不會再自動補跑" not in body
      and [p[0] for p in s.pushes if "恢復" in p[1] and "大盤均線" in p[1]] == ["12-07 15:15:22"],
      [p[:3] for p in s.pushes])

# T7. 跑完工作才推播：「下一輪」從這一輪開始算（照排程格線，見【19】T11），不是推播當下＋5 分（這一輪已經跑掉的時間不能重複算）
#     （舊問題：一輪跑比較久、或設定檔時刻不是整 5 分 → 說「今天不會再自動補跑」，下一輪卻照跑）
def morning_slow_block(at_hm, secs):
    def f(cmd, now):
        if cmd[0] == "morning_briefing.py" and now.date() == MON.date() and now.strftime("%H:%M") == at_hm:
            CLOCK.now += timedelta(seconds=secs)          # 跑了 secs 秒才被擋（超過 120 秒 → 照原本規則算失敗）
            return 1, BLOCK_SINOPAC
        return 0, "ok"
    return f
s = Sim(CFG2, morning_slow_block("10:15", 130), TMP / "T7a")
CFG2.CONFIG_FILE.write_text('{"jobs": {"morning_briefing": {"times": ["08:52"]}}}', encoding="utf-8")
s.go(hm(MON, "10:15").replace(second=22), hm(MON, "10:16"))       # 電腦 10:15 才醒；分開跑：跑 130 秒那次會把假時鐘往後推
s.go(hm(MON, "10:20").replace(second=22), hm(MON, "12:00"))
mb = [p for p in s.pushes if "失敗" in p[1] and p[1].endswith("晨間摘要")]
body = mb[0][2] if mb else ""
check("設定檔把晨間摘要改成 08:52（補跑到 10:22），電腦 10:15 才醒、跑 130 秒才被擋 → 10:17:32 推「不用處理」"
      "（下一輪 10:20:22 還在時限內），10:20 照跑成功、推「✅ 已恢復」",
      [p[0] for p in mb] == ["12-07 10:17:32"] and "不用處理" in body and "不會再自動補跑" not in body
      and times(s.runs_of("morning_briefing")) == ["10:15", "10:20"]
      and [p[0] for p in s.pushes if "恢復" in p[1] and p[1].endswith("晨間摘要")] == ["12-07 10:20:22"],
      (times(s.runs_of("morning_briefing")), [p[:3] for p in s.pushes]))
s = Sim(NEW, morning_slow_block("10:10", 310), TMP / "T7b")
s.go(hm(MON, "10:10").replace(second=22), hm(MON, "10:11"))       # 電腦 10:10 才醒，這一輪跑到 10:15:32
s.go(hm(MON, "10:20").replace(second=22), hm(MON, "12:00"))       # 10:15:22 那輪被鎖擋掉（上一輪還在跑）
mb = [p for p in s.pushes if "失敗" in p[1] and p[1].endswith("晨間摘要")]
body = mb[0][2] if mb else ""
check("對照組：晨間摘要（08:50，補跑到 10:20）10:10 那輪跑 310 秒才被擋、10:15:32 推播 → 這一輪已經跑過下一格（10:15:20）："
      "電腦醒著的話那一格被鎖擋掉，但分不出是不是中途睡著（醒來會補叫，見【20】T14）→ 寧可推「不用處理」（原始版一律這樣說；"
      "之後確實沒再跑，是安全方向的說錯，12-05 第八輪起）",
      [p[0] for p in mb] == ["12-07 10:15:32"] and "不用處理" in body and "不會再自動補跑" not in body
      and times(s.runs_of("morning_briefing")) == ["10:10"],
      (times(s.runs_of("morning_briefing")), [p[:3] for p in s.pushes]))

# T8. 更正不佔每天 3 則的額度：同一天「被擋→程式自己的錯」（推不用處理＋更正）之後，再兩段程式自己的錯都要推
#     （舊問題：更正佔掉 1 則 → 第三段程式自己的錯被上限擋掉、沒人知道；原始版會推）
def three_episodes(cmd, now):
    if cmd[0] == "intraday_alert.py" and now.date() == MON.date():
        t = now.strftime("%H:%M")
        if t in ("09:00", "09:05", "09:10"):
            return 1, BLOCK_SINOPAC
        if t in ("09:15", "10:00", "10:05", "10:10", "11:00", "11:05", "11:10", "11:15"):
            return 1, REAL_FAIL
    return 0, "ok"
s = Sim(NEW, three_episodes, TMP / "T8").go(MON, hm(MON, "12:00"))
fails = [p for p in s.pushes if "失敗" in p[1] and "盤中警示" in p[1]]
check("盤中警示：09:00～09:10 被擋（推「不用處理」）→ 09:15 程式自己的錯（推更正）→ 好了；10:00～10:10、11:00～11:15 "
      "又兩段程式自己的錯 → 10:10、11:10 都推（跟原始版一樣），開頭那則一天還是最多 3 則",
      [p[0] for p in fails] == ["12-07 09:10:22", "12-07 09:15:22", "12-07 10:10:22", "12-07 11:10:22"]
      and "不用處理" in fails[0][2] and fails[1][2].startswith("更正：") and "ValueError: boom" in fails[3][2]
      and s.state()["jobs"]["intraday"].get("alert_count") == {"2026-12-07": 3},
      ([p[:3] for p in s.pushes], s.state()["jobs"]["intraday"].get("alert_count")))

# T9. 等重試中有人手動 run 成功，之後同一個時刻又被擋到期限：那是新的一串，要算一次失敗（不能被當成成功之前的濾掉）
#     （舊問題：沿用第一次被擋的時間 → 整串被濾掉；之後程式自己的錯只算 1 次，國泰連續 2 次才推 → 不推，原始版會推）
def manual_mid_wait(mod, tag):
    """國泰 14:20 一開跑就被擋 → 14:22 手動 run 成功 → 14:25～15:25 又一直被擋（到期限）→ 18:30 程式自己的錯 → 之後正常"""
    def f(cmd, now):
        if cmd[0].startswith("cathay") and now.date() == MON.date():
            if hm(MON, "14:20") <= now < hm(MON, "14:21") or hm(MON, "14:25") <= now < hm(MON, "15:30"):
                return 1, BLOCK_CATHAY
            if hm(MON, "18:30") <= now < hm(MON, "18:31"):
                return 1, REAL_FAIL
        return 0, "ok"
    sim = Sim(mod, f, TMP / tag)
    sim.go(MON, hm(MON, "14:21"))
    CLOCK.now = hm(MON, "14:22")
    st = mod.load_state()
    mod.run_job(next(j for j in mod.DEFAULT_JOBS if j.key == "cathay_us"), st, [], use_git=False)
    mod.save_state(st)
    sim.go(hm(MON, "14:25").replace(second=22), MON + timedelta(days=1))
    return sim
s, o = manual_mid_wait(NEW, "T9_new"), manual_mid_wait(OLD, "T9_old")
fails = [p for p in s.pushes if "失敗" in p[1]]
check("國泰 14:20 被擋 → 14:22 手動 run 成功 → 14:25～15:25 又被擋到期限 → 18:30 程式自己的錯：18:30 推一則附程式自己的錯"
      "（跟原始版同一時間）、18:35 好了推「✅ 已恢復」",
      [p[0] for p in fails] == ["12-07 18:30:22"] and "ValueError: boom" in fails[0][2] and "不用處理" not in fails[0][2]
      and [p[0] for p in s.pushes] == [p[0] for p in o.pushes] == ["12-07 18:30:22", "12-07 18:35:22"],
      ([p[:3] for p in s.pushes], [p[:3] for p in o.pushes]))

print("\n【19】第七輪審查找到的狀況（12-05 修正）")
CFG3 = load(HERE / "local_runner.py", "lr_new_cfg3")


def ticks_at(sim, lst):
    """照清單的時間叫 tick（可以不在 5 分鐘格線上：電腦醒來補叫、秒數飄）；上一輪還沒跑完（假時鐘已經超過）→ 被鎖擋掉"""
    CLOCK.now = lst[0]
    for t in lst:
        if CLOCK.now > t:
            continue
        CLOCK.now = t
        sim.mod.tick()
    return sim


def grid(a, b, sec=22):
    """a～b 之間每 5 分鐘一格（:22 秒，排程平常開跑的時間）"""
    out, t = [], a
    while t < b:
        out.append(t + timedelta(seconds=sec))
        t += timedelta(minutes=5)
    return out


def at_s(s, sec):
    return hm(MON, s) + timedelta(seconds=sec)


def full(lst):
    return [t[6:] for t in lst]


# T10. 等重試中有人手動 run 成功，同一個盤前時刻接著又被擋、下一輪就過 09:00：照原本規則算失敗，不能在盤中多跑一次
#      （舊問題：重新起算的那一筆沒看「下一輪就過了期限」→ 09:00 那輪又跑一次晨間摘要；原始版不會）
def manual_premarket(mod, tag, after):
    """晨間摘要 08:50 一開跑就被擋 → 08:52 手動 run 成功 → 08:55 又被擋 → 09:00 起的結果是 after"""
    def f(cmd, now):
        if cmd[0] == "morning_briefing.py" and now.date() == MON.date():
            if hm(MON, "08:50") <= now < hm(MON, "08:51") or hm(MON, "08:55") <= now < hm(MON, "09:00"):
                return 1, BLOCK_SINOPAC
            if now >= hm(MON, "09:00"):
                return after
        return 0, "ok"
    sim = Sim(mod, f, TMP / tag)
    sim.go(MON, hm(MON, "08:51"))
    CLOCK.now = hm(MON, "08:52")
    st = mod.load_state()
    mod.run_job(next(j for j in mod.DEFAULT_JOBS if j.key == "morning_briefing"), st, [], use_git=False)
    mod.save_state(st)
    sim.go(hm(MON, "08:55").replace(second=22), hm(MON, "12:00"))
    return sim
for tag, after, what in (("T10a", (0, "ok"), "09:00 起放行"), ("T10b", (1, REAL_FAIL), "09:00 起變成程式自己的錯")):
    s, o = manual_premarket(NEW, tag, after), manual_premarket(OLD, tag + "_old", after)
    mb = [p for p in s.pushes if p[1].endswith("晨間摘要")]
    body = mb[0][2] if mb else ""
    check(f"晨間摘要 08:50 被擋 → 08:52 手動 run 成功 → 08:55 又被擋（{what}）：跟原始版一樣只跑 08:50、08:52、08:55，"
          "09:00 盤中不多跑；08:55 推一則「今天這一份不會再自動補跑」（說對）",
          times(s.runs_of("morning")) == times(o.runs_of("morning")) == ["08:50", "08:52", "08:55"]
          and [p[0] for p in mb] == ["12-07 08:55:22"] and "失敗" in mb[0][1] and "不會再自動補跑" in body
          and "不用處理" not in body
          and s.state()["jobs"]["morning_briefing"]["done"]["2026-12-07"].get("08:50") == 2,
          (times(s.runs_of("morning")), times(o.runs_of("morning")), [p[:3] for p in s.pushes]))


# T11. 跑完工作才推播：下一輪照排程的格線（每 5 分的 :20 秒）估，不能用「這一輪開始＋5 分」
#      （舊問題：電腦醒來補叫的那一輪不在格線上、或下一輪晚幾秒才叫 → 說「今天這一份不會再自動補跑」，幾秒～幾分鐘後又跑）
def slow_until(prefix, until, sec):
    """prefix 開頭的程式在 until 之前被擋，每次跑 sec 秒（sec 可以是 {幾點幾分: 秒數}）"""
    def f(cmd, now):
        if cmd[0].startswith(prefix) and now.date() == MON.date() and now < until:
            CLOCK.now += timedelta(seconds=sec.get(now.strftime("%H:%M"), 3) if isinstance(sec, dict) else sec)
            return 1, BLOCK_SINOPAC
        return 0, "ok"
    return f
CASES = (
    ("T11a", NEW, slow_until("morning", at_s("10:15", 15), 3), [at_s("10:15", 8)] + grid(hm(MON, "10:15"), hm(MON, "10:40")),
     "morning", "晨間摘要", "12-07 10:15:11", ["10:15:08", "10:15:22"], "12-07 10:15:22", True,
     "晨間摘要（08:50，補跑到 10:20）：電腦醒來、排程 10:15:08 補叫一輪（不在格線上）一跑就被擋 → 推「不用處理」"
     "（10:15:22 那一格還會跑），10:15:22 跑成功、推「✅ 已恢復」"),
    ("T11b", NEW, slow_until("morning", hm(MON, "10:15"), 300.5),
     [at_s("10:10", 22), at_s("10:15", 25), at_s("10:20", 22), at_s("10:25", 22)],
     "morning", "晨間摘要", "12-07 10:15:22", ["10:10:22", "10:15:25"], "12-07 10:15:25", True,
     "晨間摘要：10:10:22 那輪跑 300.5 秒才被擋、10:15:22 推播，下一輪晚 3 秒（10:15:25）才叫、沒被鎖擋掉 → "
     "推「不用處理」，10:15:25 跑成功、推「✅ 已恢復」"),
    ("T11c", CFG3, slow_until("morning", hm(MON, "10:18"), 3), [at_s("10:17", 47)] + grid(hm(MON, "10:20"), hm(MON, "10:40")),
     "morning", "晨間摘要", "12-07 10:17:50", ["10:17:47", "10:20:22"], "12-07 10:20:22", True,
     "設定檔把晨間摘要改成 08:52（補跑到 10:22）：電腦醒來、10:17:47 補叫一輪被擋 → 推「不用處理」"
     "（10:20:22 那一格還在時限內），10:20:22 跑成功、推「✅ 已恢復」"),
    ("T11d", NEW, slow_until("intraday", at_s("13:30", 15), 3),
     [at_s("13:20", 22), at_s("13:25", 22), at_s("13:30", 10), at_s("13:30", 22), at_s("13:35", 22), at_s("13:40", 22)],
     "intraday", "盤中警示", "12-07 13:30:13", ["13:20:22", "13:25:22", "13:30:10"], None, False,
     "對照組：盤中警示 13:20、13:25 被擋，13:30:10 醒來補叫又被擋（13:30 這一段用掉了、13:35:22 已過區間）→ "
     "推「今天這一份不會再自動補跑」，之後確實沒再跑"),
    ("T11e", NEW, slow_until("intraday", hm(MON, "13:26"), {"13:25": 300.5}),
     [at_s("13:15", 22), at_s("13:20", 22), at_s("13:25", 22), at_s("13:30", 25), at_s("13:35", 22)],
     "intraday", "盤中警示", "12-07 13:30:22", ["13:15:22", "13:20:22", "13:25:22", "13:30:25"], "12-07 13:30:25", True,
     "盤中警示 13:15、13:20 被擋，13:25:22 那輪跑 300.5 秒才被擋、13:30:22 推播，下一輪晚 3 秒（13:30:25）才叫 → "
     "推「不用處理」（13:30 那一段還會跑），13:30:25 跑成功、推「✅ 已恢復」"),
)
for tag, mod, f, lst, prefix, label, push_at, run_at, rec_at, more, what in CASES:
    s = Sim(mod, f, TMP / tag)
    if mod is CFG3:
        CFG3.CONFIG_FILE.write_text('{"jobs": {"morning_briefing": {"times": ["08:52"]}}}', encoding="utf-8")
    ticks_at(s, lst)
    fails = [p for p in s.pushes if "失敗" in p[1] and label in p[1]]
    rec = [p[0] for p in s.pushes if "恢復" in p[1] and label in p[1]]
    body = fails[0][2] if fails else ""
    ok_words = (("不用處理" in body and "不會再自動補跑" not in body) if more
                else ("不會再自動補跑" in body and "不用處理" not in body))
    same_old = True
    if mod is NEW:                              # 跑的次數、時間跟原始版一樣（原始版不會說「不會再自動補跑」）
        o = ticks_at(Sim(OLD, f, TMP / (tag + "_old")), lst)
        same_old = full(o.runs_of(prefix)) == full(s.runs_of(prefix))
    check(what, [p[0] for p in fails] == [push_at] and ok_words and full(s.runs_of(prefix)) == run_at
          and rec == ([rec_at] if rec_at else []) and same_old,
          (full(s.runs_of(prefix)), [p[:3] for p in s.pushes], same_old))

print("\n【20】第八輪審查找到的狀況（12-05 修正）")


def in_market(lst):
    """執行時間清單裡落在盤中（09:00～13:35）的"""
    return [t for t in lst if "09:00" <= t[6:11] <= "13:35"]


# T12. 等重試中手動 run 成功、同一個盤前時刻又被擋（重新起算），之後電腦睡過 09:00：前面那一串試過的次數要算進去，
#      不能在盤中多跑（舊問題：結算時只算新那一串 → 只用了 1 次 → 醒來那一輪在盤中又跑一次；原始版不會）
def manual_then_sleep(mod, tag, wake, after):
    """持倉對帳 08:40 一開跑就被擋 → 08:42 手動 run 成功 → 08:45 又被擋 → 08:47 電腦睡著、wake 醒來補叫一輪 →
    之後照格線；09:00 起的結果是 after"""
    def f(cmd, now):
        if cmd[0] == "holdings_check.py" and now.date() == MON.date():
            if hm(MON, "08:40") <= now < hm(MON, "08:41") or hm(MON, "08:45") <= now < hm(MON, "08:46"):
                return 1, BLOCK_SINOPAC
            if now >= hm(MON, "09:00"):
                return after
        return 0, "ok"
    sim = Sim(mod, f, TMP / tag)
    sim.go(MON, hm(MON, "08:41"))
    CLOCK.now = hm(MON, "08:42")
    st = mod.load_state()
    mod.run_job(next(j for j in mod.DEFAULT_JOBS if j.key == "holdings_check"), st, [], use_git=False)
    mod.save_state(st)
    sim.go(hm(MON, "08:45").replace(second=22), hm(MON, "08:46"))
    nxt = wake.replace(second=0, microsecond=0) + timedelta(minutes=5 - wake.minute % 5)
    return ticks_at(sim, [wake] + grid(nxt, hm(MON, "12:00")))
for tag, wake, after, what in (("T12a", at_s("09:00", 40), (0, "ok"), "09:00:40 醒來、之後放行"),
                               ("T12b", at_s("09:05", 41), (1, REAL_FAIL), "09:05:41 醒來、之後變成程式自己的錯"),
                               ("T12c", at_s("10:39", 2), (0, "ok"), "10:39:02 醒來（補跑時限 10:40 前）、之後放行")):
    s, o = manual_then_sleep(NEW, tag, wake, after), manual_then_sleep(OLD, tag + "_old", wake, after)
    check(f"持倉對帳 08:40 被擋 → 08:42 手動 run 成功 → 08:45 又被擋 → 電腦睡著、{what}：跟原始版一樣只跑 08:40、08:42、"
          "08:45，盤中不多跑、不多推；這個時刻記成用完（2）",
          times(s.runs_of("holdings")) == times(o.runs_of("holdings")) == ["08:40", "08:42", "08:45"]
          and not in_market(s.runs_of("holdings")) and not s.pushes_of("持倉") and not o.pushes_of("持倉")
          and s.state()["jobs"]["holdings_check"]["done"]["2026-12-07"].get("08:40") == 2,
          (full(s.runs_of("holdings")), full(o.runs_of("holdings")), [p[:2] for p in s.pushes],
           s.state()["jobs"]["holdings_check"]["done"].get("2026-12-07")))


# T13. 等重試中的盤前時刻，同一輪前面的工作跑太久（晨間摘要卡到逾時）、輪到它時已經 09:00 → 不跑，下一輪結算
#      （舊問題：這一輪開頭算的到期清單照跑 → 盤中多跑一次持倉對帳；原始版兩次失敗就停了）
def slow_round(cmd, now):
    if now.date() == MON.date():
        if cmd[0] == "holdings_check.py" and hm(MON, "08:40") <= now < hm(MON, "09:00"):
            return 1, BLOCK_SINOPAC
        if cmd[0] == "morning_briefing.py" and hm(MON, "08:50") <= now < hm(MON, "08:51"):
            CLOCK.now += timedelta(seconds=601)
            return 124, "partial\n（超過 600 秒，已中止）"
    return 0, "ok"
s = ticks_at(Sim(NEW, slow_round, TMP / "T13"), grid(MON, hm(MON, "12:00")))
o = ticks_at(Sim(OLD, slow_round, TMP / "T13_old"), grid(MON, hm(MON, "12:00")))
check("持倉對帳 08:40、08:45 被擋（等重試）→ 08:50 那輪晨間摘要卡到逾時（跑到 09:00:23）、輪到持倉對帳時已經開盤 → 不跑、"
      "記一行；09:05 那輪結算成用完（2）。跟原始版一樣只跑 08:40、08:45，盤中不跑",
      times(s.runs_of("holdings")) == times(o.runs_of("holdings")) == ["08:40", "08:45"]
      and any("輪到它時已經過了 09:00" in l for l in s.logs)
      and s.state()["jobs"]["holdings_check"]["done"]["2026-12-07"].get("08:40") == 2,
      (full(s.runs_of("holdings")), full(o.runs_of("holdings")), [l for l in s.logs if "持倉" in l][:6]))


# T14. 這一輪跑到一半電腦睡著，醒來補叫的那一輪在這一輪結束後才發動（StartWhenAvailable）：推播不能說「不會再補跑」
#      （舊問題：照格線推下一格 → 10:20:20 已過時限 → 說「今天這一份不會再自動補跑」，9 秒後又跑、推「已恢復」）
def sleep_mid_round(cmd, now):
    if now.date() == MON.date():
        if cmd[0] == "intraday_alert.py" and at_s("10:05", 0) <= now < hm(MON, "10:06"):
            CLOCK.now = at_s("10:19", 28)                # 跑到一半電腦睡著，10:19:28 醒來
            return 0, "ok"
        if cmd[0] == "morning_briefing.py" and now < at_s("10:19", 35):
            CLOCK.now += timedelta(seconds=3)
            return 1, BLOCK_SINOPAC
    return 0, "ok"
lst = [at_s("10:05", 21), at_s("10:19", 40)] + grid(hm(MON, "10:20"), hm(MON, "11:00"))
s = ticks_at(Sim(NEW, sleep_mid_round, TMP / "T14"), lst)
o = ticks_at(Sim(OLD, sleep_mid_round, TMP / "T14_old"), lst)
mb = [p for p in s.pushes if "失敗" in p[1] and p[1].endswith("晨間摘要")]
body = mb[0][2] if mb else ""
check("電腦 10:05 開機（晨間摘要 08:50 補跑到 10:20）：10:05:21 那輪跑盤中警示時睡著、10:19:28 醒來，晨間摘要一跑就被擋 → "
      "10:19:31 推「不用處理」（不能說不會再補跑），10:19:40 排程補叫、跑成功推「✅ 已恢復」；跑的次數跟原始版一樣",
      [p[0] for p in mb] == ["12-07 10:19:31"] and "不用處理" in body and "不會再自動補跑" not in body
      and full(s.runs_of("morning")) == full(o.runs_of("morning")) == ["10:19:28", "10:19:40"]
      and [p[0] for p in s.pushes if "恢復" in p[1] and p[1].endswith("晨間摘要")] == ["12-07 10:19:40"],
      (full(s.runs_of("morning")), full(o.runs_of("morning")), [p[:3] for p in s.pushes]))

print("\n【21】第九輪審查找到的狀況（12-05 修正）")
CFG4, OCFG4 = load(HERE / "local_runner.py", "lr_new_cfg4"), load(TMP / "git_head" / "local_runner.py", "lr_old_cfg4")
CFG5 = load(HERE / "local_runner.py", "lr_new_cfg5")


# T15. 等重試的盤前時刻只被擋過 1 次、輪到它時已經開盤（同一輪前面的工作卡到逾時）：原始版這時會照跑第 2 次 → 照跑
#      （舊問題：一律不跑、下一輪結算 → 元大 08:25（補跑到 08:55）下一輪就過了時限，當天不再試，比原始版少試一次）
def yuanta_late(after):
    def f(cmd, now):
        if now.date() == MON.date():
            if cmd[0].startswith("yuanta"):
                return (1, BLOCK_SINOPAC) if now < hm(MON, "09:00") else after
            if cmd[0] == "morning_briefing.py" and hm(MON, "08:50") <= now < hm(MON, "08:51"):
                CLOCK.now += timedelta(seconds=601)
                return 124, "partial\n（超過 600 秒，已中止）"
        return 0, "ok"
    return f
lst = [at_s("08:45", 30)] + grid(hm(MON, "08:50"), hm(MON, "10:00"))
for tag, after, what in (("T15a", (0, "ok"), "09:00 放行"), ("T15b", (1, REAL_FAIL), "09:00 後程式自己的錯")):
    s = ticks_at(Sim(NEW, yuanta_late(after), TMP / tag), lst)
    o = ticks_at(Sim(OLD, yuanta_late(after), TMP / (tag + "_old")), lst)
    yf = [p for p in s.pushes if "銀行綜合對帳單" in p[1] and "恢復" not in p[1]]
    yo = [p for p in o.pushes if "銀行綜合對帳單" in p[1] and "恢復" not in p[1]]
    ok_state = s.state()["jobs"]["yuanta"]["done"]["2026-12-07"].get("08:25")
    check(f"電腦 08:45:30 才醒、元大 08:25 被擋 1 次（等重試）→ 08:50 那輪晨間摘要卡到逾時、輪到元大已經 09:00:23（{what}）："
          "跟原始版一樣在 09:00:23 再試第 2 次" + ("、同步成功" if after[0] == 0 else "、同一時間推附程式自己的錯"),
          full(s.runs_of("yuanta")) == full(o.runs_of("yuanta")) == ["08:45:30", "09:00:23"]
          and ((ok_state == "ok" and not yf) if after[0] == 0 else
               ([p[0] for p in yf] == [p[0] for p in yo] == ["12-07 09:00:23"] and "ValueError: boom" in yf[0][2])),
          (full(s.runs_of("yuanta")), full(o.runs_of("yuanta")), ok_state, [p[:3] for p in s.pushes],
           [p[:2] for p in o.pushes]))


# T16. 設定檔讓同一個工作有兩個盤前時刻：等重試的那個（已試滿）輪到時已經開盤，但這一輪本來就要跑另一個時刻 → 一起跑
#      （舊問題：拆開只跑另一個 → 那一串要等下一輪才結算，程式自己的錯推播晚 5 分鐘；接著關機的話當天整個沒推）
def two_premarket(cmd, now):
    if now.date() == MON.date():
        if cmd[0] == "holdings_check.py":
            return (1, BLOCK_SINOPAC) if now < hm(MON, "09:00") else (1, REAL_FAIL)
        if cmd[0] == "morning_briefing.py" and hm(MON, "08:50") <= now < hm(MON, "08:51"):
            return 1, REAL_FAIL
        if cmd[0] == "morning_briefing.py" and hm(MON, "08:55") <= now < hm(MON, "08:56"):
            CLOCK.now += timedelta(seconds=601)
            return 124, "partial\n（超過 600 秒，已中止）"
    return 0, "ok"
s = Sim(CFG4, two_premarket, TMP / "T16")
o = Sim(OCFG4, two_premarket, TMP / "T16_old")
for m in (CFG4, OCFG4):
    m.CONFIG_FILE.write_text('{"jobs": {"holdings_check": {"times": ["08:40", "08:55"]}}}', encoding="utf-8")
lst = grid(hm(MON, "08:30"), hm(MON, "10:00"))
ticks_at(s, lst)
ticks_at(o, lst)
hf = [p for p in s.pushes if "持倉對帳" in p[1] and "恢復" not in p[1]]
check("設定檔把持倉對帳改成 08:40、08:55：08:40 起被擋到 09:00（等重試）、之後程式自己的錯，08:55 那輪晨間摘要卡到 09:05:23 → "
      "持倉對帳兩個時刻一起跑、09:05:23 當場推附程式自己的錯（不拖到下一輪）；盤中跑的次數跟原始版一樣",
      [p[0] for p in hf] == ["12-07 09:05:23"] and "ValueError: boom" in hf[0][2]
      and in_market(s.runs_of("holdings")) == in_market(o.runs_of("holdings")) == ["12-07 09:05:23", "12-07 09:10:22"],
      ([p[:3] for p in s.pushes if "持倉" in p[1] or "持倉" in p[2]], full(s.runs_of("holdings")),
       full(o.runs_of("holdings"))))


# T17. 手動 run 被擋推播時，「下一次」從現在算（舊問題：現在＋5 分 → 等重試的時刻剛好在這 5 分鐘內到期，
#      就說「今天這一份不會再自動補跑」，但下一格排程其實還在期限內、照跑）
for tag, man in (("T17a", at_s("15:36", 25)), ("T17b", at_s("15:37", 30)), ("T17c", at_s("15:39", 50))):
    s = Sim(NEW, block_when("watchlist", hm(MON, "14:00"), hm(MON, "15:40"), BLOCK_SINOPAC), TMP / tag)
    s.go(hm(MON, "14:30").replace(second=22), hm(MON, "15:36"))
    CLOCK.now = man
    st = NEW.load_state()
    NEW.run_job(next(j for j in NEW.DEFAULT_JOBS if j.key == "watchlist"), st, [], use_git=False)
    NEW.save_state(st)
    s.go(hm(MON, "15:40").replace(second=22), hm(MON, "16:30"))
    wf = [p for p in s.pushes if "失敗" in p[1] and "觀察名單" in p[1]]
    body = wf[0][2] if wf else ""
    check(f"觀察名單 14:40 起一直被擋（等重試到 15:41:22）、{man:%H:%M:%S} 手動 run 也被擋 → 推「不用處理」（不能說不會再補跑）；"
          "15:40:22 排程照跑成功、推「✅ 已恢復」",
          [p[0] for p in wf] == [f"{man:%m-%d %H:%M:%S}"] and "不用處理" in body and "不會再自動補跑" not in body
          and "15:40" in times(s.runs_of("watchlist"))
          and [p[0] for p in s.pushes if "恢復" in p[1] and "觀察名單" in p[1]] == ["12-07 15:40:22"],
          ([p[:3] for p in s.pushes], times(s.runs_of("watchlist"))))


# T18. 每 N 分鐘型的區段沒對齊 5 分鐘格線（設定檔 every_min=7）：這一輪中途睡著、睡過的那一格還在這一段，
#      醒來補叫時已經進了下一段 → 照跑。推播不能說「不會再補跑」（舊問題：只看下一段之後那一格 13:35:20 → 已過區間 → 說不會再跑）
def em7_sleep(cmd, now):
    if cmd[0] == "intraday_alert.py" and now.date() == MON.date():
        if now < hm(MON, "13:25"):
            return 1, BLOCK_SINOPAC                 # 13:15、13:20 一跑就被擋（每 N 分鐘型照原本規則算失敗）
        if now < hm(MON, "13:26"):
            CLOCK.now = at_s("13:31", 52)           # 跑 10 秒後電腦睡著、13:31:50 醒來，再 2 秒被擋
            return 1, BLOCK_SINOPAC
    return 0, "ok"
s = Sim(CFG5, em7_sleep, TMP / "T18")
CFG5.CONFIG_FILE.write_text('{"jobs": {"intraday": {"every_min": 7, "window": ["09:00", "13:35"]}}}', encoding="utf-8")
ticks_at(s, [at_s("13:15", 21), at_s("13:20", 21), at_s("13:25", 21), at_s("13:32", 30), at_s("13:35", 21),
             at_s("13:40", 21)])
inf = [p for p in s.pushes if "失敗" in p[1] and "盤中警示" in p[1]]
body = inf[0][2] if inf else ""
check("設定檔盤中警示每 7 分鐘（09:00～13:35）：13:15、13:20 被擋，13:25:21 那輪跑到一半睡著（睡過 13:30:20）、13:31:52 被擋 → "
      "推「不用處理」（不能說不會再補跑）；13:32:30 醒來補叫（已進 13:32 那一段）照跑成功、推「✅ 已恢復」",
      [p[0] for p in inf] == ["12-07 13:31:52"] and "不用處理" in body and "不會再自動補跑" not in body
      and "13:32:30" in full(s.runs_of("intraday"))
      and [p[0] for p in s.pushes if "恢復" in p[1] and "盤中警示" in p[1]] == ["12-07 13:32:30"],
      ([p[:3] for p in s.pushes], full(s.runs_of("intraday"))))

# ════════════════════════════════════════════════════════════ 3. 新舊版隨機比對
print("\n【13】沒有被擋的日子：新舊版拿同一串隨機成敗跑 5 天，逐筆比對")
def rand_outcome(seed, p_fail, p_timeout=0.03):
    def f(cmd, now):
        h = hashlib.md5(f"{seed}|{cmd[0]}|{now.isoformat()}".encode()).hexdigest()
        r = int(h[:8], 16) / 0xFFFFFFFF
        if r < p_timeout:
            return 124, f"partial {h[:6]}\n（超過 600 秒，已中止）"
        if r < p_timeout + p_fail:
            return 1, f"Traceback (most recent call last):\n  File \"x.py\"\nValueError: boom {h[:6]}"
        return 0, f"ok {h[:6]}"
    return f

THU = datetime(2026, 12, 3, 0, 0, 22)            # 週四起跑 5 天（含週末）
same = 0
total = 0
for seed in range(24):
    p = (0.05, 0.2, 0.5)[seed % 3]
    f = rand_outcome(seed, p)
    s = Sim(NEW, f, TMP / "R_new").go(THU, THU + timedelta(days=5))
    o = Sim(OLD, f, TMP / "R_old").go(THU, THU + timedelta(days=5))
    total += 1
    if s.runs == o.runs and s.pushes == o.pushes and s.logs == o.logs and s.state() == o.state():
        same += 1
    elif len(FAILS) < 50:
        diff = next((i for i, (a, b) in enumerate(zip(s.logs, o.logs)) if a != b), None)
        print(f"    seed {seed}: 不同，第一個不同的紀錄：\n      新 {s.logs[diff] if diff is not None else '-'}"
              f"\n      舊 {o.logs[diff] if diff is not None else '-'}")
check(f"{total} 組隨機情境（失敗率 5%／20%／50%）新舊版完全相同：{same}/{total}", same == total)

shutil.rmtree(TMP, ignore_errors=True)
print("\n" + ("全部通過 ✅" if not FAILS else f"有 {len(FAILS)} 項沒過 ❌：" + "；".join(FAILS)))
sys.exit(1 if FAILS else 0)
