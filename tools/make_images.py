"""產生 GitHub 介紹圖（繁中／英文）。

用真正的介面程式（static/index.html）加上虛構的示範資料，由 Edge 在背景截圖，再排成介紹圖。
畫面上的頻道、影片、報告都是編的，不會讀這台電腦的分析資料或設定。
介面或這支程式有變動才重畫（docs/images.json 記著上次的版本）。

用法：python tools/make_images.py [--force]     重畫介紹圖
      python tools/make_images.py --check       用英文示範資料逐頁檢查，列出畫面上還沒翻成英文的字
"""
from __future__ import annotations

import hashlib
import html
import json
import re
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote, urlsplit

ROOT = Path(__file__).resolve().parent.parent
STATIC, DOCS, STAMP = ROOT / "static", ROOT / "docs", ROOT / "docs" / "images.json"
OUT = {"zh": "TACO_介紹.png", "en": "TACO_intro_en.png"}
SHOTS = {"home": ("home", 1280, 800), "library": ("library", 1280, 800), "report": ("report/demo%2F2026-03-18", 1280, 800),
         "ask": ("ask/demo", 1280, 800), "phone": ("home", 500, 980)}
NOW = 1773824400   # 2026-03-18 17:00（台北）：固定時間，同一版介面每次畫出來都一樣
TYPES = {".html": "text/html; charset=utf-8", ".js": "text/javascript; charset=utf-8", ".json": "application/json; charset=utf-8",
         ".png": "image/png", ".ico": "image/x-icon", ".webmanifest": "application/json"}


def edge() -> str:
    for p in (r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe", r"C:\Program Files\Microsoft\Edge\Application\msedge.exe"):
        if Path(p).exists():
            return p
    raise RuntimeError("找不到 Microsoft Edge，無法產生介紹圖")


# ------------------------------------------------------------------ 示範資料（全部虛構）
def cover(cid: str) -> str:
    a, b = {"c1": ("E6A317", "D9480F"), "c2": ("5A9E35", "1F6F4A"), "c3": ("3B82F6", "1E3A8A"), "c4": ("8B5CF6", "4C1D95")}[cid]
    return ("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 160 90'%3E%3Cdefs%3E%3ClinearGradient id='g' x2='1' y2='1'%3E"
            f"%3Cstop stop-color='%23{a}'/%3E%3Cstop offset='1' stop-color='%23{b}'/%3E%3C/linearGradient%3E%3C/defs%3E%3Crect width='160' height='90' fill='url(%23g)'/%3E"
            "%3Cpath d='M20 66l30-22 24 12 36-30 30 14' stroke='%23fff' stroke-width='5' fill='none' opacity='.8'/%3E%3C/svg%3E")


def demo(lang: str) -> dict:
    zh = lang == "zh"
    t = lambda a, b: a if zh else b
    chans = [("c1", t("晨間市場筆記", "Morning Market Notes"), "yt"), ("c2", t("科技慢慢聊", "Slow Tech Talk"), "pod"),
             ("c3", t("總經小教室", "Macro Classroom"), "yt"), ("c4", t("週末讀財報", "Weekend Earnings"), "pod")]
    titles = [t("晶片需求回溫，供應鏈怎麼看", "Chip demand is back: a look at the supply chain"), t("資料中心用電的下一步", "What is next for data center power"),
              t("利率決策前要看的三個數字", "Three numbers to watch before the rate decision"), t("一次看懂毛利率", "Gross margin, explained simply"),
              t("記憶體報價連漲的原因", "Why memory prices keep rising"), t("匯率波動對出口的影響", "How currency swings affect exporters")]
    liners = [t("訂單能見度拉長，但庫存仍要留意。", "Orders look further out, but inventories still need watching."),
              t("電網與散熱成為擴建的兩個瓶頸。", "Grid capacity and cooling are the two bottlenecks."),
              t("通膨、就業與薪資的變化各代表什麼。", "What inflation, jobs and wages each tell you."),
              t("用一家虛構公司拆解毛利率的組成。", "A made-up company shows what drives gross margin."),
              t("供給收斂加上需求回升，報價走高。", "Tighter supply and recovering demand push prices up."),
              t("避險比例決定了影響的大小。", "How much is hedged decides the impact.")]
    vids = []
    for i in range(46):
        cid, cname, kind = chans[i % 4]
        vids.append({"id": f"demo{i}", "title": titles[i % 6], "channel": cname, "ai_title": "", "source": "", "duration": 1500 + 60 * (i % 9),
                     "created": NOW - 1800 - i * 30000, "language_name": "", "one_liner": liners[i % 6], "url": "https://example.com/" if kind == "pod" else f"https://www.youtube.com/watch?v=demo{i:07d}", "channel_id": cid,
                     "published": NOW - 7200 - i * 33000, "key": f"k{i}", "kind": "podcast" if kind == "pod" else "", "page": "", "thumb": cover(cid), "off_topic": ""})
    st = {"lang": "auto", "whisper": "turbo", "backend": "ollama", "model": "qwen3:14b", "effort": "normal", "vision_model": "", "vision_frames": 0,
          "translate": True, "cookies_browser": ""}
    cat = {"id": "k1", "name": t("財經", "Finance"), "report_time": "22:00", "report_enabled": True, "settings": st, "created": NOW, "weekly_enabled": True,
           "weekly_day": 6, "weekly_time": "22:00", "push_daily": True, "push_weekly": True, "push_sections": ["overview"], "keep_kw": [], "exclude_kw": [],
           "kw_suggest": {}, "strict": False, "relevance_filter": False}
    channels = [{"id": c, "name": n, "handle": "", "url": "https://example.com/", "enabled": True, "added": NOW, "skip_members": True, "skip_shorts": True,
                 "include_live": True, "backfill": 5, "settings": st, "waiting": {}, "log": [], "initialized": True, "last_check": NOW - 600, "last_error": "",
                 "last_result": "", "queued_total": 3, "category": "k1", "found_today": "", "audio_only": False, "seen_count": 20, "checking": False,
                 "kind": "podcast" if k == "pod" else "youtube"} for c, n, k in chans]
    job = lambda i, status, stage, prog, pos: {"id": f"j{i}", "settings": {**st, "source": "https://example.com/", "display_name": "", "label": f"{chans[i % 4][1]}｜{titles[(i + 3) % 6]}",
                                               "meta": {}}, "status": status, "stage": stage, "progress": prog, "video_id": "", "title": "", "error": "", "created": NOW - 300,
                                               "log": ["16:58:02 讀取影片資訊", "16:58:09 下載聲音"], "position": pos}
    jobs = [job(0, "running", "整理第 3/6 段筆記", .62, 0)] + [job(i, "queued", "排隊中", 0, i) for i in range(1, 4)]
    days = ["2026-03-18", "2026-03-17", "2026-03-16", "2026-03-13", "2026-03-12", "2026-03-11", "2026-03-10", "2026-03-09"]
    rtitle = t("晶片需求回溫，市場等待利率決策", "Chip demand recovers while markets wait for the rate decision")
    reps = [{"category": cat["name"], "category_id": "k1", "date": d, "title": rtitle, "created": NOW - 1200 - i * 86400, "kind": "day", "start": d, "count": 4,
             "version": 1, "video_ids": ["demo0"], "id": f"demo/{d}"} for i, d in enumerate(days)]
    reps.append({**reps[0], "date": "2026-03-15", "start": "2026-03-09", "kind": "week", "id": "demo/w", "created": NOW - 250000})
    md = t("""## 今日總覽
四個節目今天都談到晶片需求回溫，對庫存去化的速度看法不同。利率決策前，多數主持人建議先看通膨數字。

## 主題整合
### 晶片與供應鏈
- 訂單能見度拉長到下半年（晨間市場筆記）
- 記憶體報價連三個月上漲，供給仍然偏緊（週末讀財報）
### 利率與匯率
- 就業數據降溫，決策可能偏向觀望（總經小教室）

## 共識與分歧
- **共識**：資料中心的用電與散熱是擴建瓶頸
- **分歧**：庫存要一季還是兩季才能回到正常

## 一句話結論
需求回溫是共識，速度要看接下來的庫存與利率。""", """## Overview
All four shows talked about chip demand recovering but disagree on how fast inventories will clear. Before the rate decision, most hosts suggest watching inflation first.

## Topics
### Chips and supply chain
- Orders are now visible into the second half (Morning Market Notes)
- Memory prices rose for a third month as supply stays tight (Weekend Earnings)
### Rates and currency
- Cooler job data points to a wait-and-see decision (Macro Classroom)

## Agreement and disagreement
- **Agree**: power and cooling limit data center growth
- **Disagree**: one quarter or two until inventories are normal

## Conclusion in one sentence
Demand is recovering; inventories and rates will set the pace.""")
    rep = {**reps[0], "key": days[0], "engine": "qwen3:14b", "markdown": "# x\n" + md, "report_md": "# x\n" + md, "history": [], "changes": None, "latest_version": 1,
           "is_old": False, "videos": [{"id": v["id"], "channel": v["channel"], "title": v["title"], "name": "", "url": "", "published": v["published"],
                                       "duration": 1800, "label": v["title"]} for v in vids[:4]]}
    q = t("各節目對晶片需求的看法有什麼不同？", "How do the shows differ on chip demand?")
    a = t("四個節目都認為需求正在回溫，差別在速度：\n\n- **晨間市場筆記**：訂單能見度已到下半年 [1]\n- **週末讀財報**：記憶體供給偏緊，報價會先反映 [2]\n- **科技慢慢聊**：要等電力與散熱跟上，擴建才會加速 [3]",
          "All four see demand recovering. They differ on the pace:\n\n- **Morning Market Notes**: orders are visible into the second half [1]\n- **Weekend Earnings**: memory supply is tight, so prices move first [2]\n- **Slow Tech Talk**: expansion waits for power and cooling [3]")
    conv = {"id": "demo", "title": q, "created": NOW, "updated": NOW, "scope": {}, "turns": [{"q": q, "a": a, "scope": {}, "t": NOW, "took": 8.3, "sources": [
        {"n": n + 1, "kind": "seg", "ref": vids[i]["id"], "channel": vids[i]["channel"], "title": vids[i]["title"], "date": "2026-03-18", "t": 312.0 + 95 * n,
         "url": "https://example.com/", "src": "yt"} for n, i in enumerate((0, 3, 1))]}]}
    detail = {**vids[0], "display_name": "", "video_title": vids[0]["title"], "name": "", "language": "", "transcript_source": "Whisper 語音辨識", "engine": "qwen3:14b",
              "vision": "", "settings": {**st, "source": "https://example.com/", "meta": {}}, "notes_md": liners[0], "frames": [], "files": [],
              "segments": [{"start": 5.0, "end": 9.0, "text": liners[0]}], "summary": {"title": titles[0], "one_liner": liners[0], "key_points": [f"{x} [02:56]" for x in liners[:3]],
              "chapters": [{"t": "00:05", "sec": 5.0, "title": titles[0], "desc": liners[0]}], "details_md": liners[1], "conclusion_md": liners[2], "markdown": ""}}
    bk = {"auto": True, "time": "03:00", "last": "2026-03-18 03:00", "last_result": "完成：沒有變動，已上傳到 GitHub", "last_auto_day": "", "check": []}
    return {
        "version": {"ui": 1}, "jobs": {"jobs": jobs, "queued": 3, "running": 1, "by_id": {}, "by_name": {}, "failed": 0, "idle": False},
        "status": {"paused": False, "remote": True, "quiet": "", "idle": False}, "videos": vids, "reports": reps, f"reports/{reps[0]['id']}": rep, "videos/demo0": detail,
        "options": {"codex_models": [], "ollama_ok": True, "ollama_models": [{"name": "qwen3:14b", "size_gb": 9.3, "vision": False, "embed": False}], "claude_ok": True,
                    "codex_ok": False, "recommend": {"text": {"ollama": "qwen3:14b", "claude": "sonnet", "codex": ""}, "vision": "qwen2.5vl:7b", "whisper": "turbo"}},
        "presets": {"default": "std", "presets": [{"id": "std", "name": "標準", "icon": "⭐", "settings": st}, {"id": "fast", "name": "快速", "icon": "⚡", "settings": {**st, "effort": "fast"}},
                                                  {"id": "deep", "name": "深入", "icon": "🧠", "settings": {**st, "effort": "deep"}}]},
        "glossary": {"terms": ["NVIDIA"], "fixes": {"NVIDEA": "NVIDIA"}},
        "push": {"telegram": {"token_set": True, "token_mask": "123456…demo", "chat_id": "1", "enabled": True},
                 "sections": [{"key": "overview", "name": "總覽"}, {"key": "conclusion", "name": "一句話結論"}, {"key": "link", "name": "完整報告連結"}], "default_sections": ["overview"]},
        "config": {"port": 8765, "remote_enabled": True, "db_backup": {**bk, "folder": "D:\\Backup", "skip_frames": True}, "code_backup": {**bk, "repo": "https://github.com/you/taco"},
                   "state": {"db": {"running": False, "stage": "", "started": 0}, "code": {"running": False, "stage": "", "started": 0}}, "secrets_file": "secrets.txt", "secrets_count": 0,
                   "git": True, "running_port": 8765, "idle": {"enabled": True, "minutes": 5},
                   "quiet": {"enabled": False, "days": [0, 1], "from": "05:50", "to": "07:50", "skip_holidays": True}, "market": {"open_today": True, "until": "2026-12-31"}},
        "remote": {"ok": True, "url": "https://pc.example.ts.net:8765/", "error": "", "enabled": True}, "autorestart": {"enabled": True, "boot": True, "task": True, "log": []},
        "failed": [], "excluded": [], "backfill/status": {}, "watch": {"interval_min": 30, "channels": channels, "categories": [cat]},
        "ask/status": {"indexing": False, "progress": "", "last_sync": NOW, "error": "", "chunks": 5210, "docs": 46},
        "ask/history": [{"id": "demo", "title": q, "created": NOW, "updated": NOW, "turns": 1, "scope": {}}], "ask/history/demo": conv}


def serve(lang: str, tmp: Path) -> ThreadingHTTPServer:
    data = demo(lang)
    clock = ("<script>(()=>{const D=Date,N=%d;window.Date=class extends D{constructor(...a){a.length?super(...a):super(N)}static now(){return N}};"
             "try{localStorage.setItem('tva.lang','\"%s\"')}catch{}})();addEventListener('load',()=>{if(location.hash==='#ask/demo')setTimeout(()=>askOpen('demo'),800)})</script>"
             "<style>*{animation:none!important;transition:none!important;caret-color:transparent!important}</style>" % (NOW * 1000, lang))

    class H(BaseHTTPRequestHandler):
        def do_GET(self):
            p = unquote(urlsplit(self.path).path)
            if p == "/":
                body, ext = (STATIC / "index.html").read_text(encoding="utf-8").replace("<head>", "<head>" + clock, 1).encode("utf-8"), ".html"
            elif p.startswith("/api/"):
                body, ext = json.dumps(data.get(p[5:], []), ensure_ascii=False).encode("utf-8"), ".json"
            else:
                f = (STATIC / p[8:]) if p.startswith("/static/") else (tmp / p.lstrip("/"))
                if not f.is_file():
                    return self.send_error(404)
                body, ext = f.read_bytes(), f.suffix
            self.send_response(200)
            self.send_header("Content-Type", TYPES.get(ext, "application/octet-stream"))
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass
    s = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=s.serve_forever, daemon=True).start()
    return s


def run_edge(url: str, tmp: Path, *args: str) -> bytes:
    prof = tempfile.mkdtemp(dir=tmp)
    r = subprocess.run([edge(), "--headless=new", "--disable-gpu", "--hide-scrollbars", "--no-first-run", "--lang=zh-TW", f"--user-data-dir={prof}",
                        "--virtual-time-budget=6000", *args, url], capture_output=True, timeout=90, creationflags=0x08000000)
    return r.stdout


def shot(url: str, out: Path, w: int, h: int, tmp: Path, scale: float = 1.5) -> None:
    """拍到連續兩張一樣的才算數（避免拍到還沒載入完的畫面）"""
    last = None
    for _ in range(6):
        out.unlink(missing_ok=True)
        run_edge(url, tmp, f"--window-size={w},{h}", f"--force-device-scale-factor={scale}", f"--screenshot={out}")
        cur = out.read_bytes() if out.exists() else None
        if cur and cur == last:
            return
        last = cur
    raise RuntimeError(f"截圖失敗：{out.name}")


def parallel(fn, items: list, n: int = 3) -> None:
    with ThreadPoolExecutor(n) as ex:
        list(ex.map(fn, items))      # 有錯會在這裡丟出來，不會產生缺圖的介紹圖


# ------------------------------------------------------------------ 介紹圖
TEXT = {
    "zh": {"sub": "追蹤 · 分析 · 濃縮 · 整理", "lead": "自動追蹤你關注的頻道和 Podcast，<br>聽完、看完寫成<em>摘要</em>與<em>每日 / 每週整合報告</em>，<br>還能直接對內容<em>發問</em>。",
           "cards": [("T", "Track", "追蹤", "#E6A317", ["YouTube 頻道與 Podcast 有新集數自動排入分析", "平常每 30 分鐘檢查，指定時段可每 5 分鐘", "可略過 Shorts、會員影片，直播等結束再分析"]),
                     ("A", "Analyze", "分析", "#D9480F", ["Whisper 轉逐字稿，本機 AI 寫摘要與章節時間軸", "可用視覺模型讀畫面裡的圖表與字卡", "詞彙表修正聽錯的人名與專有名詞"]),
                     ("C", "Condense", "濃縮", "#5A9E35", ["同分類、同一天的內容交叉比對成每日報告", "標註來源，列出共識、分歧與一句話結論", "每週彙整週報，有新內容自動重寫"]),
                     ("O", "Organize", "整理", "#7A4A2B", ["資料庫月曆依日期、頻道歸檔，可搜尋篩選", "問答附出處，點一下跳回原始時間點", "報告完成自動推送到 Telegram"])],
           "caps": {"home": "總覽", "library": "資料庫月曆", "report": "每日整合報告", "ask": "問答附出處"},
           "foot": [("電腦", "開機在系統匣執行，<br>點圖示開網頁介面"), ("手機", "Tailscale 遠端連回，<br>加入主畫面變 app"), ("本機 AI", "不用 API 費用，<br>也可改用 Claude / Codex"), ("繁中 / English", "介面可切換語言，<br>MIT 授權開放原始碼")],
           "end": "TACO — 把一堆影片和 Podcast，整理成一口吃得下的分量", "note": "畫面中的頻道與內容為示範資料"},
    "en": {"sub": "Your channels and podcasts, in bite-sized form", "lead": "Follows the channels and podcasts you care about,<br>turns them into <em>summaries</em> and <em>daily / weekly reports</em>,<br>and lets you <em>ask questions</em> about all of it.",
           "cards": [("T", "Track", "", "#E6A317", ["New videos and episodes are queued for you", "Checks every 30 min, or 5 in set windows", "Skips Shorts; waits for streams to end"]),
                     ("A", "Analyze", "", "#D9480F", ["Transcripts, summaries and chapters", "Optional vision model reads charts and slides", "A glossary fixes misheard names and terms"]),
                     ("C", "Condense", "", "#5A9E35", ["Daily reports compare your channels", "Sources, agreement and disagreement", "Weekly reports; rewritten when new items arrive"]),
                     ("O", "Organize", "", "#7A4A2B", ["Library calendar by date and channel, with search", "Answers cite sources; click to jump to that moment", "Finished reports are pushed to Telegram"])],
           "caps": {"home": "Overview", "library": "Library calendar", "report": "Combined daily report", "ask": "Answers with sources"},
           "foot": [("PC", "Runs in the system tray,<br>opens in your browser"), ("Phone", "Connect over Tailscale,<br>add it to the home screen"), ("Local AI", "No API fees, or use<br>Claude / Codex instead"), ("English / 繁中", "Switch the interface language;<br>open source, MIT license")],
           "end": "TACO — a pile of videos and podcasts, made bite-sized", "note": "Channels and content shown are demo data. AI output is written in Traditional Chinese."},
}


def poster(lang: str) -> str:
    x = TEXT[lang]
    cards = "".join(f'<div class="c"><i style="background:{col}">{k}</i><div><h3>{en}<small>{loc}</small></h3><ul>' + "".join(f"<li>{html.escape(b)}</li>" for b in bs) + "</ul></div></div>"
                    for k, en, loc, col, bs in x["cards"])
    figs = "".join(f'<figure><img src="/{lang}_{k}.png"><figcaption>{v}</figcaption></figure>' for k, v in x["caps"].items())
    foot = "".join(f"<div><b>{a}</b><p>{b}</p></div>" for a, b in x["foot"])
    return f"""<!doctype html><meta charset="utf-8"><style>
*{{box-sizing:border-box;margin:0}}body{{width:1200px;background:#FAF0E2;color:#3A2A1E;font-family:"Segoe UI","Microsoft JhengHei UI",sans-serif;padding:56px 56px 40px}}
.top{{display:flex;gap:36px;align-items:center}}.top img{{width:168px;height:168px;border-radius:36px;box-shadow:0 5px 0 #E3CDA6}}h1{{font-size:100px;line-height:1;font-weight:600}}
.tg{{font-size:31px;font-weight:600;color:#8A5A24;margin-top:8px}}.tg b{{color:#D9480F}}.sb{{font-size:23px;font-weight:600;margin-top:4px}}
.mid{{display:flex;gap:28px;margin-top:36px;align-items:stretch}}.lead{{flex:1;border:3px solid #3A2A1E;border-radius:26px;background:#FFF9EC;padding:30px 34px;font-size:{30 if lang == 'zh' else 27}px;line-height:1.65;font-weight:600;display:flex;align-items:center}}
em{{font-style:normal;color:#D9480F}}.g{{display:grid;grid-template-columns:1fr 1fr;gap:20px;margin-top:24px}}
.c{{border:3px solid #3A2A1E;border-radius:22px;background:#fff;padding:22px;display:flex;gap:18px}}.c i{{flex:none;width:64px;height:64px;border-radius:15px;border:3px solid #3A2A1E;color:#fff;font:600 38px/58px "Segoe UI";text-align:center}}
h3{{font-size:25px;font-weight:600}}h3 small{{font-size:17px;color:#9A8573;margin-left:9px}}ul{{padding-left:19px;margin-top:5px;font-size:17px;line-height:1.55}}li::marker{{color:#E6A317}}
.s{{display:grid;grid-template-columns:1fr 1fr;gap:22px;margin-top:28px}}figure img{{width:100%;display:block;border-radius:14px;border:2px solid #D9C4A3;box-shadow:0 8px 22px rgba(58,42,30,.14)}}figcaption{{text-align:center;font-size:18px;font-weight:600;margin-top:9px;color:#6B5340}}
.ph{{flex:none;width:236px;height:330px;border:9px solid #3A2A1E;border-radius:32px;overflow:hidden;background:#fff}}.ph img{{width:100%;display:block}}
.f{{display:grid;grid-template-columns:repeat(4,1fr);gap:16px;margin-top:30px}}.f div{{background:#3A2A1E;border-radius:20px;padding:20px 22px;color:#F5EAD8}}.f b{{color:#FFC233;font-size:21px}}.f p{{font-size:16px;line-height:1.5;margin-top:5px}}
.e{{text-align:center;color:#9A8573;margin-top:28px;font-size:18px}}.n{{font-size:14px;margin-top:5px}}</style>
<div class="top"><img src="/static/icon-512.png"><div><h1>TACO</h1><div class="tg"><b>T</b>rack · <b>A</b>nalyze · <b>C</b>ondense · <b>O</b>rganize</div><div class="sb">{x['sub']}</div></div></div>
<div class="mid"><div class="lead"><div>{x['lead']}</div></div><div class="ph"><img src="/{lang}_phone.png"></div></div>
<div class="g">{cards}</div><div class="s">{figs}</div><div class="f">{foot}</div><div class="e">{x['end']}<div class="n">{x['note']}</div></div>"""


def digest() -> str:
    h = hashlib.sha256()
    for f in (STATIC / "index.html", STATIC / "i18n.js", STATIC / "en.json", Path(__file__)):
        h.update(f.read_bytes().replace(b"\r\n", b"\n"))
    return h.hexdigest()[:16]


def make(force: bool = False) -> bool:
    """有需要才重畫；回傳有沒有重畫"""
    from PIL import Image, ImageChops
    try:
        old = json.loads(STAMP.read_text(encoding="utf-8"))["version"]
    except Exception:
        old = ""
    if old == digest() and not force and all((DOCS / n).exists() for n in OUT.values()):
        return False
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
        tmp = Path(td)
        for lang, name in OUT.items():
            s = serve(lang, tmp)
            base = f"http://127.0.0.1:{s.server_port}/"
            parallel(lambda x: shot(base + "#" + x[1][0], tmp / f"{lang}_{x[0]}.png", x[1][1], x[1][2], tmp), list(SHOTS.items()))
            (tmp / "poster.html").write_text(poster(lang), encoding="utf-8")
            big = tmp / f"{lang}_poster.png"
            shot(base + "poster.html", big, 1200, 2600, tmp)
            im = Image.open(big).convert("RGB")
            box = ImageChops.difference(im, Image.new("RGB", im.size, im.getpixel((2, im.height - 2)))).getbbox()
            im.crop((0, 0, im.width, min(im.height, box[3] + 60))).quantize(256, dither=Image.Dither.NONE).save(DOCS / name, optimize=True)
            s.shutdown()
    STAMP.write_text(json.dumps({"version": digest()}) + "\n", encoding="utf-8")
    return True


def check() -> list[str]:
    """英文模式下逐頁看畫面，回傳還留著中文的文字"""
    pages = ["home", "library", "day/2026-03-18", "video/demo0", "ask", "ask/demo", "new", "queue", "watch", "reports", "report/demo%2F2026-03-18"]
    pages += [f"settings/{x}" for x in ("presets", "glossary", "push", "quiet", "remote", "backup", "system", "storage", "modules", "about")]
    found: dict[str, str] = {}
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
        s = serve("en", Path(td))

        def one(p):
            for _ in range(5):
                dom = run_edge(f"http://127.0.0.1:{s.server_port}/#{p}", Path(td), "--window-size=1280,900", "--dump-dom").decode("utf-8", "replace")
                if 'class="page"' in dom and 'data-ready="en"' in dom and "Loading…" not in dom:
                    break
            else:
                found[f"（{p} 沒有畫出來）"] = p
            dom = re.sub(r"<script.*?</script>|<[^>]*data-noi18n.*?</div>", "", dom[dom.find("<body"):], flags=re.S)
            for a in re.findall(r'(?:title|placeholder|alt)="([^"]*)"', dom) + re.split(r"<[^>]*>", dom):
                a = html.unescape(a).strip()
                if re.search(r"[\u4e00-\u9fff]", a.replace("output\\報告", "")):
                    found.setdefault(a, p)
        parallel(one, pages, 4)
        s.shutdown()
    return [f"{p}：{a}" for a, p in found.items()]


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    if "--check" in sys.argv:
        r = check()
        print("\n".join(r) if r else "英文畫面沒有留下中文。")
        sys.exit(1 if r else 0)
    t0 = time.time()
    print("已重畫介紹圖" if make("--force" in sys.argv) else "介面沒有變動，介紹圖不用重畫", f"（{time.time() - t0:.0f} 秒）")
