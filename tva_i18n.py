"""系統匣選單和 Windows 通知的語言（網頁介面的語言在 static/i18n.js）。

語言存在 config.json 的 lang（zh／en），沒設定就看 Windows 的顯示語言。對照表跟網頁共用 static/en.json。
"""
from __future__ import annotations

import ctypes
import json
import re

import tva_config as config

_EN: dict = {}


def lang() -> str:
    v = config.load().get("lang")
    if v in ("zh", "en"):
        return v
    try:
        return "zh" if ctypes.windll.kernel32.GetUserDefaultUILanguage() & 0x3FF == 0x04 else "en"
    except Exception:
        return "zh"


def T(s: str) -> str:
    """選英文時回傳英文；沒有收錄就回傳原文"""
    if lang() != "en" or not s:
        return s
    if not _EN:
        try:
            _EN.update(json.loads((config.HERE / "static" / "en.json").read_text(encoding="utf-8")))
        except Exception:
            return s
    if s in _EN:
        return _EN[s]
    for k, v in _EN.items():
        if "{}" in k and len(k) > 6:
            m = re.fullmatch("(.*?)".join(map(re.escape, k.split("{}"))), s, re.S)
            if m:
                it = iter(m.groups())
                return re.sub(r"\{(\d?)\}", lambda x: m.group(int(x.group(1))) if x.group(1) else next(it, ""), v)
    return s
