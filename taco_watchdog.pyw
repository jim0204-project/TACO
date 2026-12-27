"""TACO 守護程式：由 Windows 排程「TACO 自動重開」每 3 分鐘執行一次。
TACO 網頁（127.0.0.1，埠號看 config.json，預設 8765）沒回應 → 隔 30 秒再試一次 → 還是沒回應就結束殘留的 TACO 程序並重開。
剛啟動不到 3 分鐘的 TACO 不動它（可能還在啟動中）。紀錄寫在 taco_watchdog.log。
開關在 TACO「設定 → 系統」（存在 watchdog.json，沒有檔案＝都開啟）：
  boot    開機（登入 Windows）後自動啟動：這次登入後 TACO 還沒開過
  enabled 當掉自動重開：這次登入後開過，但現在沒回應
加上 --install 執行＝建立 Windows 排程（安裝程式和設定頁會用）。
"""
import json
import os
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path
from xml.sax.saxutils import escape

HERE = Path(__file__).resolve().parent
LNK = HERE / "TACO.lnk"
LOG = HERE / "taco_watchdog.log"
TASK = "TACO 自動重開"
try:  # 埠號跟著 config.json（安裝時或設定頁可改）
    PORT = int(json.loads((HERE / "config.json").read_text(encoding="utf-8-sig")).get("port") or 8765)
except Exception:
    PORT = 8765
URL = f"http://127.0.0.1:{PORT}/"
NOWIN = 0x08000000  # CREATE_NO_WINDOW


def log(msg: str) -> None:
    with LOG.open("a", encoding="utf-8") as f:
        f.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {msg}\n")


def alive() -> bool:
    try:
        with urllib.request.urlopen(URL, timeout=20) as r:
            return r.status == 200
    except Exception:
        return False


def taco_procs() -> list[dict]:
    """正在跑 app.py 的程序（含啟動多久了）"""
    ps = ("Get-CimInstance Win32_Process | Where-Object { $_.Name -like 'python*' -and $_.CommandLine -like '*" + HERE.name.replace("'", "''") + "*app.py*' } | "
          "ForEach-Object { @{id=$_.ProcessId; age=((Get-Date) - $_.CreationDate).TotalSeconds} } | ConvertTo-Json -Compress")
    out = subprocess.run(["powershell", "-NoProfile", "-Command", ps], capture_output=True, text=True,
                         creationflags=NOWIN, timeout=60).stdout.strip()
    if not out:
        return []
    d = json.loads(out)
    return d if isinstance(d, list) else [d]


def switch(key: str) -> bool:
    """TACO 設定頁的開關（watchdog.json），沒有檔案或沒有這一項＝開啟"""
    try:
        return bool(json.loads((HERE / "watchdog.json").read_text(encoding="utf-8")).get(key, True))
    except Exception:
        return True


def logon_time() -> float:
    """這次登入 Windows 的時間；查不到回傳 0。不用開機時間：Windows 的「快速啟動」關機後不會重算"""
    ps = ("$s=(Get-Process -Id $PID).SessionId; $w=Get-CimInstance Win32_Process -Filter \"Name='winlogon.exe' AND SessionId=$s\"; "
          "([DateTimeOffset]$w.CreationDate).ToUnixTimeSeconds()")
    try:
        return float(subprocess.run(["powershell", "-NoProfile", "-Command", ps], capture_output=True, text=True,
                                    creationflags=NOWIN, timeout=60).stdout.strip())
    except Exception:
        return 0.0


def first_since_logon() -> bool:
    """這次登入後 TACO 還沒開過（tva_app.log 一啟動就會寫）"""
    try:
        return (HERE / "tva_app.log").stat().st_mtime < logon_time()
    except OSError:
        return True


def install(name: str = TASK) -> bool:
    """建立每 3 分鐘檢查一次的 Windows 排程，用電池時也會跑；不需要系統管理員權限"""
    exe = HERE / ".venv" / "Scripts" / "pythonw.exe"
    xml = f"""<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo><Description>每 3 分鐘檢查 TACO：開機後自動啟動、當掉自動重開。開關在 TACO 的「設定 → 系統」。</Description></RegistrationInfo>
  <Triggers><TimeTrigger><StartBoundary>2026-01-01T00:00:00</StartBoundary><Repetition><Interval>PT3M</Interval></Repetition></TimeTrigger></Triggers>
  <Settings><MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy><DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries><StartWhenAvailable>true</StartWhenAvailable><ExecutionTimeLimit>PT5M</ExecutionTimeLimit></Settings>
  <Actions><Exec><Command>{escape(str(exe))}</Command><Arguments>"{escape(str(HERE / 'taco_watchdog.pyw'))}"</Arguments>
    <WorkingDirectory>{escape(str(HERE))}</WorkingDirectory></Exec></Actions>
</Task>"""
    fd, f = tempfile.mkstemp(suffix=".xml")
    os.close(fd)
    try:
        Path(f).write_text(xml, encoding="utf-16")
        r = subprocess.run(["schtasks", "/Create", "/TN", name, "/XML", f, "/F"], capture_output=True, creationflags=NOWIN)
        return r.returncode == 0
    finally:
        os.unlink(f)


def main() -> None:
    if not (switch("boot") or switch("enabled")) or alive():
        return
    first = first_since_logon()
    key = "boot" if first else "enabled"
    if not switch(key):
        return
    procs = taco_procs()
    if any(p["age"] < 180 for p in procs):
        return  # 剛啟動，還在載入
    time.sleep(30)
    if not switch(key) or alive():
        return
    procs = taco_procs()
    if any(p["age"] < 180 for p in procs):
        return
    if procs:
        log(f"TACO 沒有回應，結束卡住的程序 {[p['id'] for p in procs]}")
        for p in procs:
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(p["id"])], capture_output=True, creationflags=NOWIN)
    else:
        log("開機後 TACO 還沒啟動" if first else "TACO 沒在執行")
    for name in ("tva_crv.exe", "crv.exe"):  # 殘留的辨識程序
        subprocess.run(["taskkill", "/F", "/IM", name], capture_output=True, creationflags=NOWIN)
    time.sleep(2)
    subprocess.Popen(["explorer.exe", str(LNK)], creationflags=NOWIN)  # 透過檔案總管啟動，不綁在排程底下
    for _ in range(12):
        time.sleep(10)
        if alive():
            log("已自動啟動 TACO" if first else "已自動重開 TACO")
            return
    log("已嘗試重開，但 2 分鐘內還沒回應")


if __name__ == "__main__":
    if "--install" in sys.argv:
        sys.exit(0 if install() else 1)
    try:
        main()
    except Exception as e:
        log(f"守護程式錯誤：{e!r}")
