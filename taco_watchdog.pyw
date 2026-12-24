"""TACO 守護程式：由 Windows 排程「TACO 自動重開」每 3 分鐘執行一次。
TACO 網頁（127.0.0.1，埠號看 config.json，預設 8765）沒回應 → 隔 30 秒再試一次 → 還是沒回應就結束殘留的 TACO 程序並重開。
剛啟動不到 3 分鐘的 TACO 不動它（可能還在啟動中）。紀錄寫在 taco_watchdog.log。
開關在 TACO「設定 → 自動重開」（存在 watchdog.json，沒有檔案＝開啟）。
"""
import json
import subprocess
import time
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
LNK = HERE / "TACO.lnk"
LOG = HERE / "taco_watchdog.log"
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


def enabled() -> bool:
    """TACO 設定頁的「自動重開」開關（watchdog.json），沒有檔案＝開啟"""
    try:
        return bool(json.loads((HERE / "watchdog.json").read_text(encoding="utf-8")).get("enabled", True))
    except Exception:
        return True


def main() -> None:
    if not enabled() or alive():
        return
    procs = taco_procs()
    if any(p["age"] < 180 for p in procs):
        return  # 剛啟動，還在載入
    time.sleep(30)
    if not enabled() or alive():
        return
    procs = taco_procs()
    if any(p["age"] < 180 for p in procs):
        return
    if procs:
        log(f"TACO 沒有回應，結束卡住的程序 {[p['id'] for p in procs]}")
        for p in procs:
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(p["id"])], capture_output=True, creationflags=NOWIN)
    else:
        log("TACO 沒在執行")
    for name in ("tva_crv.exe", "crv.exe"):  # 殘留的辨識程序
        subprocess.run(["taskkill", "/F", "/IM", name], capture_output=True, creationflags=NOWIN)
    time.sleep(2)
    subprocess.Popen(["explorer.exe", str(LNK)], creationflags=NOWIN)  # 透過檔案總管啟動，不綁在排程底下
    for _ in range(12):
        time.sleep(10)
        if alive():
            log("已自動重開 TACO")
            return
    log("已嘗試重開，但 2 分鐘內還沒回應")


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        log(f"守護程式錯誤：{e!r}")
