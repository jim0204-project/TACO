"""報告推送：日報／週報產生後，把選定的段落傳到 Telegram。

- 設定存在 push.json（Bot Token、Chat ID、總開關）；網頁「設定 → 推送」可以隨時修改。
- 每個分類各自設定：要不要推日報、週報，以及要推哪些段落（預設：總覽＋一句話結論＋完整報告連結）。
"""
from __future__ import annotations

import html
import json
import re
import threading
import urllib.parse
import urllib.request

import tva_core as core
import tva_report as report
import tva_watch as watch

FILE = core.HERE / "push.json"
LOCK = threading.Lock()
API = "https://api.telegram.org/bot{token}/{method}"

# 段落代號 → 日報／週報裡的標題（第一個符合的 ## 標題）
SECTIONS = [
    ("overview", "總覽", ("今日總覽", "本週總覽", "Overview")),
    ("themes", "主題整合／本週主軸", ("主題整合", "本週主軸", "Topics", "Main Themes")),
    ("daily", "每日重點（週報）", ("每日重點", "Day by Day")),
    ("consensus", "共識與分歧", ("共識與分歧", "Agreement")),
    ("data", "重要數據與事件", ("重要數據與事件", "Key Figures")),
    ("followup", "後續／下週關注", ("後續關注", "下週關注", "What to Watch")),
    ("conclusion", "一句話結論", ("一句話結論", "Conclusion")),
    ("updates", "本版更新（重新產生時）", ("本版更新", "What Changed")),
]
DEFAULT_SECTIONS = ["overview", "conclusion", "link"]


# ------------------------------------------------------------------ 設定
def load() -> dict:
    try:
        d = core.read_json(FILE)
    except Exception:
        d = {}
    tg = d.get("telegram") or {}
    return {"telegram": {"token": tg.get("token", ""), "chat_id": str(tg.get("chat_id", "")), "enabled": bool(tg.get("enabled", False))}}


def _mask(t: str) -> str:
    return (t[:6] + "…" + t[-4:]) if len(t) > 12 else ("已設定" if t else "")


def public() -> dict:
    tg = load()["telegram"]
    return {"telegram": {"token_set": bool(tg["token"]), "token_mask": _mask(tg["token"]),
                         "chat_id": tg["chat_id"], "enabled": tg["enabled"]},
            "sections": [{"key": k, "name": n} for k, n, _ in SECTIONS] + [{"key": "link", "name": "完整報告連結"}],
            "default_sections": DEFAULT_SECTIONS}


def save(patch: dict) -> dict:
    with LOCK:
        d = load()
        tg = d["telegram"]
        p = patch.get("telegram", patch)
        if "token" in p and str(p["token"]).strip():
            tg["token"] = str(p["token"]).strip()
        if p.get("clear_token"):
            tg["token"] = ""
        if "chat_id" in p:
            tg["chat_id"] = str(p["chat_id"]).strip()
        if "enabled" in p:
            tg["enabled"] = bool(p["enabled"])
        core.write_atomic(FILE, json.dumps(d, ensure_ascii=False, indent=1))
    return public()


# ------------------------------------------------------------------ Telegram
def _call(token: str, method: str, payload: dict | None = None) -> dict:
    if not token:
        raise RuntimeError("還沒設定 Bot Token")
    url = API.format(token=token, method=method)
    data = json.dumps(payload or {}).encode("utf-8")
    req = urllib.request.Request(url, data, {"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            res = json.loads(r.read())
    except urllib.error.HTTPError as e:
        try:
            res = json.loads(e.read())
        except Exception:
            raise RuntimeError(f"Telegram 錯誤 {e.code}") from e
    if not res.get("ok"):
        desc = res.get("description", "未知錯誤")
        hint = {"Unauthorized": "（Bot Token 不正確）", "Bad Request: chat not found": "（Chat ID 不正確，或還沒對機器人按 Start）"}
        raise RuntimeError(f"Telegram：{desc}{next((v for k, v in hint.items() if k in desc), '')}")
    return res["result"]


def find_chats(token: str = "") -> list[dict]:
    """列出最近傳訊息給機器人的對話（使用者要先對機器人按 Start 或傳任一訊息）"""
    token = token or load()["telegram"]["token"]
    out = {}
    for u in _call(token, "getUpdates", {"limit": 50}):
        m = u.get("message") or u.get("channel_post") or u.get("my_chat_member") or {}
        c = m.get("chat") or {}
        if c.get("id"):
            name = c.get("title") or " ".join(x for x in (c.get("first_name"), c.get("last_name")) if x) or c.get("username", "")
            out[str(c["id"])] = {"id": str(c["id"]), "name": name, "type": c.get("type", "")}
    return list(out.values())


def send(text_html: str, cfg: dict | None = None) -> int:
    tg = (cfg or load())["telegram"]
    if not tg["chat_id"]:
        raise RuntimeError("還沒設定 Chat ID")
    parts, cur = [], ""
    for para in text_html.split("\n\n"):  # Telegram 一則上限 4096 字
        if len(cur) + len(para) + 2 > 3900 and cur:
            parts.append(cur)
            cur = ""
        cur = (cur + "\n\n" + para) if cur else para
    if cur:
        parts.append(cur)
    for p in parts:
        _call(tg["token"], "sendMessage", {"chat_id": tg["chat_id"], "text": p[:4096], "parse_mode": "HTML",
                                           "disable_web_page_preview": True})
    return len(parts)


# ------------------------------------------------------------------ 報告 → 訊息
def md_to_tg(md: str) -> str:
    """Markdown 子集 → Telegram HTML（粗體、小標、條列、連結）"""
    out = []
    for line in md.splitlines():
        s = html.escape(line.rstrip(), quote=False)
        s = re.sub(r"\[([^\]]+)\]\((https?://[^)\s]+)\)", lambda m: f'<a href="{html.escape(m.group(2))}">{m.group(1)}</a>', s)
        s = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", s)
        m = re.match(r"^#{1,4}\s+(.*)", s)
        if m:
            s = f"<b>{m.group(1)}</b>"
        s = re.sub(r"^\s*[-*•]\s+", "• ", s)
        out.append(s)
    return re.sub(r"\n{3,}", "\n\n", "\n".join(out)).strip()


def split_sections(md: str) -> dict[str, str]:
    secs = {}
    for block in re.split(r"\n(?=## )", "\n" + md):
        m = re.match(r"\s*## (.+)", block)
        if not m:
            continue
        head = m.group(1).strip()
        body = block[m.end():].strip()
        for k, _, titles in SECTIONS:
            if k not in secs and any(head.startswith(t) for t in titles):
                secs[k] = body
    return secs


def report_message(r: dict, sections: list[str], base_url: str = "") -> str:
    is_week = report.is_week(str(r.get("key", "")))
    label = f"📅 週報 {r.get('start', '')}～{r.get('date', '')}" if is_week else f"📊 日報 {r.get('date', '')}"
    en = r.get("out_lang") == "en"
    if en:
        label = f"📅 Weekly report {r.get('start', '')}～{r.get('date', '')}" if is_week else f"📊 Daily report {r.get('date', '')}"
    head = (f"<b>{html.escape(r.get('category', ''))}｜{label}</b>"
            + ((f" (v{r['version']})" if en else f"（第 {r['version']} 版）") if r.get("version", 1) > 1 else "")
            + f"\n<b>{html.escape(r.get('title', ''))}</b>\n<i>{'' if en else '收錄 '}{len(r.get('videos', []))} {'items' if en else '支'}・{html.escape(r.get('engine', ''))}</i>")
    secs = split_sections(r.get("report_md", ""))
    parts = [head]
    for k, name, _ in SECTIONS:
        if k in sections and secs.get(k):
            title = next((t for t in dict((x[0], x[2]) for x in SECTIONS)[k]
                          if re.search(r"^## " + re.escape(t), r.get("report_md", ""), re.M)), name)
            parts.append(f"<b>▍{html.escape(title)}</b>\n{md_to_tg(secs[k])}")
    if "link" in sections and base_url:
        parts.append(f'<a href="{html.escape(base_url.rstrip("/"))}/#report/{urllib.parse.quote(r["id"])}">📖 {"Read the full report" if en else "閱讀完整報告"}</a>')
    return "\n\n".join(parts)


def push_report(rid: str, base_url: str = "", manual: bool = False) -> dict:
    """推送一份報告。自動推送時會看總開關與分類的推送設定；手動推送只要求 Token 與 Chat ID。"""
    cfg = load()
    tg = cfg["telegram"]
    if not (tg["token"] and tg["chat_id"]):
        return {"sent": False, "reason": "還沒設定 Telegram"}
    p = report.report_path(rid)
    if not p or not p.exists():
        return {"sent": False, "reason": "找不到這份報告"}
    r = core.read_json(p)
    cat = watch.get_cat(r.get("category_id", "")) or {}
    weekly = report.is_week(p.stem)
    if not manual:
        if not tg["enabled"]:
            return {"sent": False, "reason": "推送總開關沒開"}
        if not cat.get("push_weekly" if weekly else "push_daily", True):
            return {"sent": False, "reason": "這個分類沒開推送"}
    sections = cat.get("push_sections") or DEFAULT_SECTIONS
    n = send(report_message(r, sections, base_url), cfg)
    return {"sent": True, "messages": n}
