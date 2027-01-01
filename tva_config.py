"""這台電腦自己的設定（config.json，不上傳）：埠號、要不要開遠端連線、資料庫備份、GitHub 程式碼備份。

安裝腳本會寫這個檔；網頁「設定」也可以改。沒有檔案就用預設值。
這個模組不依賴其他 tva_ 模組，守護程式（taco_watchdog.pyw）也能直接讀 config.json。
"""
from __future__ import annotations

import copy
import json
import os
import threading
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
FILE = HERE / "config.json"
LOCK = threading.RLock()
DEFAULT = {
    "lang": "",                   # 系統匣選單和通知的語言：zh／en；空白＝看 Windows 的顯示語言
    "output_lang": "zh",          # 摘要、報告、問答寫成什麼語言：zh／en（點名紀錄固定中文）
    "port": 8765,                 # 網頁介面的埠號（改了要重新啟動 TACO）
    "remote_enabled": True,       # 啟動時用 Tailscale 開遠端連線（沒裝 Tailscale 就不會開）
    "db_backup": {"folder": "", "skip_frames": False, "auto": False, "time": "03:30", "last": "", "last_result": "", "last_auto_day": ""},
    "code_backup": {"repo": "", "auto": False, "time": "03:00", "last": "", "last_result": "", "last_auto_day": "",
                    "check": []},
    # 個人專屬設定：預設全部關閉。只有在自己電腦的 config.json 寫了才會生效，不會跟著程式碼到別人的電腦。
    "personal": {
        # 不跑分析的時段（設定 → 執行時段）：預設關閉＝全天都分析。days：0＝週一…6＝週日；skip_holidays：台股休市日不暫停
        "quiet": {"enabled": False, "days": [0, 1, 2, 3, 4, 5, 6], "from": "05:50", "to": "07:50", "skip_holidays": False, "reason": ""},
        "idle": {"enabled": False, "minutes": 5},  # 電腦閒置（滑鼠鍵盤沒動）這麼多分鐘才分析；預設關閉
        # Ollama 定時檢查：watch 開啟＝每分鐘看一次，沒開就啟動（關閉時只在分析需要時才啟動）。
        # 有另一個程式也會負責啟動它時，填那個程式的埠號：它開著就先讓它啟動，等 yield_seconds 秒還沒好才由 TACO 啟動
        "ollama": {"watch": False, "yield_port": 0, "yield_seconds": 120},
        "backfill": {"field": "", "from": "", "to": "", "started": "", "range_note": "", "note": ""},  # 要統計進度的回補範圍
        "outbox": False,          # 頻道完成、每 100 集時寫「通知待送.json」給其他程式讀
        "hosts": {},              # 頻道名稱 → 主持人名單（點名紀錄判斷說話者用）
    },
}
_GOOD: dict = {}                  # 最近一次成功讀到的內容；讀檔瞬間失敗時用它，不會誤退回預設值


def _merge(base: dict, over: dict) -> dict:
    out = dict(base)
    for k, v in (over or {}).items():
        out[k] = _merge(base[k], v) if isinstance(v, dict) and isinstance(base.get(k), dict) else v
    return out


def load() -> dict:
    with LOCK:
        if FILE.exists() or _GOOD:
            for _ in range(5):
                try:
                    data = json.loads(FILE.read_text(encoding="utf-8-sig"))
                    _GOOD.clear()
                    _GOOD.update(data)
                    break
                except Exception:
                    time.sleep(0.05)
        return _merge(DEFAULT, copy.deepcopy(_GOOD))


def personal(key: str):
    return load()["personal"][key]


def save(patch: dict) -> dict:
    with LOCK:
        cfg = _merge(load(), patch)
        tmp = FILE.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(cfg, ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(tmp, FILE)
        return cfg


def port() -> int:
    try:
        p = int(load().get("port") or 8765)
        return p if 1024 <= p <= 65535 else 8765
    except Exception:
        return 8765


def valid_time(s: str, default: str) -> str:
    import re
    m = re.fullmatch(r"(\d{1,2}):(\d{2})", str(s or "").strip())
    if m and int(m.group(1)) < 24 and int(m.group(2)) < 60:
        return f"{int(m.group(1)):02d}:{m.group(2)}"
    return default
