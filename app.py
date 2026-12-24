"""take_video_apart 網頁介面 + 系統匣圖示。

雙擊「Take Video Apart」捷徑啟動：
  - 在 http://127.0.0.1:8765 開本機網頁介面並自動開啟瀏覽器
  - 系統匣出現 T 圖示：左鍵 = 打開介面，右鍵選單 = 打開介面 / 結束
  - 結束時會停止進行中的工作、釋放 Ollama 顯存，程式完全關閉
"""
from __future__ import annotations

import json
import mimetypes
import os
from dataclasses import asdict
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.parse
import uuid
import copy
import html
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import tva_core as core
import tva_watch as watch
import tva_report as report
import tva_mentions as mentions
import tva_relevance as rel

# 股票等嚴格分類（分類設定 strict）：摘要只根據逐字稿＋自我檢查、分析完產生點名紀錄
core.STRICT_HOOK = mentions.is_strict
core.RELEVANCE_HOOK = rel.check
mentions.EXTRA_STATUS = lambda: backfill_status()
core.MENTIONS_HOOK = mentions.run_for_episode
import tva_ask as ask
import tva_push as push
import tva_config as config
import tva_backup as backup

HOST, PORT = "127.0.0.1", config.port()   # 埠號在 config.json（安裝時或設定頁可改，改了要重新啟動）
URL = f"http://{HOST}:{PORT}/"
STATIC = core.HERE / "static"
mimetypes.add_type("application/manifest+json", ".webmanifest")
UPLOADS = core.HERE / "uploads"

JOBS: dict[str, core.Job] = {}
PENDING: list[str] = []          # 排隊中的工作 id（依序）
RUNNING: list[str] = []          # 正在跑的工作 id（最多 1 個）
QLOCK = threading.Condition()
QUEUE_FILE = core.HERE / "queue.json"
SHUTTING_DOWN = False
PAUSED = False                   # 暫停佇列：進行中的做完就停，排隊的不動
PRESETS_FILE = core.HERE / "presets.json"
DEFAULT_PRESETS = [
    {"id": "std", "name": "標準", "icon": "⭐", "settings": {"lang": "auto", "whisper": "turbo", "backend": "ollama", "model": "qwen3:14b",
     "effort": "normal", "vision_model": "qwen2.5vl:7b", "vision_frames": 24, "translate": True, "cookies_browser": ""}},
    {"id": "fast", "name": "快速", "icon": "⚡", "settings": {"lang": "auto", "whisper": "small", "backend": "ollama", "model": "qwen3:14b",
     "effort": "fast", "vision_model": "", "vision_frames": 0, "translate": True, "cookies_browser": ""}},
    {"id": "deep", "name": "深入", "icon": "🧠", "settings": {"lang": "auto", "whisper": "large", "backend": "claude", "model": "sonnet",
     "effort": "deep", "vision_model": "qwen2.5vl:7b", "vision_frames": 40, "translate": True, "cookies_browser": ""}},
]


def load_presets() -> dict:
    try:
        d = json.loads(PRESETS_FILE.read_text(encoding="utf-8"))
        if d.get("presets"):
            return d
    except Exception:
        pass
    return {"default": "std", "presets": DEFAULT_PRESETS}


def search_videos(q: str) -> list[dict]:
    """影片庫全文搜尋：標題、總結、逐字稿"""
    q = q.strip().lower()
    hits = []
    if not q:
        return hits
    for d in core.video_dirs():
        rf = core.fp(d, "result.json")
        if not rf.exists():
            continue
        where, snip = "", ""
        for label, f in (("總結", core.fp(d, "SUMMARY.md")), ("逐字稿", core.fp(d, "transcript.txt"))):
            try:
                txt = f.read_text(encoding="utf-8")
            except Exception:
                continue
            i = txt.lower().find(q)
            if i >= 0:
                where, snip = label, txt[max(0, i - 30): i + len(q) + 50].replace("\n", " ")
                break
        if where or q in d.name.lower():
            hits.append({"id": core.vid_of(d), "where": where or "標題", "snippet": snip})
    return hits
LOG_FILE = core.HERE / "tva_app.log"

RECOMMEND = {
    "text": {"ollama": "qwen3:14b", "claude": "sonnet", "codex": ""},
    "vision": "qwen2.5vl:7b",
    "whisper": "turbo",
}


def logline(msg: str) -> None:
    try:
        with LOG_FILE.open("a", encoding="utf-8") as f:
            f.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {msg}\n")
    except Exception:
        pass


def install_crash_log() -> None:
    """程式當掉時把原因寫進紀錄檔（pythonw 沒有主控台，錯誤訊息本來會直接消失）"""
    import faulthandler
    import traceback
    try:
        f = open(core.HERE / "tva_crash.log", "a", encoding="utf-8", buffering=1)
        f.write(f"\n===== {time.strftime('%Y-%m-%d %H:%M:%S')} TACO 啟動 =====\n")
        faulthandler.enable(f)          # 原生層當掉（存取違規等）也會留下各執行緒的位置
        if sys.stderr is None or getattr(sys.stderr, "name", "") == os.devnull:
            sys.stderr = f
        if sys.stdout is None:
            sys.stdout = f
    except Exception as e:
        logline(f"crash log setup failed: {e}")

    def hook(t, v, tb, where="main"):
        logline(f"CRASH in {where}: " + "".join(traceback.format_exception(t, v, tb))[-3000:])
    sys.excepthook = hook
    threading.excepthook = lambda a: hook(a.exc_type, a.exc_value, a.exc_traceback, getattr(a.thread, "name", "thread"))


# ------------------------------------------------------------------ 失敗清單
FAILED_FILE = core.HERE / "data" / "failed.json"
FAILED: list[dict] = []
NO_RETRY = ("抓不到聲音", "已排除", "會員專屬", "Private video", "Video unavailable")


def job_key(st: core.Settings) -> str:
    return (st.meta or {}).get("key") or core.slug_for(st.source)


def load_failed() -> None:
    try:
        FAILED[:] = json.loads(FAILED_FILE.read_text(encoding="utf-8"))
    except Exception:
        FAILED[:] = []


def save_failed() -> None:
    try:
        core.write_atomic(FAILED_FILE, json.dumps(FAILED, ensure_ascii=False, indent=1))
    except Exception as e:
        logline(f"save failed list error: {e}")


def on_job_failed(job: core.Job) -> None:
    """分析失敗：暫時性的錯誤自動重試一次（排在前面第 6 個，讓顯示卡先喘口氣）；再失敗就記進失敗清單"""
    st = job.settings
    if st.source.startswith((report.PREFIX, rel.PREFIX)):
        return
    err = job.error or ""
    if st.attempt < 1 and not any(k in err for k in NO_RETRY):
        st2 = copy.deepcopy(st)
        st2.attempt = st.attempt + 1
        again = core.Job(id=uuid.uuid4().hex[:10], settings=st2)
        again.say(f"上次失敗（{err[:80]}），自動重試一次")
        with QLOCK:
            JOBS[again.id] = again
            PENDING.insert(min(5, len(PENDING)), again.id)
            save_queue()
            QLOCK.notify_all()
        logline(f"auto retry {job.id} -> {again.id}: {err[:80]}")
        return
    key = job_key(st)
    with QLOCK:
        FAILED[:] = [f for f in FAILED if f.get("key") != key]
        FAILED.insert(0, {"key": key, "label": st.label or st.display_name or job.title or st.source, "error": err[:300],
                          "time": time.strftime("%Y-%m-%d %H:%M"), "channel": (st.meta or {}).get("channel") or (st.label or "").split("｜")[0],
                          "settings": asdict(st)})
        save_failed()


def on_job_done(job: core.Job) -> None:
    key = job_key(job.settings)
    with QLOCK:
        if any(f.get("key") == key for f in FAILED):
            FAILED[:] = [f for f in FAILED if f.get("key") != key]
            save_failed()
        # 做完的工作紀錄只留最近 200 筆，免得開很多天後越積越多
        ids = set(RUNNING) | set(PENDING)
        old = sorted((j for j in JOBS.values() if j.id not in ids), key=lambda j: -j.created)[200:]
        for j in old:
            JOBS.pop(j.id, None)


def requeue_failed(key: str = "") -> int:
    with QLOCK:
        pick = [f for f in FAILED if not key or f.get("key") == key]
        have = {job_key(JOBS[j].settings) for j in RUNNING + PENDING if j in JOBS}
        n = 0
        for f in pick:
            if f["key"] in have:
                continue
            fields = {k: v for k, v in (f.get("settings") or {}).items() if k in core.Settings.__dataclass_fields__}
            st = core.Settings(**fields)
            st.attempt, st.redo = 1, False   # 手動重排的不再自動重試，再失敗就回到清單
            job = core.Job(id=uuid.uuid4().hex[:10], settings=st)
            job.say(f"從失敗清單重新排入：{st.label or st.source}")
            JOBS[job.id] = job
            PENDING.insert(prio_slot(), job.id)
            n += 1
        FAILED[:] = [f for f in FAILED if f not in pick]
        save_failed()
        if n:
            save_queue()
            QLOCK.notify_all()
    return n


# ------------------------------------------------------------------ queue
def save_queue() -> None:
    """把未完成（進行中＋排隊中）的工作寫進 queue.json，程式重開後會接著做。呼叫者需持有 QLOCK。"""
    if SHUTTING_DOWN:
        return
    items = [asdict(JOBS[i].settings) for i in RUNNING + PENDING if i in JOBS]
    try:
        core.write_atomic(QUEUE_FILE, json.dumps(items, ensure_ascii=False, indent=1))
    except Exception as e:
        logline(f"save queue failed: {e}")


def enqueue(st: core.Settings, note: str = "已加入佇列", save: bool = True) -> core.Job:
    job = core.Job(id=uuid.uuid4().hex[:10], settings=st)
    job.say(f"{note}：{st.display_name or st.source}")
    with QLOCK:
        JOBS[job.id] = job
        PENDING.append(job.id)
        if save:
            save_queue()
        QLOCK.notify_all()
    return job


def is_final_redo(jid: str) -> bool:
    """名稱含「統一規則」的整批重做：永遠排在佇列最後"""
    j = JOBS.get(jid)
    return bool(j and "統一規則" in (j.settings.display_name or ""))


def prio_slot() -> int:
    """優先工作（每天新集數、近兩天日報）插入的位置：排在已經在前面的優先工作之後。呼叫者需持有 QLOCK。"""
    last = -1
    for i, jid in enumerate(PENDING):
        j = JOBS.get(jid)
        if j and j.settings.priority:
            last = i
    return last + 1


def tail_slot() -> int:
    """一般工作排在最後，但在「統一規則」整批重做之前。呼叫者需持有 QLOCK。"""
    return next((i for i, jid in enumerate(PENDING) if is_final_redo(jid)), len(PENDING))


def restore_queue() -> None:
    if not QUEUE_FILE.exists():
        return
    try:
        items = json.loads(QUEUE_FILE.read_text(encoding="utf-8"))
    except Exception:
        return
    for it in items:
        fields = {k: v for k, v in it.items() if k in core.Settings.__dataclass_fields__}
        enqueue(core.Settings(**fields), "從上次未完成的佇列恢復", save=False)
    with QLOCK:
        save_queue()
    if items:
        logline(f"restored {len(items)} queued jobs")


def queue_position(job_id: str) -> int:
    try:
        return PENDING.index(job_id) + 1
    except ValueError:
        return 0


def prune_queue() -> int:
    """排隊中、還沒開始的分析工作：標題含排除關鍵字的直接移出佇列（記到「已排除」）"""
    n = 0
    with QLOCK:
        for jid in list(PENDING):
            job = JOBS.get(jid)
            st = job.settings if job else None
            if not st or st.relevance_ok or st.redo or st.source.startswith((report.PREFIX, mentions.PREFIX, rel.PREFIX)):
                continue
            cat = rel.cat_for(st)
            if not rel.enabled(cat):
                continue
            how, w = rel.kw_decide(cat, rel.title_of(st))
            if how == "exclude":
                PENDING.remove(jid)
                job.status = "cancelled"
                job.error = f"已排除（跟交易市場無關）：標題含排除關鍵字「{w}」"
                job.say(job.error, "已排除")
                rel.record(st, cat, rel.title_of(st), "標題", f"標題含排除關鍵字「{w}」")
                n += 1
        if n:
            save_queue()
    if n:
        logline(f"relevance: removed {n} queued jobs by keywords")
    return n


def worker() -> None:
    """佇列工作迴圈；迴圈本身出錯（不是單一工作失敗）就記下來、等幾秒再繼續，不讓整個佇列停掉"""
    import traceback
    while True:
        try:
            _worker_loop()
        except Exception:
            logline("CRASH in worker loop: " + traceback.format_exc()[-3000:])
            with QLOCK:
                RUNNING.clear()
            time.sleep(5)


def _worker_loop() -> None:
    while True:
        with QLOCK:
            while not PENDING or PAUSED or in_quiet():
                QLOCK.wait(30 if PENDING and not PAUSED else None)
            jid = PENDING.pop(0)
            RUNNING[:] = [jid]
            save_queue()
        job = JOBS[jid]
        if not job.cancel_flag.is_set():
            logline(f"start job {job.id} {job.settings.source}")
            is_report = job.settings.source.startswith(report.PREFIX)
            is_mentions = job.settings.source.startswith(mentions.PREFIX)
            if job.settings.source.startswith(rel.PREFIX):  # 篩選已分析集數：不觸發報告、點名、通知
                rel.run_scan(job, on_off=lambda d, cat: mentions.remove_episode(d, cat))
                logline(f"end job {job.id} {job.status} {job.error}")
                with QLOCK:
                    RUNNING.clear()
                    save_queue()
                continue
            (report.run_report_job if is_report else mentions.run_job if is_mentions else core.run_job)(job)
            logline(f"end job {job.id} {job.status} {job.error}")
            if job.status == "done" and is_report:
                if job.video_id:
                    notify("每日報告完成", job.title)
                    threading.Thread(target=auto_push, args=(job.video_id.removeprefix(report.PREFIX),), daemon=True).start()
            elif job.status == "done" and not is_mentions:
                notify("影片分析完成", job.title or job.settings.display_name or job.video_id)
            if job.status == "done" and not is_report:
                try:
                    channel_done_check(job, is_mentions)
                except Exception as e:
                    logline(f"channel mentions export failed: {e}")
            if job.status == "done" and not is_report and not is_mentions:
                try:
                    auto_rewrite(job)
                except Exception as e:
                    logline(f"auto rewrite check failed: {e}")
            if job.status == "done":
                ask.sync_async()  # 新內容／新報告補進問答索引
                on_job_done(job)
            elif job.status == "error":
                on_job_failed(job)
                notify("影片分析失敗", f"{job.title or job.settings.source}：{job.error}")
        with QLOCK:
            RUNNING.clear()
            save_queue()


# ------------------------------------------------------------------ 每日暫停時段
# 每天暫停佇列、讓出本機模型的時段：在 config.json 的 personal.quiet，預設關閉
QUIET_STATE = {"paused_day": "", "resumed_day": ""}
LAST_MENTION = {"title": "", "t": 0.0}


def quiet_cfg() -> dict:
    return config.personal("quiet")


def in_quiet() -> bool:
    c = quiet_cfg()
    return bool(c["enabled"]) and c["from"] <= time.strftime("%H:%M") < c["to"]


def quiet_guard() -> None:
    """到了暫停時段：中斷正在跑的工作（放回佇列最前面）、卸載本機模型、回報點名進度；時段結束自動繼續"""
    while True:
        try:
            today = time.strftime("%Y-%m-%d")
            if in_quiet() and QUIET_STATE["paused_day"] != today:
                QUIET_STATE["paused_day"] = today
                with QLOCK:
                    for jid in list(RUNNING):
                        job = JOBS.get(jid)
                        if not job:
                            continue
                        again = core.Job(id=uuid.uuid4().hex[:10], settings=copy.deepcopy(job.settings))
                        again.say("暫停時段被中斷，時段結束後重新開始")
                        JOBS[again.id] = again
                        PENDING.insert(0, again.id)
                        job.cancel()
                    save_queue()
                time.sleep(5)
                for m in core.ollama_loaded():
                    core.ollama_unload(m)
                c = quiet_cfg()
                why = f"，{c['reason']}" if c["reason"] else ""
                msg = (f"TACO 暫停（{c['from']}–{c['to']}{why}）\n" + mentions.progress_text(LAST_MENTION)).strip()
                logline("quiet start: " + msg.replace("\n", " ／ "))
                notify("TACO 暫停", msg)
                try:
                    if push.load()["telegram"].get("chat_id"):
                        push.send(html.escape(msg))
                except Exception as e:
                    logline(f"quiet push failed: {e}")
            elif not in_quiet() and QUIET_STATE["paused_day"] == today and QUIET_STATE["resumed_day"] != today:
                QUIET_STATE["resumed_day"] = today
                logline("quiet end: 佇列繼續")
                with QLOCK:
                    QLOCK.notify_all()
        except Exception as e:
            logline(f"quiet guard error: {e}")
        time.sleep(15)


BF_CACHE = {"t": 0.0, "videos": []}


def _job_pub_day(st: core.Settings) -> str:
    """佇列裡工作的發布日期：Podcast 有 meta；YouTube 只能從標題猜，猜不到回傳空字串"""
    pub = (st.meta or {}).get("published")
    if pub:
        return core.local_date(float(pub))
    m = re.search(r"(20[2-3]\d)[./-]?(\d{2})[./-]?(\d{2})", st.label or "")
    return f"{m.group(1)}-{m.group(2)}-{m.group(3)}" if m and "01" <= m.group(2) <= "12" else ""


def backfill_status() -> dict:
    """回補進度：已完成、剩餘（依年份、依頻道）、目前補到哪天、預計完成日。
    要統計的範圍在 config.json 的 personal.backfill，沒設定就回傳空的（狀態.json 不會有這一欄，首頁也不顯示）。"""
    goal = config.personal("backfill")
    if not (goal["field"] and goal["from"] and goal["to"]):
        return {}
    now = time.time()
    try:
        bf_start = time.mktime(time.strptime(goal["started"], "%Y-%m-%d %H:%M"))  # 這批回補開始排入的時間
    except ValueError:
        bf_start = 0.0
    if now - BF_CACHE["t"] > 1800:  # 讀全部分析結果約 5 秒，30 分鐘重讀一次
        BF_CACHE.update(t=now, videos=core.list_videos())
    lo, hi = goal["from"], goal["to"]
    done_y, done_c, day_n, oldest = {}, {}, 0, ""
    for v in BF_CACHE["videos"]:
        p = v.get("published")
        if not p:
            continue
        d = core.local_date(float(p))
        if (v.get("created") or 0) >= bf_start and lo <= d <= hi:
            done_y[d[:4]] = done_y.get(d[:4], 0) + 1
            oldest = min(oldest or d, d)
            ch = v.get("channel") or "?"
            done_c[ch] = done_c.get(ch, 0) + 1
        if (v.get("created") or 0) >= now - 86400:
            day_n += 1
    left_y, left_c = {}, {}
    with QLOCK:
        jobs = [JOBS[j].settings for j in RUNNING + PENDING if j in JOBS]
    for st in jobs:
        if st.priority or is_final_redo_st(st) or st.source.startswith((report.PREFIX, mentions.PREFIX, rel.PREFIX)):
            continue
        d = _job_pub_day(st)
        if d and not (lo <= d <= hi):
            continue
        k = d[:4] if d else "日期未知"
        left_y[k] = left_y.get(k, 0) + 1
        ch = (st.meta or {}).get("channel") or (st.label or "").split("｜")[0] or "?"
        left_c[ch] = left_c.get(ch, 0) + 1
    done, left = sum(done_y.values()), sum(left_y.values())
    eta = time.strftime("%Y-%m-%d", time.localtime(now + left / day_n * 86400)) if day_n and left else ""
    return {goal["field"]: {
        "範圍": f"{lo}～{hi}" + goal["range_note"],
        "已完成": done, "剩餘": left, "總數": done + left,
        "目前補到": oldest,
        "已完成依年份": dict(sorted(done_y.items())), "剩餘依年份": dict(sorted(left_y.items())),
        "各頻道": {c: {"已完成": done_c.get(c, 0), "剩餘": left_c.get(c, 0)} for c in sorted(set(done_c) | set(left_c))},
        "最近24小時完成集數": day_n, "預計完成日": eta,
        "說明": goal["note"],
    }}


def is_final_redo_st(st: core.Settings) -> bool:
    return "統一規則" in (st.display_name or "")


def channel_done_check(job: core.Job, is_mentions: bool) -> None:
    """某頻道的補點名工作全部做完（或之後又有新集數產生點名）→ 寫出該頻道的點名紀錄檔"""
    if is_mentions:
        ch = job.settings.label.split("｜", 1)[1] if job.settings.label.startswith("點名｜") else ""
        LAST_MENTION.update(title=job.title, t=time.time())
    else:
        ch = (job.settings.meta or {}).get("channel") or ""
        if not ch:
            d = core.video_dir(job.video_id) if job.video_id else None
            ch = core.ensure_video_info(d).get("channel", "") if d else ""
    if not ch:
        return
    with QLOCK:
        left = [j for j in RUNNING + PENDING if j in JOBS and j != job.id and JOBS[j].settings.label == f"點名｜{ch}"]
    event = ""
    if not left and mentions.channel_has_records(ch):
        f = mentions.export_channel(ch)
        if f:
            logline(f"channel mentions exported: {ch} → {f}")
            if is_mentions:
                notify("點名紀錄：頻道完成", f"{ch} 的點名紀錄已寫出")
                event = f"頻道完成：{ch}（依頻道檔：_點名資料\\依頻道\\{f.stem}.json）"
    st = mentions.write_status(event)
    done = st["回補進度"]["已完成"]
    if is_mentions and not event and done // mentions.BATCH > (done - 1) // mentions.BATCH:
        mentions.write_status(f"一批完成：回補已完成 {done} 集")


NOTIFY = None  # 系統匣啟動後設成 icon.notify，用來跳 Windows 通知


def notify(title: str, msg: str) -> None:
    try:
        if NOTIFY:
            NOTIFY(msg[:250], title[:60])
    except Exception as e:
        logline(f"notify failed: {e}")


def already_queued_or_done(vid: str) -> bool:
    """追蹤頻道用：這支影片是否已經分析過，或已經在佇列裡"""
    with QLOCK:
        for jid in RUNNING + PENDING:
            j = JOBS.get(jid)
            if j and (core.slug_for(j.settings.source) == vid or j.settings.meta.get("key") == vid):
                return True
    d = core.find_video_dir(vid)
    return bool(d and core.fp(d, "result.json").exists())


def watch_enqueue(st: core.Settings, note: str) -> None:
    if st.backend == "ollama" and not st.model:
        st.model = RECOMMEND["text"]["ollama"]
    job = enqueue(st, note)
    with QLOCK:  # 每天的新集數插到最前面；回補的舊集數排在最後（「統一規則」整批重做之前）
        if job.id in PENDING:
            PENDING.remove(job.id)
            PENDING.insert(prio_slot() if st.priority else tail_slot(), job.id)
            save_queue()


def _report_slot(cat_id: str, date: str, only_prio: bool = False) -> int:
    """報告在 PENDING 裡該插入的位置：排在同分類、同一天（或日期未知）最後一支影片之後。呼叫者需持有 QLOCK。"""
    chs = watch.cat_channels(cat_id)
    ids, names = {c["id"] for c in chs}, {c["name"] for c in chs}
    days = set(report.week_days(date)) if report.is_week(date) else {date}
    last = -1
    for i, jid in enumerate(PENDING):
        j = JOBS.get(jid)
        if not j:
            continue
        if j.settings.backfill or (only_prio and not j.settings.priority):  # 回補的舊集數不用等
            continue
        if j.settings.source.startswith(report.PREFIX):  # 週報排在同分類這週的日報之後
            k = j.settings.source[len(report.PREFIX):]
            if report.is_week(date) and k.split("|", 1)[0] == cat_id and k.split("|", 1)[1] in days:
                last = i
            continue
        m = j.settings.meta or {}
        mine = m.get("channel_id") in ids or (j.settings.label.split("｜")[0] in names if j.settings.label else False)
        if not mine:
            continue
        pub = m.get("published")
        if pub and time.strftime("%Y-%m-%d", time.localtime(float(pub))) not in days:
            continue
        last = i
    return last + 1


def auto_rewrite(job: core.Job) -> None:
    """分析完一支影片／一集 Podcast：它所屬分類那一天的日報如果已經產生過，就排入重寫；
    今天的報告時間已經過了、但當時沒內容所以沒產生的，也補產生。同一份報告已在排隊就不重複排。"""
    if job.settings.backfill:  # 補分析舊集數：不逐集重寫報告，補完再一次處理
        return
    d = core.OUTPUT / job.video_id if job.video_id else None
    if not d or not core.fp(d, "result.json").exists():
        return
    meta = core.ensure_video_info(d)
    ch = next((c for c in watch.STATE["channels"] if c["id"] == meta.get("channel_id")), None)
    cat = watch.get_cat(ch.get("category", "")) if ch else None
    if not cat or not cat.get("auto_rewrite", True) or not meta.get("published"):
        return
    date = core.local_date(meta["published"])
    rp = report.report_path(f"{report.cat_dir(cat['name']).name}/{date}")
    today = time.strftime("%Y-%m-%d")
    why = ""
    if rp and rp.exists():
        why = "重寫"
    elif date == today and cat.get("report_enabled") and time.strftime("%H:%M") >= cat.get("report_time", "22:00"):
        why = "補產生"
    if why:
        logline(f"auto {why} report {cat['name']} {date} after {job.video_id}")
        start_report(cat["id"], date, check=False).join(30)  # 等日報排進佇列，週報才排得到它後面
    # 這天在某份已產生的週報範圍內 → 週報也排入重寫（排在這週的日報之後）
    dd = report.data_dir(report.cat_dir(cat["name"]))
    for wf in sorted(dd.glob(report.WEEK_PREFIX + "*.json")) if dd.exists() else []:
        if date in report.week_days(wf.stem):
            logline(f"auto 重寫 weekly {cat['name']} {wf.stem} after {job.video_id}")
            start_report(cat["id"], wf.stem, check=False)


WATCHDOG_FILE = core.HERE / "watchdog.json"  # 自動重開開關（taco_watchdog.pyw 每 3 分鐘讀一次），沒有檔案＝開啟


def watchdog_state() -> dict:
    try:
        on = bool(json.loads(WATCHDOG_FILE.read_text(encoding="utf-8")).get("enabled", True))
    except Exception:
        on = True
    lf = core.HERE / "taco_watchdog.log"
    lines = lf.read_text(encoding="utf-8").splitlines()[-5:] if lf.exists() else []
    return {"enabled": on, "log": lines[::-1]}


def start_report(cat_id: str, date: str, check: bool = True) -> threading.Thread:
    """產生每日報告：今天的報告先檢查分類裡的頻道（新影片排進佇列），報告排在最後，等影片分析完才寫"""
    def run():
        cat = watch.get_cat(cat_id)
        if not cat:
            return
        if check and date.removeprefix(report.WEEK_PREFIX) == time.strftime("%Y-%m-%d"):
            for ch in watch.cat_channels(cat_id):
                if ch.get("enabled", True):
                    watch.check_channel(ch["id"], watch_enqueue, already_queued_or_done)
        st = report.make_settings(cat, date)
        day = date.removeprefix(report.WEEK_PREFIX)
        st.priority = day >= time.strftime("%Y-%m-%d", time.localtime(time.time() - 2 * 86400))  # 近兩天的日報／週報優先
        with QLOCK:
            if any(JOBS[j].settings.source == st.source for j in PENDING if j in JOBS):
                return  # 同一份報告已經在排隊
        job = enqueue(st, "排入每日報告")
        with QLOCK:  # 不用排在不相干的工作後面：只等這個分類、這一天還沒分析完的新集數
            if job.id in PENDING:
                PENDING.remove(job.id)
                PENDING.insert(max(_report_slot(cat_id, date, True), prio_slot()) if st.priority else _report_slot(cat_id, date), job.id)
                save_queue()
        logline(f"report queued {cat['name']} {date} at position {PENDING.index(job.id) + 1 if job.id in PENDING else '?'}")
    t = threading.Thread(target=run, daemon=True)
    t.start()
    return t


def job_view(j: core.Job) -> dict:
    d = j.public()
    d["position"] = queue_position(j.id)
    if not d["settings"].get("label") and not j.title:  # 追蹤頻道排進來的舊工作：從追蹤紀錄找影片標題
        vid = core.slug_for(j.settings.source)
        for ch in watch.STATE["channels"]:
            hit = next((l for l in ch.get("log", []) if l.get("vid") == vid), None)
            if hit:
                d["settings"]["label"] = f"{ch['name']}｜{hit['title']}"
                break
    return d


# ------------------------------------------------------------------ HTTP
class Handler(BaseHTTPRequestHandler):
    server_version = "tva/1.0"

    def log_message(self, fmt, *args):  # 安靜
        pass

    # ---- helpers
    def _json(self, obj, code=200):
        data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def _body_json(self) -> dict:
        n = int(self.headers.get("Content-Length") or 0)
        return json.loads(self.rfile.read(n).decode("utf-8") or "{}")

    def _file(self, path: Path):
        if not path.is_file():
            return self._json({"error": "not found"}, 404)
        ctype = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        if path.suffix in (".html", ".js", ".css"):
            ctype += "; charset=utf-8"
        size = path.stat().st_size
        rng = self.headers.get("Range")
        start, end = 0, size - 1
        m = re.match(r"bytes=(\d*)-(\d*)", rng or "")
        if m:
            if m.group(1):
                start = int(m.group(1))
                end = int(m.group(2)) if m.group(2) else size - 1
            else:
                start = max(0, size - int(m.group(2)))
            end = min(end, size - 1)
            self.send_response(206)
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        else:
            self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Accept-Ranges", "bytes")
        if path.suffix in (".html", ".js", ".css", ".json"):
            self.send_header("Cache-Control", "no-cache")  # 介面更新後手機不會卡在舊版
        self.send_header("Content-Length", str(end - start + 1))
        self.end_headers()
        try:
            with path.open("rb") as f:
                f.seek(start)
                left = end - start + 1
                while left > 0:
                    chunk = f.read(min(1 << 20, left))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    left -= len(chunk)
        except (ConnectionError, OSError):
            pass

    def _watch_post(self, path: str):
        body = self._body_json()
        try:
            if path == "/api/watch/add":
                ch = watch.add_channel(body.get("url", ""), body)
                threading.Thread(target=watch.check_channel,
                                 args=(ch["id"], watch_enqueue, already_queued_or_done), daemon=True).start()
                return self._json({"ok": True, "name": ch["name"]})
            if path == "/api/watch/check_all":
                for c in list(watch.STATE["channels"]):
                    if c.get("enabled", True):
                        threading.Thread(target=watch.check_channel,
                                         args=(c["id"], watch_enqueue, already_queued_or_done), daemon=True).start()
                return self._json({"ok": True})
            if path == "/api/watch/interval":
                with watch.LOCK:
                    watch.STATE["interval_min"] = max(5, min(1440, int(body.get("minutes") or 30)))
                    watch.save()
                return self._json({"ok": True})
            m = re.match(r"^/api/watch/category/(c\d+)/keywords$", path)
            if m:
                rel.set_keywords(m.group(1), body)
                return self._json({"ok": True, "removed": prune_queue()})
            if path == "/api/relevance/scan":
                st = core.Settings(source=rel.PREFIX + "all", label="篩選已分析集數", display_name="篩選已分析集數（跟交易市場無關的標成非市場內容）",
                                   backend="ollama", model="qwen3:14b", effort="fast", vision_model="")
                job = enqueue(st)
                with QLOCK:
                    if job.id in PENDING:
                        PENDING.remove(job.id)
                        PENDING.insert(0, job.id)
                        save_queue()
                return self._json({"ok": True, "id": job.id})
            if path == "/api/backfill/bulk":  # 一次排入大量回補舊集數（新 → 舊），排在「統一規則」整批重做之前，最後才存一次佇列
                items = body.get("items") or []
                with QLOCK:
                    have = set()
                    for jid in RUNNING + PENDING:
                        j = JOBS.get(jid)
                        if j:
                            have.add(core.slug_for(j.settings.source)); have.add((j.settings.meta or {}).get("key"))
                done = set()  # 已分析完成的集數（一次讀好，不要每集重掃資料夾）
                for d in core.video_dirs():
                    if not core.fp(d, "result.json").exists():
                        continue
                    mf = core.fp(d, "meta.json")
                    try:
                        done.add(json.loads(mf.read_text(encoding="utf-8")).get("key") if mf.exists() else d.name)
                    except Exception:
                        pass
                new = []
                for it in items:
                    k = it.get("key")
                    if not k or k in have:
                        continue
                    have.add(k)
                    if k in done and not it.get("redo"):
                        continue
                    fields = {a: v for a, v in (it.get("st") or {}).items() if a in core.Settings.__dataclass_fields__}
                    st = core.Settings(**fields)
                    st.backfill, st.priority = not it.get("priority"), bool(it.get("priority"))
                    st.redo = bool(it.get("redo"))
                    if st.backend == "ollama" and not st.model:
                        st.model = RECOMMEND["text"]["ollama"]
                    new.append(st)
                jobs = [core.Job(id=uuid.uuid4().hex[:10], settings=st) for st in new]
                for j in jobs:
                    j.say(f"回補舊集數：{j.settings.label or j.settings.source}")
                with QLOCK:
                    for j in jobs:
                        JOBS[j.id] = j
                        PENDING.insert(prio_slot() if j.settings.priority else tail_slot(), j.id)
                    save_queue()
                    QLOCK.notify_all()
                logline(f"backfill bulk: queued {len(jobs)} of {len(items)}")
                return self._json({"ok": True, "queued": len(jobs), "given": len(items)})
            if path == "/api/failed/requeue":
                return self._json({"ok": True, "queued": requeue_failed(body.get("key") or "")})
            if path == "/api/failed/remove":
                with QLOCK:
                    FAILED[:] = [f for f in FAILED if f.get("key") != body.get("key")]
                    save_failed()
                return self._json({"ok": True})
            if path == "/api/excluded/analyze":
                hit = rel.pop_excluded(body.get("key", ""))
                if not hit:
                    return self._json({"error": "找不到這一集"}, 404)
                fields = {k: v for k, v in (hit.get("settings") or {}).items() if k in core.Settings.__dataclass_fields__}
                st = core.Settings(**fields)
                st.relevance_ok = True
                if hit.get("video_id"):  # 逐字稿已經有了：留在原資料夾，取消標記後重新分析
                    d = core.video_dir(hit["video_id"])
                    if d:
                        rel.mark_dir(d, "", off=False)
                enqueue(st, "使用者要求仍要分析")
                return self._json({"ok": True})
            m = re.match(r"^/api/videos/(.+)/ontopic$", path)
            if m:
                d = self._video_dir(urllib.parse.unquote(m.group(1)))
                if not d:
                    return self._json({"error": "not found"}, 404)
                rel.mark_dir(d, "", off=False)
                info = core.ensure_video_info(d)
                if mentions.is_strict(info):  # 補回點名紀錄
                    enqueue(core.Settings(source=mentions.PREFIX + core.vid_of(d), backfill=True, backend="ollama", model="qwen3:14b",
                                          label=f"點名｜{info.get('channel', '')}", display_name=f"點名紀錄｜{info.get('title', '')}（取消排除後補回）"))
                return self._json({"ok": True})
            if path == "/api/watch/category/add":
                cat = watch.add_category(body.get("name", ""), body.get("report_time") or "22:00", body.get("settings"))
                return self._json(cat)
            m = re.match(r"^/api/watch/category/(c\d+)/(update|remove)$", path)
            if m:
                if m.group(2) == "update":
                    cat, old = watch.update_category(m.group(1), body)
                    if old != cat["name"]:
                        report.rename_cat_dir(old, cat["name"])
                else:
                    watch.remove_category(m.group(1))
                return self._json({"ok": True})
            m = re.match(r"^/api/watch/(UC[\w-]{22}|pd\w{3,40})/(check|update|remove)$", path)
            if m:
                cid, action = m.groups()
                if action == "check":
                    threading.Thread(target=watch.check_channel,
                                     args=(cid, watch_enqueue, already_queued_or_done), daemon=True).start()
                elif action == "update":
                    watch.update_channel(cid, body)
                else:
                    watch.remove_channel(cid)
                return self._json({"ok": True})
        except ValueError as e:
            return self._json({"error": str(e)}, 400)
        return self._json({"error": "not found"}, 404)

    def _video_dir(self, vid: str) -> Path | None:
        return core.video_dir(vid)

    # ---- routes
    def do_GET(self):
        path = urllib.parse.urlparse(self.path).path
        if path in ("/", "/index.html"):
            return self._file(STATIC / "index.html")
        if path in ("/apple-touch-icon.png", "/apple-touch-icon-precomposed.png", "/favicon.ico"):
            return self._file(STATIC / ("favicon.ico" if path.endswith(".ico") else "apple-touch-icon.png"))
        if path.startswith("/static/"):
            p = (STATIC / path[len("/static/"):]).resolve()
            return self._file(p) if p.parent == STATIC.resolve() else self._json({}, 404)
        if path == "/api/options":
            return self._json(options())
        if path == "/api/videos":
            return self._json(core.list_videos())
        if path == "/api/remote":
            return self._json(REMOTE)
        if path == "/api/autorestart":
            return self._json(watchdog_state())
        if path == "/api/version":  # 介面檔案的修改時間，網頁用來判斷要不要自動重新載入
            return self._json({"ui": int((STATIC / "index.html").stat().st_mtime)})
        if path == "/api/remote/qr.svg":
            data = remote_qr_svg()
            self.send_response(200)
            self.send_header("Content-Type", "image/svg+xml")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)
            return
        if path == "/api/jobs":
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            with QLOCK:
                if qs.get("all"):  # 完整清單（很大，只給維護用）
                    active = [JOBS[i] for i in RUNNING + PENDING if i in JOBS]
                    ids = {j.id for j in active}
                    finished = sorted((j for j in JOBS.values() if j.id not in ids), key=lambda j: -j.created)[:20]
                    return self._json([job_view(j) for j in active + finished])
                # 網頁用：進行中＋排隊的前 N 筆＋最近完成 20 筆，其餘只給數量（整個佇列有好幾 MB，不能每秒傳）
                limit = max(10, min(2000, int((qs.get("limit") or ["50"])[0] or 50)))
                run = [JOBS[i] for i in RUNNING if i in JOBS]
                pend = [i for i in PENDING if i in JOBS]
                ids = set(RUNNING) | set(PENDING)
                finished = sorted((j for j in JOBS.values() if j.id not in ids), key=lambda j: -j.created)[:20]
                by_id, by_name = {}, {}
                for i in RUNNING + pend:
                    st = JOBS[i].settings if i in JOBS else None
                    if not st or st.source.startswith((report.PREFIX, mentions.PREFIX, rel.PREFIX)):
                        continue
                    cid = (st.meta or {}).get("channel_id")
                    if cid:
                        by_id[cid] = by_id.get(cid, 0) + 1
                    else:
                        nm = (st.label or "").split("｜")[0]
                        by_name[nm] = by_name.get(nm, 0) + 1
                views = [j.public() | {"position": 0} for j in run]
                views += [JOBS[i].public() | {"position": n + 1} for n, i in enumerate(pend[:limit])]
                views += [j.public() | {"position": 0} for j in finished]
                return self._json({"jobs": views, "queued": len(pend), "running": len(run), "by_id": by_id, "by_name": by_name,
                                   "failed": len(FAILED)})
        if path == "/api/failed":
            with QLOCK:
                return self._json([{k: v for k, v in f.items() if k != "settings"} for f in FAILED])
        if path == "/api/backfill/status":
            return self._json(next(iter(backfill_status().values()), {}))
        if path == "/api/watch":
            return self._json(watch.public())
        if path == "/api/status":
            return self._json({"paused": PAUSED, "remote": REMOTE.get("ok", False)})
        if path == "/api/presets":
            return self._json(load_presets())
        if path == "/api/glossary":
            return self._json(core.load_glossary())
        if path == "/api/push":
            return self._json(push.public())
        if path == "/api/config":
            return self._json(backup.public() | {"running_port": PORT})
        if path == "/api/ask/status":
            return self._json(ask.status())
        if path == "/api/ask/history":
            return self._json(ask.history_list())
        m = re.match(r"^/api/ask/history/(\w+)$", path)
        if m:
            c = ask.history_get(m.group(1))
            return self._json(c) if c else self._json({"error": "找不到這段對話"}, 404)
        if path == "/api/search":
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query).get("q", [""])[0]
            return self._json(search_videos(q))
        if path == "/api/reports":
            return self._json(report.list_reports())
        if path == "/api/excluded":
            return self._json(rel.list_excluded())
        m = re.match(r"^/api/reports/([^/]+)(/download)?$", path)
        if m:
            rid = urllib.parse.unquote(m.group(1))
            f = report.report_path(rid)
            if not f or not f.exists():
                return self._json({"error": "找不到這份報告"}, 404)
            if m.group(2):
                return self._file(report.md_path(f))
            v = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query).get("v", [""])[0]
            r = report.old_version(rid, int(v)) if v.isdigit() else None
            if v and not r:
                return self._json({"error": "找不到這個版本"}, 404)
            cur = json.loads(f.read_text(encoding="utf-8"))
            r = r or cur
            r["id"] = rid
            r["latest_version"] = cur.get("version", 1)
            r["history"] = cur.get("history", [])
            r["is_old"] = bool(v)
            return self._json(r)
        m = re.match(r"^/api/jobs/([\w-]+)$", path)
        if m:
            j = JOBS.get(m.group(1))
            return self._json(job_view(j) if j else {"error": "no job"}, 200 if j else 404)
        m = re.match(r"^/api/videos/([^/]+)$", path)
        if m:
            d = self._video_dir(urllib.parse.unquote(m.group(1)))
            if d:
                core.localize_files(d)  # 舊資料夾的英文檔名順便改成中文
            if d and core.fp(d, "result.json").exists():
                r = json.loads(core.fp(d, "result.json").read_text(encoding="utf-8"))
                r["id"] = core.vid_of(d)  # 資料夾可能被改名 / 搬到頻道資料夾
                mf = core.fp(d, "meta.json")
                if mf.exists():
                    meta = json.loads(mf.read_text(encoding="utf-8"))
                    r["name"] = meta.get("name") or r.get("name", "")
                    r["channel"] = meta.get("channel") or r.get("channel", "")
                return self._json(r)
            return self._json({"error": "not found"}, 404)
        m = re.match(r"^/media/([^/]+)/frames/([\w.-]+)$", path)
        if m:
            d = self._video_dir(urllib.parse.unquote(m.group(1)))
            return self._file(core.fp(d, "frames") / m.group(2)) if d else self._json({}, 404)
        m = re.match(r"^/api/videos/([^/]+)/download/(SUMMARY\.md|NOTES\.md|transcript\.txt)$", path)
        if m:
            d = self._video_dir(urllib.parse.unquote(m.group(1)))
            return self._file(core.fp(d, m.group(2))) if d else self._json({}, 404)
        self._json({"error": "not found"}, 404)

    def _origin_ok(self) -> bool:
        """會改資料的請求：只接受從 TACO 自己的網頁送出的。別的網站（瀏覽器會帶 Origin）一律拒絕；
        沒有 Origin 的（本機指令、腳本）照常接受。"""
        origin = self.headers.get("Origin")
        if not origin:
            return True
        host = urllib.parse.urlparse(origin).netloc.lower()
        ok = {f"127.0.0.1:{PORT}", f"localhost:{PORT}", (self.headers.get("Host") or "").lower()}
        if REMOTE.get("url"):
            ok.add(urllib.parse.urlparse(REMOTE["url"]).netloc.lower())
        if host in ok:
            return True
        logline(f"blocked cross-site request from {origin} to {self.path[:80]}")
        self._json({"error": "不接受其他網站送來的請求"}, 403)
        return False

    def do_PUT(self):
        if not self._origin_ok():
            return
        path = urllib.parse.urlparse(self.path)
        if path.path != "/api/upload":
            return self._json({"error": "not found"}, 404)
        name = urllib.parse.parse_qs(path.query).get("name", ["video.mp4"])[0]
        name = re.sub(r'[\\/:*?"<>|]+', "_", Path(name).name) or "video.mp4"
        UPLOADS.mkdir(exist_ok=True)
        dest = UPLOADS / f"{uuid.uuid4().hex[:8]}_{name}"
        left = int(self.headers.get("Content-Length") or 0)
        with dest.open("wb") as f:
            while left > 0:
                chunk = self.rfile.read(min(1 << 20, left))
                if not chunk:
                    break
                f.write(chunk)
                left -= len(chunk)
        self._json({"path": str(dest), "name": name})

    def do_POST(self):
        if not self._origin_ok():
            return
        path = urllib.parse.urlparse(self.path).path
        if path == "/api/jobs":
            body = self._body_json()
            # 可一次加入多支：sources = [{"source": ..., "display_name": ...}, ...]
            sources = body.pop("sources", None) or [{"source": body.get("source", ""),
                                                     "display_name": body.get("display_name", "")}]
            sources = [s for s in sources if (s.get("source") or "").strip()]
            if not sources:
                return self._json({"error": "請貼上網址或選擇影片檔"}, 400)
            fields = {k: v for k, v in body.items()
                      if k in core.Settings.__dataclass_fields__ and k not in ("source", "display_name")}
            jobs = []
            for s in sources:
                st = core.Settings(**fields, source=s["source"].strip(),
                                   display_name=(s.get("display_name") or "").strip())
                st.vision_frames = int(st.vision_frames or 0)
                if st.backend == "ollama" and not st.model:
                    st.model = RECOMMEND["text"]["ollama"]
                jobs.append(job_view(enqueue(st)))
            return self._json(jobs)
        if path.startswith(("/api/watch", "/api/relevance", "/api/excluded", "/api/backfill", "/api/failed")) or path.endswith("/ontopic"):
            return self._watch_post(path)  # 追蹤、分類、無關集數過濾
        if path == "/api/queue/pause":
            global PAUSED
            with QLOCK:
                PAUSED = bool(self._body_json().get("paused"))
                QLOCK.notify_all()
            return self._json({"paused": PAUSED})
        if path == "/api/queue/clear":
            with QLOCK:
                for jid in [j for j, job in JOBS.items() if job.status in ("done", "error", "cancelled")]:
                    JOBS.pop(jid, None)
            return self._json({"ok": True})
        if path == "/api/glossary":
            return self._json(core.save_glossary(self._body_json()))
        if path == "/api/ask":
            body = self._body_json()
            q = (body.get("q") or "").strip()
            if not q:
                return self._json({"error": "請輸入問題"}, 400)
            pr = load_presets()
            pid = body.get("preset") or pr.get("default")
            ps = next((x for x in pr["presets"] if x["id"] == pid), pr["presets"][0])["settings"]
            st = core.Settings(source="ask", backend=ps.get("backend", "ollama"), model=ps.get("model") or "qwen3:14b",
                               effort=ps.get("effort", "normal"))
            scope = {k: v for k, v in (body.get("scope") or {}).items() if v}
            try:
                return self._json(ask.ask_and_save(q, scope, body.get("conv_id", ""), st))
            except Exception as e:
                logline(f"ask failed: {e}")
                return self._json({"error": f"回答失敗：{e}"}, 500)
        m = re.match(r"^/api/ask/history/(\w+)/delete$", path)
        if m:
            ask.history_delete(m.group(1))
            return self._json({"ok": True})
        if path == "/api/push":
            r = push.save(self._body_json())
            backup.refresh_secrets()   # 金鑰有變，更新「機密資料.txt」
            return self._json(r)
        if path == "/api/config":
            try:
                body = self._body_json()
                was = config.load().get("remote_enabled", True)
                backup.save_settings(body)
                now = config.load().get("remote_enabled", True)
                if "remote_enabled" in body and was != now:   # 開關遠端連線馬上生效
                    if now:
                        threading.Thread(target=start_remote, daemon=True).start()
                    else:
                        REMOTE["enabled"] = REMOTE.get("ok", False) or REMOTE.get("enabled", False)
                        stop_remote()
                        REMOTE.update(ok=False, url="", error="遠端連線已關閉（設定 → 遠端連線 可以開啟）")
                return self._json(backup.public() | {"running_port": PORT})
            except Exception as e:
                return self._json({"error": str(e)}, 400)
        if path == "/api/backup/pick":
            if (self.headers.get("Host") or "").split(":")[0] not in ("127.0.0.1", "localhost"):
                return self._json({"error": "選資料夾的視窗只會出現在 TACO 那台電腦上；遠端操作請直接輸入路徑"}, 400)
            try:
                folder = backup.pick_folder(str(self._body_json().get("current") or ""))
                logline(f"backup folder picker: {'picked ' + folder if folder else 'closed without choosing'}")
                return self._json({"folder": folder})
            except Exception as e:
                return self._json({"error": str(e)}, 400)
        if path == "/api/backup/db/stop":
            return self._json({"ok": backup.stop_db_backup()})
        if path in ("/api/backup/db/run", "/api/backup/code/run"):
            kind = "db" if "/db/" in path else "code"
            if backup.STATE[kind]["running"]:
                return self._json({"error": "備份正在進行中"}, 400)
            if kind == "db":
                try:
                    backup.check_folder(config.load()["db_backup"]["folder"])
                except Exception as e:
                    return self._json({"error": str(e)}, 400)
            threading.Thread(target=backup.run_db_backup if kind == "db" else backup.run_code_backup, daemon=True).start()
            return self._json({"ok": True})
        if path == "/api/autorestart":
            core.write_atomic(WATCHDOG_FILE, json.dumps({"enabled": bool(self._body_json().get("enabled"))}))
            return self._json(watchdog_state())
        if path in ("/api/push/test", "/api/push/chats", "/api/push/report"):
            body = self._body_json()
            try:
                if path == "/api/push/chats":
                    return self._json({"chats": push.find_chats(body.get("token", ""))})
                if path == "/api/push/test":
                    push.send("🦥 <b>TACO</b>\n推送設定成功，之後日報／週報會傳到這裡。")
                    return self._json({"ok": True})
                r = push.push_report(body.get("id", ""), REMOTE.get("url", ""), manual=True)
                return self._json(r) if r.get("sent") else self._json({"error": r["reason"]}, 400)
            except Exception as e:
                return self._json({"error": str(e)}, 400)
        if path == "/api/ask/reindex":
            threading.Thread(target=ask.sync, kwargs={"force": True}, daemon=True).start()
            return self._json({"ok": True})
        if path == "/api/glossary/apply":
            return self._json(core.refix_all())
        if path == "/api/presets":
            body = self._body_json()
            if not isinstance(body.get("presets"), list) or not body["presets"]:
                return self._json({"error": "設定檔格式不正確"}, 400)
            core.write_atomic(PRESETS_FILE, json.dumps(body, ensure_ascii=False, indent=1))
            return self._json({"ok": True})
        if path == "/api/reports/generate":
            body = self._body_json()
            cat = watch.get_cat(body.get("category_id", ""))
            date = body.get("date") or time.strftime("%Y-%m-%d")
            if body.get("weekly") and re.fullmatch(r"\d{4}-\d{2}-\d{2}", date):
                date = report.WEEK_PREFIX + date  # 週報：以「結束日」為準，涵蓋到那天為止的 7 天
            if not cat or not re.fullmatch(r"(週報_)?\d{4}-\d{2}-\d{2}", date):
                return self._json({"error": "分類或日期不正確"}, 400)
            start_report(cat["id"], date, check=bool(body.get("check", True)))
            return self._json({"ok": True})
        m = re.match(r"^/api/reports/([^/]+)/delete$", path)
        if m:
            if report.delete_report(urllib.parse.unquote(m.group(1))):
                return self._json({"ok": True})
            return self._json({"error": "找不到這份報告"}, 404)
        m = re.match(r"^/api/jobs/([\w-]+)/(cancel|top)$", path)
        if m and m.group(1) in JOBS:
            jid, action = m.groups()
            job = JOBS[jid]
            with QLOCK:
                if action == "top" and jid in PENDING:
                    PENDING.remove(jid)
                    PENDING.insert(0, jid)
                elif action == "cancel":
                    if jid in PENDING:
                        PENDING.remove(jid)
                        job.status = "cancelled"
                        job.say("已從佇列移除", "已取消")
                    job.cancel()
                save_queue()
            return self._json({"ok": True})
        m = re.match(r"^/api/videos/([^/]+)/reveal$", path)
        if m:
            d = self._video_dir(urllib.parse.unquote(m.group(1)))
            if d and self.client_address[0] in ("127.0.0.1", "::1"):
                os.startfile(str(d))  # 只在本機操作時開檔案總管
                return self._json({"ok": True})
            return self._json({"error": "只能在這台電腦上開啟資料夾"}, 400)
        if path == "/api/output/reveal":
            if self.client_address[0] in ("127.0.0.1", "::1"):
                os.startfile(str(core.OUTPUT))
                return self._json({"ok": True})
            return self._json({"error": "只能在這台電腦上開啟資料夾"}, 400)
        m = re.match(r"^/api/videos/([^/]+)/hide$", path)
        if m:
            d = self._video_dir(urllib.parse.unquote(m.group(1)))
            if d:
                core.set_hidden(d, True)
                return self._json({"ok": True})
        m = re.match(r"^/api/videos/([^/]+)/delete$", path)
        if m:
            d = self._video_dir(urllib.parse.unquote(m.group(1)))
            if d:
                shutil.rmtree(d, ignore_errors=True)
                core._cleanup_parent(d)  # 頻道資料夾空了就一起刪掉
                return self._json({"ok": True})
        self._json({"error": "not found"}, 404)


def codex_models() -> list[str]:
    f = Path.home() / ".codex" / "models_cache.json"
    try:
        d = json.loads(f.read_text(encoding="utf-8"))
        ms = d.get("models", []) if isinstance(d, dict) else d
        names = [m.get("slug") or m.get("id") for m in ms if isinstance(m, dict)]
        return [n for n in names if n and "review" not in n and "reserve" not in n]
    except Exception:
        return []


# --------------------------------------------------------------- tailscale
# 用 tailscale serve 把本機 127.0.0.1:8765 以 HTTPS 分享到自己的 tailnet（不對外公開）。
REMOTE = {"ok": False, "url": "", "error": "尚未設定", "enabled": False}
TS_HTTPS_PORT = PORT


def tailscale_exe() -> str | None:
    exe = shutil.which("tailscale")
    if exe:
        return exe
    for p in (r"C:\Program Files\Tailscale\tailscale.exe", r"C:\Program Files (x86)\Tailscale\tailscale.exe"):
        if Path(p).exists():
            return p
    return None


def _ts(*args: str, timeout: int = 20) -> subprocess.CompletedProcess:
    return subprocess.run([tailscale_exe(), *args], capture_output=True, text=True,
                          encoding="utf-8", errors="replace", timeout=timeout,
                          creationflags=core.NO_WINDOW)


def start_remote() -> None:
    if not config.load().get("remote_enabled", True):
        REMOTE.update(ok=False, enabled=False, error="遠端連線已關閉（設定 → 遠端連線 可以開啟）")
        return
    if not tailscale_exe():
        REMOTE.update(ok=False, error="沒有安裝 Tailscale")
        return
    try:
        st = json.loads(_ts("status", "--json").stdout or "{}")
        if st.get("BackendState") != "Running":
            REMOTE.update(ok=False, error="Tailscale 未連線（請先登入 / 開啟 Tailscale）")
            return
        dns = (st.get("Self", {}).get("DNSName") or "").rstrip(".")
        if not dns:
            REMOTE.update(ok=False, error="Tailscale 沒有啟用 MagicDNS")
            return
        r = _ts("serve", "--bg", f"--https={TS_HTTPS_PORT}", f"http://{HOST}:{PORT}", timeout=60)
        if r.returncode != 0:
            REMOTE.update(ok=False, error=(r.stderr or r.stdout).strip()[-300:])
            return
        REMOTE.update(ok=True, enabled=True, error="", url=f"https://{dns}:{TS_HTTPS_PORT}/")
        logline(f"tailscale serve on {REMOTE['url']}")
    except Exception as e:
        REMOTE.update(ok=False, error=str(e))
    logline(f"remote: {REMOTE}")


def stop_remote() -> None:
    if REMOTE.get("enabled") and tailscale_exe():
        try:
            _ts("serve", f"--https={TS_HTTPS_PORT}", "off")
            logline("tailscale serve off")
        except Exception:
            pass
        REMOTE["enabled"] = False


def remote_qr_svg() -> bytes:
    import qrcode
    import qrcode.image.svg
    img = qrcode.make(REMOTE["url"] or URL, image_factory=qrcode.image.svg.SvgPathFillImage, box_size=12)
    return img.to_string()


def options() -> dict:
    models = core.ollama_models()
    return {
        "codex_models": codex_models(),
        "ollama_ok": bool(models),
        "ollama_models": models,
        "claude_ok": bool(shutil.which("claude")),
        "codex_ok": bool(shutil.which("codex")),
        "recommend": RECOMMEND,
    }


# ------------------------------------------------------------------ tray
def make_icon():
    from PIL import Image, ImageDraw, ImageFont
    size = 64
    try:  # TACO logo
        return Image.open(STATIC / "logo.png").convert("RGBA").resize((size, size), Image.LANCZOS)
    except Exception:
        pass
    try:  # 樹懶 🦥（Windows 彩色 emoji 字型）
        img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
        d = ImageDraw.Draw(img)
        d.rounded_rectangle((1, 1, size - 1, size - 1), radius=14, fill=(243, 234, 217, 255))
        f = ImageFont.truetype("seguiemj.ttf", 40)
        box = d.textbbox((0, 0), "🦥", font=f, embedded_color=True)
        d.text(((size - (box[2] - box[0])) / 2 - box[0], (size - (box[3] - box[1])) / 2 - box[1]), "🦥",
               font=f, embedded_color=True)
        return img
    except Exception:
        pass
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.rounded_rectangle((2, 2, size - 2, size - 2), radius=14, fill=(37, 99, 235, 255))
    font = None
    for f in ("segoeuib.ttf", "arialbd.ttf", "arial.ttf"):
        try:
            font = ImageFont.truetype(f, 46)
            break
        except OSError:
            continue
    font = font or ImageFont.load_default()
    box = d.textbbox((0, 0), "T", font=font)
    w, h = box[2] - box[0], box[3] - box[1]
    d.text(((size - w) / 2 - box[0], (size - h) / 2 - box[1]), "T", font=font, fill="white")
    return img


def shutdown(server: ThreadingHTTPServer) -> None:
    global SHUTTING_DOWN
    logline("shutdown requested")
    with QLOCK:
        save_queue()          # 保留未完成的佇列，下次開啟接著做
        SHUTTING_DOWN = True
    for j in JOBS.values():
        if j.status in ("queued", "running"):
            j.cancel()
    # 釋放 Ollama 顯存（Ollama 服務本身不關）
    for name in core.ollama_loaded():
        core.ollama_unload(name)
    stop_remote()  # 關掉 tailscale serve，遠端不再能連
    threading.Thread(target=server.shutdown, daemon=True).start()
    time.sleep(0.5)
    os._exit(0)


def port_in_use() -> bool:
    with socket.socket() as s:
        s.settimeout(0.5)
        return s.connect_ex((HOST, PORT)) == 0


def auto_push(rid: str) -> None:
    """報告完成 → 依設定推送到 Telegram（失敗只記錄，不影響報告）"""
    try:
        end = rid.rsplit("/", 1)[-1].removeprefix(report.WEEK_PREFIX)
        if end < time.strftime("%Y-%m-%d", time.localtime(time.time() - 86400)):
            logline(f"push {rid}: skip (舊日期的報告重寫，不推送)")
            return
        r = push.push_report(rid, REMOTE.get("url", ""))
        logline(f"push {rid}: {r}")
    except Exception as e:
        logline(f"push {rid} failed: {e}")
        notify("報告推送失敗", str(e)[:200])


def main() -> None:
    if port_in_use():  # 已經在執行：只打開網頁
        webbrowser.open(URL)
        return
    if sys.stdout is None:  # pythonw 沒有主控台
        sys.stdout = sys.stderr = open(os.devnull, "w", encoding="utf-8")
    core.OUTPUT.mkdir(exist_ok=True)
    server = ThreadingHTTPServer((HOST, PORT), Handler)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    install_crash_log()
    backup.LOG = logline
    try:
        backup.refresh_secrets()
    except Exception as e:
        logline(f"secrets file error: {e}")
    threading.Thread(target=backup.scheduler, daemon=True, name="backup-scheduler").start()
    load_failed()
    restore_queue()
    threading.Thread(target=worker, daemon=True).start()
    threading.Thread(target=quiet_guard, daemon=True).start()
    watch.load()
    rel.seed()
    threading.Timer(60, prune_queue).start()  # 佇列恢復後：標題含排除關鍵字的先移出
    threading.Timer(20, ask.sync_async).start()  # 問答索引：補上程式沒開時新增或刪除的內容
    threading.Thread(target=watch.scheduler, args=(watch_enqueue, already_queued_or_done, start_report),
                     daemon=True).start()
    logline(f"started at {URL}")
    if "--no-remote" not in sys.argv:
        threading.Thread(target=start_remote, daemon=True).start()
    if "--no-browser" not in sys.argv:
        webbrowser.open(URL)

    if "--no-tray" in sys.argv:
        try:
            while True:
                time.sleep(3600)
        except KeyboardInterrupt:
            shutdown(server)
        return

    import pystray

    def open_remote():
        if REMOTE["ok"]:
            webbrowser.open(REMOTE["url"])
        else:  # 失敗時打開本機介面顯示原因
            webbrowser.open(URL + "#remote")

    def copy_remote():
        if REMOTE["ok"]:
            subprocess.run(["clip"], input=REMOTE["url"].encode("utf-16le"), creationflags=core.NO_WINDOW)

    remote_ok = lambda item: REMOTE["ok"]
    icon = pystray.Icon(
        "take_video_apart", make_icon(), "TACO — Track · Analyze · Condense · Organize",
        menu=pystray.Menu(
            pystray.MenuItem("打開介面", lambda: webbrowser.open(URL), default=True),
            pystray.MenuItem("打開遠端網頁（Tailscale）", open_remote),
            pystray.MenuItem("手機掃描連線（QR code）", lambda: webbrowser.open(URL + "#remote")),
            pystray.MenuItem("複製遠端網址", copy_remote, enabled=remote_ok),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("開啟輸出資料夾", lambda: os.startfile(core.OUTPUT)),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("結束 TACO", lambda ic: (ic.stop(), shutdown(server))),
        ))
    global NOTIFY
    NOTIFY = icon.notify
    icon.run()
    shutdown(server)


if __name__ == "__main__":
    main()
