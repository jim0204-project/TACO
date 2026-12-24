"""無關集數過濾：分類開啟後，跟交易市場無關的集數不分析、不進報告、不做點名。

判斷順序：保留關鍵字 → 排除關鍵字 → AI 看標題 → AI 看逐字稿前幾分鐘。
AI 判定無關時，會從標題挑出建議的排除關鍵字，要使用者按「加入」才生效。
"""
from __future__ import annotations

import json
import re
import threading
import time

import tva_core as core
import tva_watch as watch

REG = core.HERE / "data" / "excluded.json"   # 分析前就排除的集數（給「仍要分析」用）
LOCK = threading.Lock()

DEF_KEEP = ["股", "ETF", "台積電", "輝達", "財報", "法說", "營收", "降息", "升息", "Fed", "聯準會", "央行", "利率", "匯率",
            "通膨", "CPI", "債", "外資", "大盤", "指數", "期貨", "選擇權", "半導體", "AI", "投資", "經濟", "關稅",
            "美元", "台幣", "黃金", "原油", "比特幣", "加密", "存股", "配息", "殖利率", "多空", "行情", "牛市", "熊市",
            "產業", "公司", "市場", "遺產", "繼承", "稅", "退休", "資產", "房市", "房價"]
DEF_EXCL = ["旅遊", "旅行", "步道", "登山", "美食", "料理", "食譜", "健身", "減肥", "瘦身", "睡眠", "親子", "育兒",
            "寵物", "戀愛", "星座", "穿搭", "保養"]
MARKET_WORDS = set(DEF_KEEP) | {"理財", "房地產", "房市", "產業", "公司", "市場", "科技", "能源", "航運", "金融", "銀行", "保險"}

JUDGE_SYS = """你在幫「{cat}」分類過濾節目集數：只留下跟交易市場、投資、總體經濟、產業或公司有關的集數。
判斷原則（寧可保留）：
- 相關：股市、債市、匯率、原物料、加密貨幣、總經、央行、產業趨勢、任何產業或公司的分析（即使是冷門產業）、投資理財、房地產、稅務、遺產與資產配置。
- 無關：旅遊、美食、健康醫療、運動、感情、親子、心靈、娛樂八卦、生活雜談等，而且完全沒有談市場或投資。
- 投資節目（頻道是財經或股票節目）的標題提到某個產業或主題時，通常是在分析那個產業的商機或公司，算相關。
- 拿不準、或只看標題看不出來的，回答「不確定」。
只輸出 JSON：{{"相關": "是|否|不確定", "原因": "一句話", "關鍵字": ["標題裡最能代表無關主題的詞，1～3 個，每個 2～6 字；相關時留空"]}}"""

BATCH_SYS = """你在幫「{cat}」分類過濾已分析過的節目集數：只留下跟交易市場、投資、總體經濟、產業或公司有關的集數。
判斷原則（寧可保留）：
- 相關：股市、債市、匯率、原物料、加密貨幣、總經、央行、產業趨勢、個別公司、投資理財、房地產、稅務與資產配置。
- 無關：旅遊、美食、健康醫療、運動、感情、親子、心靈、娛樂八卦、生活雜談等，而且摘要與重點「完全沒有」談市場或投資。
- 只要有任何一點談到市場、個股、產業或投資（即使大部分在閒聊），就是相關。
- 拿不準的一律當作相關。
每筆有編號、標題、一句話摘要。只輸出 JSON 陣列，只列出「無關」的：[{{"i": 編號, "原因": "一句話", "關鍵字": ["1～3 個標題裡的詞"]}}]；都相關就輸出 []"""


# ------------------------------------------------------------------ 分類設定
def enabled(cat: dict | None) -> bool:
    return bool(cat) and cat.get("relevance_filter", bool(cat.get("strict")))


def keep_kw(cat: dict) -> list[str]:
    return cat.get("keep_kw") if isinstance(cat.get("keep_kw"), list) else list(DEF_KEEP)


def excl_kw(cat: dict) -> list[str]:
    return cat.get("exclude_kw") if isinstance(cat.get("exclude_kw"), list) else list(DEF_EXCL)


def kw_decide(cat: dict, title: str) -> tuple[str, str]:
    """('keep'|'exclude'|'', 命中的字)。保留關鍵字優先"""
    t = core.to_trad(title or "", phrases=False).lower()
    for w in keep_kw(cat):
        if w and w.lower() in t:
            return "keep", w
    for w in excl_kw(cat):
        if w and w.lower() in t:
            return "exclude", w
    return "", ""


def suggest(cat_id: str, words: list[str]) -> None:
    """AI 判定無關時建議的排除關鍵字：累積次數，等使用者按「加入」"""
    with watch.LOCK:
        cat = watch.get_cat(cat_id)
        if not cat:
            return
        have = set(keep_kw(cat)) | set(excl_kw(cat)) | set(cat.get("kw_ignored", []))
        sug = cat.setdefault("kw_suggest", {})
        for w in words or []:
            w = core.to_trad(str(w).strip(), phrases=False)[:8]
            if len(w) < 2 or w in have or any(m in w for m in MARKET_WORDS):
                continue
            sug[w] = sug.get(w, 0) + 1
        watch.save()


def set_keywords(cat_id: str, patch: dict) -> None:
    """分類設定：開關、保留／排除關鍵字、建議的加入或忽略（由 watch.update_category 之外另外處理）"""
    with watch.LOCK:
        cat = watch.get_cat(cat_id)
        if not cat:
            return
        if "relevance_filter" in patch:
            cat["relevance_filter"] = bool(patch["relevance_filter"])
        for k in ("keep_kw", "exclude_kw"):
            if isinstance(patch.get(k), list):
                cat[k] = list(dict.fromkeys(str(x).strip() for x in patch[k] if str(x).strip()))
        sug = cat.setdefault("kw_suggest", {})
        for w in patch.get("accept_kw") or []:
            sug.pop(w, None)
            cat["exclude_kw"] = list(dict.fromkeys(excl_kw(cat) + [w]))
        for w in patch.get("ignore_kw") or []:
            sug.pop(w, None)
            cat["kw_ignored"] = list(dict.fromkeys(cat.get("kw_ignored", []) + [w]))
        watch.save()


MARKET_RE = None


def market_hits(text: str) -> int:
    """文字裡出現市場字眼的次數（保留關鍵字＋常見市場詞）。混合生活閒聊與市場分析的節目靠這個保留"""
    global MARKET_RE
    if MARKET_RE is None:
        words = sorted(set(DEF_KEEP) | {"台積", "聯發科", "鴻海", "美股", "台股", "那斯達克", "標普", "費半", "漲", "跌", "股價", "估值",
                                        "供應鏈", "訂單", "毛利", "EPS", "本益比", "多頭", "空頭", "回檔", "修正", "籌碼"}, key=len, reverse=True)
        MARKET_RE = re.compile("|".join(re.escape(w) for w in words if len(w) >= 2 or w in ("股", "債")))
    return len(MARKET_RE.findall(core.to_trad(text or "", phrases=False)))


# ------------------------------------------------------------------ 找分類
def cat_for(st: core.Settings, info: dict | None = None) -> dict | None:
    cid = (info or {}).get("channel_id") or (st.meta or {}).get("channel_id")
    ch = None
    if cid:
        ch = next((c for c in watch.STATE.get("channels", []) if c["id"] == cid), None)
    if not ch:
        name = ((info or {}).get("channel") or (st.meta or {}).get("channel")
                or (st.label.split("｜")[0] if "｜" in (st.label or "") else ""))
        ch = next((c for c in watch.STATE.get("channels", []) if name and c.get("name") == name), None)
    return watch.get_cat(ch.get("category", "")) if ch else None


def title_of(st: core.Settings, info: dict | None = None) -> str:
    return ((info or {}).get("title") or (st.meta or {}).get("title")
            or (st.label.split("｜", 1)[1] if "｜" in (st.label or "") else "") or st.display_name or "")


# ------------------------------------------------------------------ AI 判斷
def _json(text: str):
    m = re.search(r"[\[{].*[\]}]", core.strip_think(text or ""), re.S)
    try:
        return json.loads(m.group(0)) if m else None
    except Exception:
        return None


def ai_judge(llm, cat: dict, title: str, text: str = "", channel: str = "") -> dict:
    user = f"節目：{channel}\n集數標題：{title}" + (f"\n\n逐字稿節錄（開頭、中段、後段）：\n{text[:3200]}" if text else "")
    r = _json(llm.chat(JUDGE_SYS.format(cat=cat["name"]), user, num_ctx=8192)) or {}
    return r if isinstance(r, dict) else {}


# ------------------------------------------------------------------ 排除紀錄
def _load() -> list[dict]:
    try:
        return json.loads(REG.read_text(encoding="utf-8"))
    except Exception:
        return []


def record(st: core.Settings, cat: dict, title: str, stage: str, reason: str, vid: str = "") -> None:
    key = (st.meta or {}).get("key") or st.source
    with LOCK:
        items = [x for x in _load() if x.get("key") != key]
        items.append({"key": key, "title": title, "channel": (st.meta or {}).get("channel") or (st.label or "").split("｜")[0],
                      "category_id": cat["id"], "stage": stage, "reason": reason, "time": time.time(),
                      "published": (st.meta or {}).get("published", 0), "video_id": vid,
                      "settings": {k: v for k, v in core.asdict(st).items() if k != "relevance_ok"}})
        core.write_atomic(REG, json.dumps(items, ensure_ascii=False, indent=1))


def list_excluded() -> list[dict]:
    return sorted(_load(), key=lambda x: -x.get("time", 0))


def pop_excluded(key: str) -> dict | None:
    with LOCK:
        items = _load()
        hit = next((x for x in items if x.get("key") == key), None)
        if hit:
            core.write_atomic(REG, json.dumps([x for x in items if x is not hit], ensure_ascii=False, indent=1))
        return hit


class Excluded(Exception):
    pass


# ------------------------------------------------------------------ 分析流程裡的兩道關卡（core.RELEVANCE_HOOK）
def check(job, stage: str, info: dict | None = None, segs: list[dict] | None = None, out=None) -> None:
    """不相關就丟出 Excluded；stage = 'title'（下載前）或 'transcript'（逐字稿出來後）"""
    st = job.settings
    if getattr(st, "relevance_ok", False) or st.redo:
        return
    cat = cat_for(st, info)
    if not enabled(cat):
        return
    title = title_of(st, info)
    chan = (info or {}).get("channel") or (st.meta or {}).get("channel") or (st.label or "").split("｜")[0]
    if stage == "title":
        how, w = kw_decide(cat, title)
        if how == "keep":
            st.relevance_ok = True  # 標題有市場字眼：後面不用再判斷
            job.say(f"標題含「{w}」，跟交易市場有關")
            return
        if how == "exclude":
            reason = f"標題含排除關鍵字「{w}」"
            record(st, cat, title, "標題", reason)
            raise Excluded(reason)
        if not title:
            return
        job.say("用標題判斷是否跟交易市場有關", "判斷是否相關", 0.005)
        r = ai_judge(core.LLM(st, job), cat, title, channel=chan)
    else:
        text = "".join(s.get("text", "") for s in (segs or []))
        if len(text) < 200:
            return
        n = market_hits(text)
        if n >= 8:  # 整集有不少市場字眼：就算開頭在閒聊也算相關
            st.relevance_ok = True
            job.say(f"逐字稿提到市場相關字眼 {n} 次，跟交易市場有關")
            return
        job.say("用逐字稿判斷是否跟交易市場有關", "判斷是否相關")
        k = len(text) // 3
        sample = text[:1200] + "\n…（中段）…\n" + text[k:k + 1000] + "\n…（後段）…\n" + text[2 * k:2 * k + 800]
        r = ai_judge(core.LLM(st, job), cat, title, sample, channel=chan)
    if r.get("相關") != "否":
        if r.get("相關") == "是":
            st.relevance_ok = True
        return
    reason = f"AI 看{'標題' if stage == 'title' else '逐字稿開頭'}判定無關：{(r.get('原因') or '').strip()[:80]}"
    suggest(cat["id"], r.get("關鍵字") or [])
    vid = core.vid_of(out) if out is not None else ""
    if out is not None:  # 逐字稿保留；標記成非市場內容
        mark_dir(out, reason)
    record(st, cat, title, "標題" if stage == "title" else "逐字稿", reason, vid)
    raise Excluded(reason)


def mark_dir(d, reason: str, off: bool = True) -> None:
    mf = core.fp(d, "meta.json")
    meta = json.loads(mf.read_text(encoding="utf-8")) if mf.exists() else {"key": d.name}
    if off:
        meta["off_topic"] = {"reason": reason, "time": time.strftime("%Y-%m-%d %H:%M")}
    else:
        meta.pop("off_topic", None)
        meta["on_topic_confirmed"] = True  # 使用者說要保留：之後的篩選不再排除
    core.write_atomic(mf, json.dumps(meta, ensure_ascii=False))


def is_off(d) -> bool:
    mf = core.fp(d, "meta.json")
    try:
        return bool(json.loads(mf.read_text(encoding="utf-8")).get("off_topic"))
    except Exception:
        return False


# ------------------------------------------------------------------ 篩選已分析的集數（佇列工作 relscan:）
PREFIX = "relscan:"


def run_scan(job, on_off=None) -> None:
    """已分析過、屬於開啟過濾的分類的集數：關鍵字＋AI（標題＋一句話摘要，一次 12 集）判斷，無關的標成非市場內容"""
    job.status = "running"
    try:
        job.title = "篩選已分析集數裡跟交易市場無關的"
        todo = []
        for d in core.video_dirs():
            rf = core.fp(d, "result.json")
            if not rf.exists():
                continue
            mf = core.fp(d, "meta.json")
            meta = json.loads(mf.read_text(encoding="utf-8")) if mf.exists() else {}
            if meta.get("off_topic") or meta.get("on_topic_confirmed") or meta.get("hidden"):
                continue
            ch = next((c for c in watch.STATE.get("channels", []) if c["id"] == meta.get("channel_id")), None)
            cat = watch.get_cat(ch.get("category", "")) if ch else None
            if not enabled(cat):
                continue
            r = json.loads(rf.read_text(encoding="utf-8"))
            sm = r.get("summary", {})
            title = meta.get("title") or sm.get("title", d.name)
            pts = "；".join(str(x) for x in (sm.get("key_points") or [])[:12])
            if market_hits(sm.get("one_liner", "") + pts + (sm.get("markdown") or "")[:4000]) >= 3:
                continue  # 摘要裡有市場內容（混合閒聊的集數也算相關）
            todo.append((d, cat, title, (sm.get("one_liner", "") + "｜重點：" + pts)[:600]))
        job.say(f"要檢查 {len(todo)} 集", "篩選中", 0.02)
        off, ai = [], []
        for d, cat, title, one in todo:
            how, w = kw_decide(cat, title)
            if how == "exclude":
                off.append((d, cat, f"標題含排除關鍵字「{w}」"))
            elif how == "":
                ai.append((d, cat, title, one))
        llm = core.LLM(job.settings, job)
        for b in range(0, len(ai), 12):
            job.check()
            chunk = ai[b:b + 12]
            user = "\n".join(f"{i}. 標題：{t}｜摘要：{o}" for i, (_, _, t, o) in enumerate(chunk))
            res = _json(llm.chat(BATCH_SYS.format(cat=chunk[0][1]["name"]), user, num_ctx=8192)) or []
            for x in res if isinstance(res, list) else []:
                try:
                    d, cat, _, _ = chunk[int(x.get("i"))]
                except Exception:
                    continue
                off.append((d, cat, f"AI 看標題與摘要判定無關：{(x.get('原因') or '').strip()[:80]}"))
                suggest(cat["id"], x.get("關鍵字") or [])
            job.say("", progress=0.02 + 0.9 * (b + len(chunk)) / max(1, len(ai)))
        for d, cat, reason in off:
            mark_dir(d, reason)
            job.say(f"非市場內容：{core.vid_of(d)}（{reason}）")
            if on_off:
                try:
                    on_off(d, cat)
                except Exception as e:
                    job.say(f"（移出點名紀錄失敗：{e}）")
        job.status = "done"
        job.say(f"完成：檢查 {len(todo)} 集，標成非市場內容 {len(off)} 集", "完成", 1.0)
    except core.Cancelled:
        job.status = "cancelled"
        job.say("已取消", "已取消")
    except Exception as e:
        job.status = "error"
        job.error = str(e)
        job.say(f"錯誤：{e}", "發生錯誤")


def seed() -> None:
    """開啟過濾的分類第一次使用時，把預設的保留／排除關鍵字寫進設定，之後在介面上增刪"""
    with watch.LOCK:
        changed = False
        for cat in watch.STATE.get("categories", []):
            if enabled(cat):
                if "relevance_filter" not in cat:
                    cat["relevance_filter"] = True
                    changed = True
                for k, dv in (("keep_kw", DEF_KEEP), ("exclude_kw", DEF_EXCL)):
                    if not isinstance(cat.get(k), list):
                        cat[k] = list(dv)
                        changed = True
        if changed:
            watch.save()
