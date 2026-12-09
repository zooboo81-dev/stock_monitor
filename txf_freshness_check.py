"""TXF 訊號新鮮度檢查 — 週一～五 14:20 排程跑（StockMonitor-TxfFreshness）

看 txf-backtest/data/scoreboard_log.txt 今天有沒有「收盤後」跑出來的那一行。沒有 → 推播「TXF 訊號今日未更新」。

2026-11-27 改：
  · 只認今天 13:45（收盤）以後跑的那一行。早上開機時記分板也會跑一次（盤中暫定值），
    以前那一行就算「今天跑過了」，14:00 那次失敗也不會警告。
  · 記分板被 Windows 擋下時會自己重試，最久約 25 分鐘（txf-backtest/sac_retry.py），14:20 可能還在重試：
    它寫的狀態檔顯示「執行中」就先等，最多等 30 分鐘再判斷。
  · 警告裡寫出最可能的原因（沒跑／被 Windows 擋到放棄／其他錯誤）。

2026-12-09 改（老闆「好，減成一則」）：記分板被 Windows 擋到放棄的日子，期交所備援（txf-backtest/backup_scoreboard.py，
  14:25 起每 10 分鐘）會接手、自己推結論（做不出來它也會自己推失敗通知）。所以「被擋到放棄」時先等備援接手，最多等 12 分鐘：
  備援紀錄（backup_log.txt）出現今天「做備援」那一行，或記分板紀錄已經有今天收盤後那一行 → 不推這一則；
  等不到（備援排程沒跑）→ 照舊推，並寫明備援也沒接手。其他原因（沒跑、出錯、逾時）照舊馬上推。

手動：py -3 -X utf8 txf_freshness_check.py          照常判斷（沒更新會推播）
      py -3 -X utf8 txf_freshness_check.py --dry    只印判斷結果，不推播、不等待
      py -3 -X utf8 txf_freshness_check.py --selftest
"""
from __future__ import annotations

import json
import os
import re
import sys
import time
from datetime import date, datetime, timedelta
from pathlib import Path

os.chdir(Path(__file__).resolve().parent)

for _s in ("stdout", "stderr"):
    if getattr(sys, _s) is None:
        setattr(sys, _s, open(os.devnull, "w", encoding="utf-8"))

TXF_DIR = Path("C:/Users/zoobo/txf-backtest/data")
TXF_LOG = TXF_DIR / "scoreboard_log.txt"
RETRY_STATUS = TXF_DIR / "sac_retry_status.json"      # 記分板每次執行的紀錄（sac_retry.py 寫）
AFTER_CLOSE = "13:45"                                  # 這個時間以後跑的才算收盤後的正式訊號
WAIT_MAX_MIN = 30                                      # 記分板還在重試時最多等幾分鐘
RUNNING_STALE_MIN = 35                                 # 「執行中」超過這麼久沒結束＝那次死掉了，不等
BACKUP_LOG = TXF_DIR / "backup_log.txt"               # 期交所備援的工作紀錄（backup_scoreboard.py 寫）
BACKUP_WAIT_MIN = 12                                   # 被擋到放棄後，最多等備援幾分鐘（它每 10 分鐘跑一輪）
BACKUP_TOOK = ("→ 做備援", "備援完成")                  # 備援紀錄今天的行有「→ 做備援」，或「備援完成：今天」＝今天它接手了（補過去某一天的不算）
LINE_RE = re.compile(r"(\d{4}-\d{2}-\d{2})\s+(\d{2}:\d{2})\s+資料(\d{4}-\d{2}-\d{2})")


def after_close_runs(text: str, day: str) -> list[str]:
    """今天收盤後跑出來的那幾行的執行時間（HH:MM）。"""
    out = []
    for line in text.splitlines():
        m = LINE_RE.match(line)
        if m and m.group(1) == day and m.group(2) >= AFTER_CLOSE:
            out.append(m.group(2))
    return out


def latest_run_day(text: str) -> str | None:
    days = [m.group(1) for m in (LINE_RE.match(x) for x in text.splitlines()) if m]
    return max(days) if days else None


def today_runs(status: dict, day: str) -> list[dict]:
    return [r for r in status.get("runs", []) if isinstance(r, dict) and str(r.get("started_at", "")).startswith(day)]


def still_running(status: dict, now: datetime) -> bool:
    for r in today_runs(status, f"{now:%Y-%m-%d}"):
        try:
            start = datetime.fromisoformat(r["started_at"])
        except (KeyError, TypeError, ValueError):
            continue
        if r.get("state") == "running" and timedelta(0) <= now - start < timedelta(minutes=RUNNING_STALE_MIN):
            return True
    return False


def reason(status: dict, day: str) -> str:
    """最可能的原因（白話）。"""
    runs = [r for r in today_runs(status, day) if str(r.get("started_at", ""))[11:16] >= "13:30"]
    if not runs:
        return "記分板 14:00 沒有跑（桌機沒開、排程沒觸發）"
    last = runs[-1]
    return {
        "gave_up": f"被 Windows 智慧型應用程式控制擋下，記分板自己重試了 {last.get('blocked', '?')} 次還是過不了",
        "timeout": "記分板跑太久被中止（永豐連線很慢？）",
        "error": "記分板有跑但出錯（多半是永豐 API 登入或抓資料失敗）",
        "running": "記分板跑到一半就停了（可能被關掉）",
        "ok": "記分板顯示跑完了，但紀錄沒寫進去",
    }.get(last.get("state"), "原因不明")


def gave_up_today(status: dict, day: str) -> bool:
    """今天下午那次（13:30 以後開始的最後一次）是不是被 Windows 擋到放棄。"""
    runs = [r for r in today_runs(status, day) if str(r.get("started_at", ""))[11:16] >= "13:30"]
    return bool(runs) and runs[-1].get("state") == "gave_up"


def backup_took_over(backup_text: str, day: str) -> bool:
    """備援的工作紀錄裡，今天有沒有「接手」的那一行。"""
    return any(line.startswith(day) and (BACKUP_TOOK[0] in line or f"{BACKUP_TOOK[1]}：{day}" in line)
               for line in backup_text.splitlines())


def read_text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except Exception:
        return ""


def read_status() -> dict:
    try:
        data = json.loads(RETRY_STATUS.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def selftest() -> int:
    ok = True

    def check(name, cond):
        nonlocal ok
        ok = ok and bool(cond)
        print(("  OK   " if cond else "  FAIL ") + name)

    log = ("2026-11-26 14:00  資料2026-11-26  【出場訊號】  收39,455\n"
           "2026-11-27 09:41  資料2026-11-27  【偏空】  收39,100\n")
    check("只有早上開機那次（盤中）→ 不算今天收盤後跑過", after_close_runs(log, "2026-11-27") == [])
    check("14:00 那次有跑 → 算", after_close_runs(log + "2026-11-27 14:00  資料2026-11-27  【出場訊號】  收39,363\n",
                                              "2026-11-27") == ["14:00"])
    check("晚上手動補跑（19:56）也算", after_close_runs(log + "2026-11-27 19:56  資料2026-11-27  【出場訊號】  收39,363\n",
                                                 "2026-11-27") == ["19:56"])
    check("休市日（資料日期是前一天）只要收盤後有跑就算，不誤報",
          after_close_runs("2026-12-25 14:00  資料2026-12-24  【偏空】  收39,000\n", "2026-12-25") == ["14:00"])
    now = datetime(2026, 11, 27, 14, 20)
    st_run = {"runs": [{"started_at": "2026-11-27T14:00:00", "state": "running", "blocked": 3}]}
    check("記分板還在重試 → 要等", still_running(st_run, now))
    check("「執行中」超過 35 分鐘 → 不等", not still_running(st_run, now + timedelta(minutes=20)))
    check("昨天的「執行中」不算", not still_running({"runs": [{"started_at": "2026-11-26T14:00:00", "state": "running"}]}, now))
    gave = {"runs": [{"started_at": "2026-11-27T09:41:00", "state": "ok"},
                     {"started_at": "2026-11-27T14:00:00", "state": "gave_up", "blocked": 28}]}
    check("原因：重試到放棄 → 寫被 Windows 擋、重試幾次", "重試了 28 次" in reason(gave, "2026-11-27"))
    check("原因：只有早上那次、14:00 沒跑 → 寫桌機沒開",
          "沒有跑" in reason({"runs": [{"started_at": "2026-11-27T09:41:00", "state": "ok"}]}, "2026-11-27"))
    check("原因：出錯 → 寫永豐 API", "永豐" in reason({"runs": [{"started_at": "2026-11-27T14:00:00", "state": "error"}]},
                                                 "2026-11-27"))
    check("狀態檔沒有或壞掉 → 不會當掉", reason({}, "2026-11-27") and not still_running({"runs": ["壞"]}, now))
    check("今天下午那次被擋到放棄 → 是", gave_up_today(gave, "2026-11-27"))
    check("早上那次放棄、下午沒跑 → 不是（照舊馬上推）",
          not gave_up_today({"runs": [{"started_at": "2026-11-27T09:41:00", "state": "gave_up"}]}, "2026-11-27"))
    check("下午先放棄、之後補跑出錯 → 不是（看最後一次）",
          not gave_up_today({"runs": gave["runs"] + [{"started_at": "2026-11-27T15:00:00", "state": "error"}]}, "2026-11-27"))
    check("昨天的放棄不算今天、狀態檔壞掉不算", not gave_up_today(gave, "2026-11-28") and not gave_up_today({}, "2026-11-27")
          and not gave_up_today({"runs": ["壞"]}, "2026-11-27"))
    bl = ("2026-11-26 14:25:00  正式記分板今天被 Windows 擋到放棄（被擋 29 次）→ 做備援\n"
          "2026-11-27 00:07:55  正式紀錄：補上 2026-11-26 備援那一行（【觀望】）\n")
    check("備援紀錄只有昨天接手、今天只有補寫紀錄 → 今天不算接手", not backup_took_over(bl, "2026-11-27"))
    check("備援紀錄有今天「做備援」→ 接手了",
          backup_took_over(bl + "2026-11-27 14:25:00  正式記分板今天被 Windows 擋到放棄（被擋 29 次）→ 做備援\n", "2026-11-27"))
    check("備援紀錄有今天「備援完成」→ 接手了", backup_took_over(bl + "2026-11-27 14:45:08  備援完成：2026-11-27 偏空 收 38,633\n", "2026-11-27"))
    check("今天凌晨手動補前一天留下的「備援完成：前一天」→ 不算今天接手（2026-12-08 02:07 真的有這種行）",
          not backup_took_over(bl + "2026-11-27 02:07:35  備援完成：2026-11-26 觀望 收 38,887\n", "2026-11-27"))
    check("備援紀錄讀不到（空的）→ 沒接手", not backup_took_over("", "2026-11-27"))
    check("備援補進記分板紀錄的那一行，算今天收盤後跑過",
          after_close_runs("2026-11-27 14:45  資料2026-11-27  【偏空】  收38,633  〔備援：期交所日線〕\n", "2026-11-27") == ["14:45"])
    print("全部通過" if ok else "有項目沒過")
    return 0 if ok else 1


def main():
    if "--selftest" in sys.argv:
        return selftest()
    dry = "--dry" in sys.argv
    today = date.today().isoformat()
    if date.today().weekday() >= 5:                     # 週末不檢查
        return 0

    waited = 0
    while not dry and still_running(read_status(), datetime.now()) and waited < WAIT_MAX_MIN * 60:
        time.sleep(30)
        waited += 30

    text = read_text(TXF_LOG)
    runs = after_close_runs(text, today)
    if runs:
        print(f"✅ TXF 今日收盤後已跑過（{today} {runs[-1]}）")
        return 0

    status = read_status()
    why = reason(status, today)
    if gave_up_today(status, today):                    # 被擋到放棄：期交所備援會接手，先等它（它自己會推結論或失敗通知）
        waited = 0
        while True:
            if backup_took_over(read_text(BACKUP_LOG), today) or after_close_runs(read_text(TXF_LOG), today):
                print(f"✅ TXF 今天被 Windows 擋到放棄，期交所備援已接手（{today}）：這一則不推")
                return 0
            if dry or waited >= BACKUP_WAIT_MIN * 60:
                break
            time.sleep(30)
            waited += 30
        why += f"；期交所備援等了 {BACKUP_WAIT_MIN} 分鐘也沒有接手（備援排程 TXF-Scoreboard-Backup 可能沒在跑）"
    latest = latest_run_day(text)
    title = "⚠️ TXF 訊號今日未更新"
    body = (
        f"📅 今日 {today}\n"
        f"最後一次跑 {latest or '無紀錄'}（今天收盤後那次沒有）\n\n"
        f"最可能的原因：{why}\n"
        "細節：txf-backtest\\data\\error_log.txt\n\n"
        "💡 動作：補跑 Start-ScheduledTask TXF-Scoreboard（或雙擊 start_scoreboard.bat）\n"
        "或先參考儀表板的 TAIEX MA 訊號替代"
    )
    if dry:
        print(f"[不推播] {title}\n{body}")
        return 0
    try:
        import telegram_notify
        ok = telegram_notify.send(title, body)
        print(f"⚠️ 已推送警告：{'成功' if ok else '失敗'}")
    except Exception as e:
        print(f"❌ 推送錯誤：{e}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
