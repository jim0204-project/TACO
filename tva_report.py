"""每日整合報告：把某個分類裡所有頻道、在同一天「發布」的影片分析結果，整合成一份報告。

- 「同一天」看的是影片的發布時間（直播看開播時間，本機時區），不是分析的時間：
  今天才分析的前天、昨天影片，不會被算進今天的報告。
- 報告工作和影片分析共用同一個佇列（job.settings.source = "report:<分類 id>|<日期>"），
  所以 22:00 先檢查頻道、把新影片排進佇列，報告排在最後，會等那些影片分析完才產生。
- md 存在 output/報告/<分類名稱>/（每版一個檔，檔名結尾 _v1、_v2…）；資料與舊版本在同資料夾的 _報告資料/
- 同一天重新產生會覆蓋成新版，舊版保留在 _報告資料/舊版/，新版報告開頭會寫出與前一版的差異
"""
from __future__ import annotations

import json
import re
import time
from pathlib import Path

import tva_core as core
import tva_lang as lang
import tva_watch as watch

DATA_DIR = "_報告資料"
OLD_DIR = "舊版"
PREFIX = "report:"
# 所有報告放在 output/報告/<分類名稱>/，每一版各存一個 md：日報 2026-12-11_v1.md、週報 2026-11_週報_11-30～12-06_v1.md
# 報告資料（json）與舊版本在 output/報告/<分類名稱>/_報告資料/ 與 _報告資料/舊版/
EXPORT_DIR = "報告"
REPORTS = core.OUTPUT / EXPORT_DIR

REPORT_SYS = """你是資深研究分析師，擅長把多個來源的資訊交叉比對、整合成有洞見的報告。
使用者會給你「{cat}」分類中，{date} 當天發布的 {n} 支影片的分析摘要（來自不同頻道）。
請整合、理解、交叉比對後，用繁體中文（台灣用語）寫一份「每日整合報告」。

要求：
- 依「主題」整合，不要逐支影片複述；同一件事各來源怎麼說要放在一起比較。
- 引用觀點或數據時，在句末標註來源頻道，格式：（來源：頻道名稱）。
- 數字、日期、人名、公司名、指數點位等具體資訊要保留，不要捏造摘要裡沒有的內容。
- 各來源看法不同時要明確指出分歧，並說明各自的理由。

只輸出 Markdown，格式如下：
# （一句話點出今天最重要主軸的標題）
## 今日總覽
（3～6 句話，說明今天的整體情勢與重點）
## 主題整合
### （主題一名稱）
（整合各來源的說法、數據與觀點）
### （主題二名稱）
…（依內容需要，通常 3～7 個主題）
## 共識與分歧
- **共識**：…
- **分歧**：…
## 重要數據與事件
- …
## 後續關注
- （接下來值得追蹤的事件、數據或時間點）
## 一句話結論
（一句話）"""

WEEKLY_SYS = """你是資深研究分析師，擅長把一整週的資訊串成脈絡、看出趨勢與轉折。
使用者會給你「{cat}」分類 {start}～{end} 這一週，每天的整合報告或內容摘要（依日期排序，來自不同頻道）。
請整合、理解、交叉比對後，用繁體中文（台灣用語）寫一份「每週整合報告」。

要求：
- 依「主題」整合整週的內容，說明每個主題在這一週裡怎麼發展、有什麼轉折，不要逐日複述。
- 引用觀點或數據時，在句末標註來源頻道與日期，格式：（來源：頻道名稱，12/9）。
- 數字、日期、人名、公司名、指數點位等具體資訊要保留，不要捏造資料裡沒有的內容。
- 各來源看法不同、或同一來源前後看法改變時，要明確指出。

只輸出 Markdown，格式如下：
# （一句話點出本週最重要主軸的標題）
## 本週總覽
（4～8 句話，說明這一週的整體情勢、最重要的變化）
## 本週主軸
### （主題一名稱）
（這個主題在本週的發展、各來源的說法與數據、前後變化）
### （主題二名稱）
…（依內容需要，通常 3～6 個主題）
## 每日重點
- **12/7（一）**：（當天最重要的一兩件事）
- …（只列有內容的日子）
## 共識與分歧
- **共識**：…
- **分歧**：…
## 重要數據與事件
- …
## 下週關注
- （下週值得追蹤的事件、數據或時間點）
## 一句話結論
（一句話）"""

WEEK_DAY_SYS = """你是資深研究分析師。以下是「{cat}」分類 {date} 當天的內容。
請用繁體中文（台灣用語）濃縮成這一天的重點筆記（10～20 條）：同一件事各來源怎麼說放在一起，
引用時在句末標註（來源：頻道名稱），保留數字、日期、專有名詞，指出各來源的分歧。
只輸出 Markdown 條列筆記，不要寫開場白。"""

# 股票等「嚴格」分類（分類設定 strict=True）的每日報告額外規則
STRICT_REPORT_RULES = """

【嚴格規則】
- 只能根據下面提供的各集摘要，不要加入摘要以外的事實或你自己知道的背景，也不要寫 {date} 之後的資訊。
- 數字照摘要原樣引用，不要自己計算、換算或推估；摘要裡沒有的數字不要寫。
- 公司一律寫公司名稱（可在括號加代號），不可以只寫代號或用數字代替公司名稱。
- 來源一律寫成（來源：頻道名稱｜集數），直接複製每段資料開頭「來源標籤」的文字；
  不可以只寫編號、只寫頻道簡稱或段落名稱。多個來源用「、」分隔，例如（來源：游庭皓的財經皓角｜12/11 輝達跌回原形、Gooaye 股癌｜EP722）。"""

WEEK_PREFIX = "週報_"
WEEKDAY = "一二三四五六日"


def is_week(key: str) -> bool:
    return key.startswith(WEEK_PREFIX)


def week_range(key: str) -> tuple[str, str]:
    """週報 key「週報_<結束日>」→（開始日, 結束日），涵蓋到結束日為止的 7 天"""
    end = key[len(WEEK_PREFIX):]
    t = time.mktime(time.strptime(end, "%Y-%m-%d"))
    return time.strftime("%Y-%m-%d", time.localtime(t - 6 * 86400 + 3600)), end


def week_days(key: str) -> list[str]:
    start, _ = week_range(key)
    t = time.mktime(time.strptime(start, "%Y-%m-%d")) + 3600
    return [time.strftime("%Y-%m-%d", time.localtime(t + i * 86400)) for i in range(7)]


def md_day(d: str) -> str:
    t = time.strptime(d, "%Y-%m-%d")
    if lang.out() == "en":
        return f"{t.tm_mon}/{t.tm_mday} ({lang.WEEKDAY_EN[t.tm_wday]})"
    return f"{t.tm_mon}/{t.tm_mday}（{WEEKDAY[t.tm_wday]}）"


PARTIAL_SYS = """你是資深研究分析師。以下是「{cat}」分類 {date} 當天部分影片的分析摘要。
請用繁體中文（台灣用語）把它們依主題整合成重點筆記：同一件事各來源怎麼說放在一起，
引用時在句末標註（來源：頻道名稱），保留數字、日期、專有名詞，指出各來源的分歧。
只輸出 Markdown 條列筆記，不要寫開場白。"""


# ------------------------------------------------------------------ 路徑
def cat_dir(name: str) -> Path:
    return REPORTS / core.safe_name(name, 30)


def data_dir(cat_folder: Path) -> Path:
    return cat_folder / DATA_DIR


def old_dir(cat_folder: Path) -> Path:
    return cat_folder / DATA_DIR / OLD_DIR


def report_path(rid: str) -> Path | None:
    """報告 id = 「分類名稱/日期」→ 資料 .json 路徑（output/報告/分類/_報告資料/日期.json），並確認不會跑出 output/報告"""
    m = re.fullmatch(r"([^/\\]+)/((?:週報_)?\d{4}-\d{2}-\d{2})", rid or "")
    if not m or m.group(1).startswith((".", "_")):
        return None
    p = (REPORTS / m.group(1) / DATA_DIR / f"{m.group(2)}.json").resolve()
    return p if REPORTS.resolve() in p.parents else None


def export_base(key: str) -> str:
    """報告 md 檔名（不含版本）：日報用年月日，週報用「年月_週報_期間」"""
    if is_week(key):
        a, b = week_range(key)
        return f"{a[:7]}_週報_{a[5:]}～{b[5:]}"
    return key


def md_path(json_path: Path) -> Path:
    """資料 json → 使用者看的最新版報告 md（output/報告/分類/日期_vN.md）"""
    r = core.read_json(json_path)
    return json_path.parent.parent / f"{export_base(json_path.stem)}_v{int(r.get('version', 1))}.md"


def old_version(rid: str, v: int) -> dict | None:
    p = report_path(rid)
    if not p:
        return None
    f = old_dir(p.parent.parent) / f"{p.stem}_第{int(v)}版.json"
    return core.read_json(f) if f.exists() else None


def delete_report(rid: str) -> bool:
    p = report_path(rid)
    if not p or not p.exists():
        return False
    cat_folder = p.parent.parent
    for f in cat_folder.glob(f"{export_base(p.stem)}_v*.md"):
        f.unlink()
    p.unlink()
    for f in old_dir(cat_folder).glob(f"{p.stem}_第*版.*"):
        f.unlink()
    for d in (old_dir(cat_folder), data_dir(cat_folder), cat_folder):  # 空了就順便刪掉
        if d.exists() and not any(d.iterdir()):
            d.rmdir()
    return True


def rename_cat_dir(old: str, new: str) -> None:
    """分類改名：把報告 md 與 _報告資料 搬到新名稱的資料夾"""
    a, b = cat_dir(old), cat_dir(new)
    if not a.exists() or a == b:
        return
    b.mkdir(parents=True, exist_ok=True)
    for f in a.glob("*_v*.md"):
        f.replace(b / f.name)
    if data_dir(a).exists() and not data_dir(b).exists():
        data_dir(a).rename(data_dir(b))
    for f in list(data_dir(b).glob("*.json")) + list(old_dir(b).glob("*.json")):  # 報告裡記的分類名稱也改
        try:
            r = core.read_json(f)
            r["category"], r["id"] = new, f"{b.name}/{r.get('key') or r.get('date', f.stem[:10])}"
            core.write_atomic(f, json.dumps(r, ensure_ascii=False, indent=1))
        except Exception:
            pass
    if not any(a.iterdir()):
        a.rmdir()


def list_reports() -> list[dict]:
    items = []
    if not REPORTS.exists():
        return items
    for f in [*REPORTS.glob(f"*/{DATA_DIR}/????-??-??.json"), *REPORTS.glob(f"*/{DATA_DIR}/{WEEK_PREFIX}????-??-??.json")]:
        try:
            r = core.read_json(f)
            items.append({k: r.get(k) for k in ("category", "category_id", "date", "title", "created")}
                         | {"kind": "week" if is_week(f.stem) else "day", "start": r.get("start", ""),
                            "count": len(r.get("videos", [])), "version": r.get("version", 1),
                            "video_ids": [v.get("id") for v in r.get("videos", [])],
                            "id": f"{f.parent.parent.name}/{f.stem}"})
        except Exception:
            pass
    return sorted(items, key=lambda x: (x["date"] or "", x["created"] or 0), reverse=True)


# ------------------------------------------------------------------ 收集影片
def collect(cat_id: str, date: str) -> list[dict]:
    chans = {c["id"]: c for c in watch.cat_channels(cat_id)}
    vids = []
    for d in core.video_dirs():
        rf = core.fp(d, "result.json")
        if not rf.exists():
            continue
        meta = core.ensure_video_info(d)
        if meta.get("off_topic"):
            continue  # 非市場內容不進報告
        if meta.get("channel_id") not in chans or core.local_date(meta.get("published", 0)) != date:
            continue
        r = core.read_json(rf)
        vids.append({"id": core.vid_of(d), "channel": meta.get("channel") or chans[meta["channel_id"]]["name"],
                     "title": meta.get("title") or r["summary"].get("title", d.name),
                     "name": meta.get("name") or d.name, "url": meta.get("url") or r.get("source", ""),
                     "published": meta.get("published", 0), "duration": r.get("duration", 0),
                     "summary": r.get("summary", {})})
    return sorted(vids, key=lambda v: v["published"])


def ep_label(v: dict) -> str:
    """來源標籤：「頻道名稱｜集數」；標題有 EP 編號就用編號，否則用去掉日期前綴的短標題"""
    title = v.get("title") or ""
    m = re.search(r"\bEP\s*\.?\s*(\d+)", title, re.I)
    if m:
        ep = f"EP{m.group(1)}"
    else:
        t = re.sub(r"\d{2,6}[-/.年]\d{1,2}[-/.月]\d{1,2}[日號]?\s*(\([一二三四五六日]\)|（[一二三四五六日]）)?", " ", title)
        parts = [x.strip(" -—_?？!！") for x in re.split(r"[【】\[\]|｜]", t)]
        parts = [x for x in parts if x and not re.search(r"早晨財經速解讀|直播|字幕版|完整版|^EP", x)] or [title]
        t = max(parts, key=len)
        short = ""
        for w in t.split():
            if short and len(short) + len(w) > 16:
                break
            short = (short + " " + w).strip()
        short = short[:20]
        md = time.strftime("%m/%d", time.localtime(v["published"])).lstrip("0").replace("/0", "/") if v.get("published") else ""
        ep = (md + " " if md else "") + short
    return f"{v['channel']}｜{ep}"


def fix_sources(md: str, vids: list[dict]) -> tuple[str, dict]:
    """把（來源：…）統一成「頻道名稱｜集數」：只寫編號、只寫頻道、加了括號的都換成來源標籤"""
    labels = [ep_label(v) for v in vids]
    n = lambda x: re.sub(r"[\s【】\[\]「」\-－]", "", x or "").lower()
    chans = {}
    for v, lb in zip(vids, labels):
        chans.setdefault(v["channel"], []).append(lb)
    stats = {"citations": 0, "fixed": 0, "unresolved": []}

    def chan_of(tok: str) -> str | None:
        t = n(tok)
        if len(t) < 2:
            return None
        hit = [c for c in chans if t == n(c) or t in n(c)]
        if len(hit) == 1:
            return hit[0]
        hit = [c for c in chans if n(c) in t]
        return hit[0] if len(hit) == 1 and len(t) <= len(n(hit[0])) + 4 else None

    def one(part: str) -> list[str]:
        p = part.strip().strip("【】[]「」 ")
        if not p:
            return []
        if any(n(p) == n(lb) for lb in labels):
            return [next(lb for lb in labels if n(p) == n(lb))]
        if p.isdigit():
            k = int(p)
            return [labels[k - 1]] if 1 <= k <= len(labels) else []
        if "｜" in p or "|" in p:
            c, _, e = re.split(r"[｜|]", p, maxsplit=1)[0], "", re.split(r"[｜|]", p, maxsplit=1)[1]
            ch = chan_of(c)
            if ch:
                hits = [lb for lb in chans[ch] if n(e) and (n(e) in n(lb) or n(lb.split("｜", 1)[1]) in n(e))]
                return hits[:1] or (chans[ch] if len(chans[ch]) == 1 else [f"{ch}｜{e.strip()}"])
        ch = chan_of(p)
        if ch:
            return chans[ch]
        return []

    en = lang.out() == "en"

    def rep(m):
        stats["citations"] += 1
        body = m.group(1)
        out, bad = [], []
        parts = []
        for part in re.split(r"[、,，／;；]|(?<!\d)/|/(?!\d)", body):
            if one(part) or not re.search(r"與|和|及", part):
                parts.append(part)
            else:  # 「財經皓角與榮耀華爾街」：整段對不到時才拆開
                parts += re.split(r"與|和|及", part)
        for part in parts:
            got = one(part)
            if got:
                out += [g for g in got if g not in out]
            elif part.strip():
                bad.append(part.strip())
        if bad:
            stats["unresolved"] += bad
        new = ("(Source: " + "、".join(out + bad) + ")") if en else "（來源：" + "、".join(out + bad) + "）"
        if new != m.group(0):
            stats["fixed"] += 1
        return new
    md = re.sub(r"[（(]\s*(?:來源|Sources?)\s*[:：]\s*([^）)]*)[）)]", rep, md)
    return md, stats


def report_mode(st, date: str) -> str:
    """當時整理：報告日期當天或隔天產生；事後回補：補分析排的、或更晚才產生"""
    end = time.mktime(time.strptime(date, "%Y-%m-%d")) + 86400
    return "事後回補" if (getattr(st, "backfill", False) or time.time() - end > 86400) else "當時整理"


def digest(v: dict, details: bool, label: bool = False) -> str:
    s = v["summary"]
    t = time.strftime("%H:%M", time.localtime(v["published"])) if v["published"] else ""
    out = ([f"### {'Source label: ' if lang.out() == 'en' else '來源標籤：'}{ep_label(v)}", f"（{v['title']}，{t} 發布，長度 {core.fmt_ts(v['duration'])}）"] if label else
           [f"### 【{v['channel']}】{v['title']}（{t} 發布，長度 {core.fmt_ts(v['duration'])}）"])
    if s.get("one_liner"):
        out.append(f"一句話總結：{s['one_liner']}")
    if s.get("key_points"):
        out.append("重點：\n" + "\n".join(f"- {k}" for k in s["key_points"]))
    if s.get("chapters"):
        out.append("章節：\n" + "\n".join(f"- [{c['t']}] {c['title']} — {c.get('desc', '')}" for c in s["chapters"]))
    if details and s.get("details_md"):
        out.append("詳細內容：\n" + s["details_md"])
    if s.get("conclusion_md"):
        out.append("結論：" + s["conclusion_md"])
    return "\n".join(out)


# ------------------------------------------------------------------ 版本差異
DIFF_SYS = """你是資深研究分析師。同一份「{cat}」{date} 整合報告重新產生了新版。
使用者會給你：影片清單的變化、前一版報告、新版報告。
請用繁體中文（台灣用語）條列「新版和前一版相比，內容上有哪些差異」：
- 新增的頻道 / 影片帶來了哪些新資訊、新觀點或新數據
- 哪些結論、判斷或重點因此改變、被強化或被推翻
- 前一版有、但新版不再提到的重點（若有）
每點一句到兩句，具體寫出內容，引用時標註（來源：頻道名稱）。只輸出 3～8 個條列項目（以「- 」開頭），不要標題、不要開場白。
如果兩版內容實質上沒有差別，只輸出：- 內容沒有實質差異。"""


def insert_after_title(md: str, section: str) -> str:
    """把一段 Markdown 插在報告第一行標題之後"""
    m = re.search(r"^#\s+.+$", md, re.M)
    if not m:
        return section + "\n\n" + md
    return md[:m.end()] + "\n\n" + section + "\n" + md[m.end():]


def compare_versions(llm, prev: dict, new_md: str, vids: list[dict], cat: str, date: str,
                     version: int, keep) -> tuple[dict, str]:
    pv = {v["id"]: v for v in prev.get("videos", [])}
    nv = {v["id"]: v for v in vids}
    added = [nv[i] for i in nv if i not in pv]
    removed = [pv[i] for i in pv if i not in nv]
    pch = {v["channel"] for v in pv.values()}
    nch = {v["channel"] for v in nv.values()}
    changes = {"from_version": version - 1, "added_channels": sorted(nch - pch), "removed_channels": sorted(pch - nch),
               "added_videos": [f"【{v['channel']}】{v['title']}" for v in added],
               "removed_videos": [f"【{v['channel']}】{v['title']}" for v in removed]}
    en = lang.out() == "en"
    when = time.strftime('%Y-%m-%d %H:%M', time.localtime(prev.get('created') or 0))
    lines = [f"## What Changed (version {version} compared with version {version - 1})" if en else f"## 本版更新（第 {version} 版，與第 {version - 1} 版比較）"]
    lines.append(f"- Previous version: {when}, {len(pv)} videos; this version: {len(nv)} videos" if en else
                 f"- 前一版產生於 {when}，收錄 {len(pv)} 支影片；本版收錄 {len(nv)} 支")
    if changes["added_channels"]:
        lines.append(("- **Channels added**: " if en else "- **新增頻道**：") + "、".join(changes["added_channels"]))
    if changes["removed_channels"]:
        lines.append(("- **Channels no longer included**: " if en else "- **不再收錄的頻道**：") + "、".join(changes["removed_channels"]))
    if added:
        lines.append(("- **Videos added**: " if en else "- **新增影片**：") + "；".join(changes["added_videos"]))
    if removed:
        lines.append(("- **Videos removed**: " if en else "- **移除影片**：") + "；".join(changes["removed_videos"]))
    if not (added or removed):
        lines.append("- Same videos as the previous version (combined again)" if en else "- 收錄的影片與前一版相同（重新整合）")
    try:
        old_body = lang.UPDATE_SECTION.sub("\n", prev.get("report_md", ""))
        user = ("影片清單的變化：\n" + "\n".join(lines[1:]) +
                f"\n\n===== 前一版報告（第 {version - 1} 版）=====\n{old_body[:12000]}"
                f"\n\n===== 新版報告（第 {version} 版）=====\n{new_md[:12000]}")
        diff = llm.chat(lang.pick("DIFF_SYS", DIFF_SYS).format(cat=cat, date=date), user, num_ctx=24576)
        diff = core.to_trad(core.strip_think(diff), keep=keep, phrases=False).strip()
        items = [ln for ln in diff.splitlines() if ln.strip().startswith(("-", "*", "•"))] or [f"- {diff}"]
        changes["content_diff"] = items
        lines.append("\n**Differences in content:**" if en else "\n**內容差異：**")
        lines += [("- " + ln.strip().lstrip("-*• ").strip()) for ln in items]
    except core.Cancelled:
        raise
    except Exception as e:
        lines.append(f"- (Comparing the versions failed: {e})" if en else f"- （內容差異比較失敗：{e}）")
    return changes, "\n".join(lines)


# ------------------------------------------------------------------ 產生報告
def make_settings(cat: dict, date: str) -> core.Settings:
    label = (f"{week_range(date)[0]}～{week_range(date)[1]} 週報" if is_week(date) else f"{date} 每日報告")
    st = core.Settings(source=f"{PREFIX}{cat['id']}|{date}", display_name=f"【{cat['name']}】{label}",
                       **{k: v for k, v in cat.get("settings", {}).items() if k in watch.REPORT_KEYS})
    if st.backend == "ollama" and not st.model:
        st.model = "qwen3:14b"
    return st


def run_report_job(job: core.Job) -> None:
    with core.job_guard(job):
        cat_id, date = job.settings.source[len(PREFIX):].split("|", 1)
        cat = watch.get_cat(cat_id)
        if not cat:
            raise RuntimeError("這個分類已經被刪除")
        if is_week(date):
            return run_weekly(job, cat, date)
        job.title = f"【{cat['name']}】{date} 每日報告"
        job.say(f"收集「{cat['name']}」分類 {date} 發布的影片", "收集影片", 0.05)
        vids = collect(cat_id, date)
        if not vids:
            job.status = "done"
            job.say(f"{date} 這個分類沒有已分析的影片，不產生報告", "當天沒有影片", 1.0)
            return
        job.say(f"共 {len(vids)} 支：" + "、".join(f"{v['channel']}｜{v['title'][:20]}" for v in vids), progress=0.1)
        st = job.settings
        llm = core.LLM(st, job)
        local = st.backend == "ollama"
        budget = 10000 if local else 80000
        strict = bool(cat.get("strict"))
        en = lang.out() == "en"
        sys_full = lang.pick("REPORT_SYS", REPORT_SYS).format(cat=cat["name"], date=date, n=len(vids))
        part_sys = lang.pick("PARTIAL_SYS", PARTIAL_SYS).format(cat=cat["name"], date=date)
        if strict:
            rules = lang.pick("STRICT_REPORT_RULES", STRICT_REPORT_RULES).format(date=date)
            sys_full = sys_full.replace("格式：（來源：頻道名稱）", "格式見最後的嚴格規則").replace("in this format: (Source: channel name)", "in the format given in the strict rules at the end") + rules
            part_sys += rules
        head = f"分類：{cat['name']}\n日期：{date}\n影片數：{len(vids)}\n\n"
        body = "\n\n".join(digest(v, True, strict) for v in vids)
        if len(body) > budget:
            body = "\n\n".join(digest(v, False, strict) for v in vids)
        if len(body) <= budget:
            job.say("整合所有影片內容、撰寫報告", "撰寫報告", 0.3)
            md = llm.chat(sys_full, head + body, num_ctx=24576)
        else:  # 影片太多：分批整合成筆記，再寫成一份報告
            groups, cur = [], []
            for v in vids:
                dg = digest(v, False, strict)
                if cur and sum(len(x) for x in cur) + len(dg) > budget:
                    groups.append(cur)
                    cur = []
                cur.append(dg)
            groups.append(cur)
            notes = []
            for i, g in enumerate(groups):
                job.say(f"分批整合 {i + 1}/{len(groups)}", f"分批整合 {i + 1}/{len(groups)}",
                        0.2 + 0.5 * i / len(groups))
                notes.append(llm.chat(part_sys, "\n\n".join(g), num_ctx=24576))
            job.say("合併成最終報告", "撰寫報告", 0.75)
            md = llm.chat(sys_full, head + "以下是分批整合後的筆記：\n\n" + "\n\n---\n\n".join(notes), num_ctx=24576)
        keep = core.keep_words_from(*[v["channel"] for v in vids], *[v["title"] for v in vids])
        md = core.to_trad(core.strip_think(md), keep=keep, phrases=False).strip()
        extra = {"mode": report_mode(st, date), "model": st.model, "backend": st.backend}
        if strict:
            import tva_ground as ground
            if not en:
                md = ground.codes_to_names(md)
            md, src = fix_sources(md, vids)
            extra["source_check"] = src
            if src["fixed"] or src["unresolved"]:
                job.say(f"來源標註：共 {src['citations']} 處，修正 {src['fixed']} 處" +
                        (f"，無法對應 {len(src['unresolved'])} 處：{'、'.join(src['unresolved'][:5])}" if src["unresolved"] else ""))
        m = re.search(r"^#\s+(.+)$", md, re.M)
        title = m.group(1).strip() if m else f"{cat['name']} {date} {'Daily Report' if en else '每日報告'}"
        engine = f"{ {'ollama': 'Local Ollama' if en else '本地 Ollama', 'claude': 'Claude', 'codex': 'Codex'}[st.backend]} {st.model or ''}".strip()
        listing = "\n".join(
            f"- {time.strftime('%H:%M', time.localtime(v['published'])) if v['published'] else ''}　"
            f"【{v['channel']}】[{v['title']}]({v['url']})" + ((f"　Source label: {ep_label(v)}" if en else f"　來源標籤：{ep_label(v)}") if strict else "") for v in vids)
        stamp = time.strftime('%Y-%m-%d %H:%M')
        full = (f"{md}\n\n---\n## Videos Included ({len(vids)})\n{listing}\n\n"
                f"> Category: {cat['name']}｜Published: {date}｜Created: {stamp}｜{engine}\n" if en else
                f"{md}\n\n---\n## 本日納入的影片（{len(vids)} 支）\n{listing}\n\n"
                f"> 分類：{cat['name']}｜影片發布日期：{date}｜產生時間：{stamp}｜{engine}｜{extra['mode']}\n")
        save_report(job, llm, cat, cat_id, date, md, full, title, engine, vids, keep, extra)


def save_report(job, llm, cat: dict, cat_id: str, date: str, md: str, full: str, title: str, engine: str,
                vids: list[dict], keep, extra: dict | None = None) -> None:
    """存報告（每日與週報共用）：有舊版就比較差異、舊版搬到 _報告資料/舊版/"""
    d = cat_dir(cat["name"])
    dd, od = data_dir(d), old_dir(d)
    od.mkdir(parents=True, exist_ok=True)
    rid = f"{d.name}/{date}"
    jf = dd / f"{date}.json"
    prev = core.read_json(jf) if jf.exists() else None
    version = (prev.get("version", 1) + 1) if prev else 1
    changes = {}
    if prev:
        job.say(f"已有第 {version - 1} 版，比較與前一版的差異", "比較版本差異", 0.9)
        changes, diff_md = compare_versions(llm, prev, md, vids, cat["name"], date, version, keep)
        md = insert_after_title(md, diff_md)
        full = insert_after_title(full, diff_md)
        # 舊版保留在 _報告資料/舊版/
        core.write_atomic(od / f"{date}_第{version - 1}版.json", json.dumps(prev, ensure_ascii=False, indent=1))
        core.write_atomic(od / f"{date}_第{version - 1}版.md", prev.get("markdown", ""))
    if version > 1:
        full = full.replace(f"｜產生時間：", f"｜第 {version} 版｜產生時間：", 1).replace("｜Created: ", f"｜Version {version}｜Created: ", 1)
    history = (prev.get("history", []) if prev else []) + ([{
        "version": prev.get("version", 1), "created": prev.get("created"), "title": prev.get("title"),
        "engine": prev.get("engine"), "mode": prev.get("mode", ""), "count": len(prev.get("videos", [])),
        "channels": sorted({v["channel"] for v in prev.get("videos", [])})}] if prev else [])
    core.write_atomic(d / f"{export_base(date)}_v{version}.md", full)
    core.write_atomic(jf, json.dumps({
        "id": rid, "key": date, "category": cat["name"], "category_id": cat_id,
        "date": week_range(date)[1] if is_week(date) else date, "start": week_range(date)[0] if is_week(date) else date, "title": title,
        "created": time.time(), "engine": engine, "markdown": full, "report_md": md,
        "out_lang": lang.out(), "version": version, "history": history, "changes": changes,
        "mode": (extra or {}).get("mode") or report_mode(job.settings, week_range(date)[1] if is_week(date) else date),
        "model": (extra or {}).get("model", job.settings.model), "backend": job.settings.backend,
        **{k: v for k, v in (extra or {}).items() if k not in ("mode", "model", "backend")},
        "videos": [{k: v[k] for k in ("id", "channel", "title", "name", "url", "published", "duration")} | {"label": ep_label(v)}
                   for v in vids]}, ensure_ascii=False, indent=1))
    job.video_id = PREFIX + rid
    job.status = "done"
    job.say(f"報告完成：{title}", "完成", 1.0)


def run_weekly(job: core.Job, cat: dict, key: str) -> None:
    """週報：涵蓋 7 天。有日報的日子直接用日報內容（已整合過、比較省），沒有日報的日子用當天影片摘要。"""
    start, end = week_range(key)
    job.title = f"【{cat['name']}】{start}～{end} 週報"
    job.say(f"收集「{cat['name']}」分類 {start}～{end} 的日報與影片", "收集內容", 0.05)
    days = week_days(key)
    reps = {r["date"]: r for r in list_reports() if r.get("category_id") == cat["id"] and r.get("kind") == "day"}
    blocks, vids = [], []
    for d in days:
        dv = collect(cat["id"], d)
        vids += dv
        rp = report_path(reps[d]["id"]) if d in reps else None
        if rp and rp.exists():
            r = core.read_json(rp)
            body = lang.UPDATE_SECTION.sub("\n", r.get("report_md", ""))
            blocks.append((d, f"## {md_day(d)} 日報（{len(r.get('videos', []))} 支）\n{body}"))
        elif dv:
            blocks.append((d, f"## {md_day(d)}（{len(dv)} 支，沒有日報，以下是各支摘要）\n" + "\n\n".join(digest(v, False) for v in dv)))
    if not vids:
        job.status = "done"
        job.say(f"{start}～{end} 這個分類沒有已分析的內容，不產生週報", "本週沒有內容", 1.0)
        return
    job.say(f"共 {len(vids)} 支、{len(blocks)} 天有內容（{sum(1 for d, _ in blocks if d in reps)} 天有日報）", progress=0.1)
    st = job.settings
    llm = core.LLM(st, job)
    budget = 12000 if st.backend == "ollama" else 90000
    if sum(len(b) for _, b in blocks) > budget:  # 太長：每天先濃縮成筆記
        per = budget // max(len(blocks), 1)
        out = []
        for i, (d, b) in enumerate(blocks):
            if len(b) > per:
                job.say(f"濃縮 {md_day(d)} 的內容", f"濃縮每日內容 {i + 1}/{len(blocks)}", 0.1 + 0.5 * i / len(blocks))
                b = f"## {md_day(d)}\n" + llm.chat(lang.pick("WEEK_DAY_SYS", WEEK_DAY_SYS).format(cat=cat["name"], date=d), b[:24000], num_ctx=24576)
            out.append((d, b))
        blocks = out
    en = lang.out() == "en"
    job.say("整合整週內容、撰寫週報", "撰寫週報", 0.65)
    head = (f"分類：{cat['name']}\n期間：{start}～{end}\n內容數：{len(vids)}\n"
            f"本週日期與星期（「每日重點」請照這個寫，不要自己推算）：{'、'.join(md_day(d) for d in days)}\n\n")
    md = llm.chat(lang.pick("WEEKLY_SYS", WEEKLY_SYS).format(cat=cat["name"], start=start, end=end), head + "\n\n".join(b for _, b in blocks), num_ctx=32768)
    keep = core.keep_words_from(*[v["channel"] for v in vids], *[v["title"] for v in vids])
    md = core.apply_fixes(core.to_trad(core.strip_think(md), keep=keep, phrases=False).strip())[0]
    m = re.search(r"^#\s+(.+)$", md, re.M)
    title = m.group(1).strip() if m else f"{cat['name']} {start}～{end} {'Weekly Report' if en else '週報'}"
    engine = f"{ {'ollama': 'Local Ollama' if en else '本地 Ollama', 'claude': 'Claude', 'codex': 'Codex'}[st.backend]} {st.model or ''}".strip()
    listing = []
    for d in days:
        dv = [v for v in vids if core.local_date(v["published"]) == d]
        if dv:
            listing.append(f"**{md_day(d)}**" + ((" (daily report)" if en else "（有日報）") if d in reps else ""))
            listing += [f"- 【{v['channel']}】[{v['title']}]({v['url']})" for v in dv]
    stamp, items = time.strftime('%Y-%m-%d %H:%M'), "\n".join(listing)
    full = (f"{md}\n\n---\n## Content Included ({len(vids)})\n{items}\n\n> Category: {cat['name']}｜Period: {start}～{end}｜Created: {stamp}｜{engine}\n" if en else
            f"{md}\n\n---\n## 本週納入的內容（{len(vids)} 支）\n{items}"
            f"\n\n> 分類：{cat['name']}｜期間：{start}～{end}｜產生時間：{stamp}｜{engine}｜{report_mode(job.settings, end)}\n")
    save_report(job, llm, cat, cat["id"], key, md, full, title, engine, vids, keep)
