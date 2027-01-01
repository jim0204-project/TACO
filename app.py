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
import tva_idle as idle
import tva_backup as backup
from tva_i18n import T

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
        d = core.read_json(PRESETS_FILE)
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

NOT_EPISODE = (report.PREFIX, mentions.PREFIX, rel.PREFIX)   # 報告、補點名、篩選：不是分析影片的工作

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
        FAILED[:] = core.read_json(FAILED_FILE)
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
        again = new_job(st2, f"上次失敗（{err[:80]}），自動重試一次")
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


def retry_mentions(job: core.Job) -> None:
    """總結已完成、但點名紀錄沒寫完：晚點只重做點名（不重新下載、不重寫總結），排在前面第 6 個；再失敗就記進失敗清單"""
    st = job.settings
    d = core.video_dir(job.video_id)
    info = core.ensure_video_info(d) if d else {}
    again = new_job(core.Settings(source=mentions.PREFIX + job.video_id, label=f"點名｜{info.get('channel', '')}",
                                  display_name=f"點名紀錄｜{info.get('title') or job.title}（自動重做）", attempt=1,
                                  backfill=st.backfill, priority=st.priority, backend=st.backend, model=st.model, effort=st.effort),
                    f"點名紀錄沒寫完（{job.mentions_error[:80]}），自動重做一次")
    with QLOCK:
        JOBS[again.id] = again
        PENDING.insert(min(5, len(PENDING)), again.id)
        save_queue()
        QLOCK.notify_all()
    logline(f"mentions retry {job.id} -> {again.id}: {job.mentions_error[:80]}")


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
            st = settings_from(f.get("settings"))
            st.attempt, st.redo = 1, False   # 手動重排的不再自動重試，再失敗就回到清單
            job = new_job(st, f"從失敗清單重新排入：{st.label or st.source}")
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


def new_job(st: core.Settings, msg: str) -> core.Job:
    job = core.Job(id=uuid.uuid4().hex[:10], settings=st)
    job.say(msg)
    return job


def settings_from(d: dict | None, **extra) -> core.Settings:
    """從 dict 還原分析設定，不認得的欄位略過"""
    return core.Settings(**{k: v for k, v in (d or {}).items() if k in core.Settings.__dataclass_fields__}, **extra)


def fill_model(st: core.Settings) -> core.Settings:
    if st.backend == "ollama" and not st.model:
        st.model = RECOMMEND["text"]["ollama"]
    return st


def move_to(job: core.Job, slot) -> None:
    """把剛排入的工作移到 slot() 算出的位置（先移出再算，位置才正確）"""
    with QLOCK:
        if job.id in PENDING:
            PENDING.remove(job.id)
            PENDING.insert(slot(), job.id)
            save_queue()


def enqueue(st: core.Settings, note: str = "已加入佇列", save: bool = True) -> core.Job:
    job = new_job(st, f"{note}：{st.display_name or st.source}")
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
        items = core.read_json(QUEUE_FILE)
    except Exception:
        return
    for it in items:
        enqueue(settings_from(it), "從上次未完成的佇列恢復", save=False)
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
            if not st or st.relevance_ok or st.redo or st.source.startswith(NOT_EPISODE):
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
            while not PENDING or PAUSED or in_quiet() or idle.BUSY.is_set():
                QLOCK.wait(30 if PENDING and not PAUSED else None)
            jid = PENDING.pop(0)
            RUNNING[:] = [jid]
            save_queue()
        job = JOBS[jid]
        job.queued_work = True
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
            if job.status == "done" and job.mentions_error:
                try:
                    retry_mentions(job)
                except Exception as e:
                    logline(f"mentions retry failed: {e}")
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
QUIET_STATE = {"on": False}
LAST_MENTION = {"title": "", "t": 0.0}


def quiet_cfg() -> dict:
    return config.personal("quiet")


def quiet_at(c: dict, t: float) -> bool:
    """t 這個時間要不要暫停。跨午夜的時段（例如 22:00–06:00）算在開始的那一天：星期和休市日都看那天"""
    hm, a, b = time.strftime("%H:%M", time.localtime(t)), c["from"], c["to"]
    if not c["enabled"] or not (a <= hm < b if a < b else hm >= a or hm < b):
        return False
    if a > b and hm < b:
        t -= 86400
    lt = time.localtime(t)
    return lt.tm_wday in c["days"] and not (c["skip_holidays"] and not mentions.is_trading_day(time.strftime("%Y-%m-%d", lt)))


def in_quiet() -> bool:
    return quiet_at(quiet_cfg(), time.time())


def quiet_guard() -> None:
    """到了暫停時段：中斷正在跑的工作（放回佇列最前面）、卸載本機模型、回報點名進度；時段結束自動繼續"""
    while True:
        try:
            now = in_quiet()
            if now and not QUIET_STATE["on"]:
                QUIET_STATE["on"] = True
                with QLOCK:
                    for jid in list(RUNNING):
                        job = JOBS.get(jid)
                        if not job:
                            continue
                        again = new_job(copy.deepcopy(job.settings), "暫停時段被中斷，時段結束後重新開始")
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
            elif not now and QUIET_STATE["on"]:
                QUIET_STATE["on"] = False
                logline("quiet end: 佇列繼續")
                with QLOCK:
                    QLOCK.notify_all()
        except Exception as e:
            logline(f"quiet guard error: {e}")
        time.sleep(15)


def idle_changed(busy: bool) -> None:
    logline("idle: " + ("有人在用電腦，分析先停下" if busy else "電腦閒置，分析繼續"))
    with QLOCK:
        QLOCK.notify_all()


def running_jobs() -> list[core.Job]:
    with QLOCK:
        return [JOBS[i] for i in RUNNING if i in JOBS]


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
        if st.priority or is_final_redo_st(st) or st.source.startswith(NOT_EPISODE):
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
            NOTIFY(T(msg)[:250], T(title)[:60])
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
    job = enqueue(fill_model(st), note)
    # 每天的新集數插到最前面；回補的舊集數排在最後（「統一規則」整批重做之前）
    move_to(job, prio_slot if st.priority else tail_slot)


def check_async(cid: str) -> None:
    threading.Thread(target=watch.check_channel, args=(cid, watch_enqueue, already_queued_or_done), daemon=True).start()


def bulk_backfill(items: list[dict]) -> dict:
    """一次排入大量舊集數；已經在佇列裡或分析過的略過"""
    with QLOCK:
        have = set()
        for jid in RUNNING + PENDING:
            if j := JOBS.get(jid):
                have |= {core.slug_for(j.settings.source), (j.settings.meta or {}).get("key")}
    done = set()  # 已分析完成的集數（一次讀好，不要每集重掃資料夾）
    for d in core.video_dirs():
        if core.fp(d, "result.json").exists():
            mf = core.fp(d, "meta.json")
            try:
                done.add(core.read_json(mf).get("key") if mf.exists() else d.name)
            except Exception:
                pass
    jobs = []
    for it in items:
        k = it.get("key")
        if not k or k in have:
            continue
        have.add(k)
        if k in done and not it.get("redo"):
            continue
        st = fill_model(settings_from(it.get("st")))
        st.priority, st.redo = bool(it.get("priority")), bool(it.get("redo"))
        st.backfill = not st.priority
        jobs.append(new_job(st, f"回補舊集數：{st.label or st.source}"))
    with QLOCK:
        for j in jobs:
            JOBS[j.id] = j
            PENDING.insert(prio_slot() if j.settings.priority else tail_slot(), j.id)
        save_queue()
        QLOCK.notify_all()
    logline(f"backfill bulk: queued {len(jobs)} of {len(items)}")
    return {"ok": True, "queued": len(jobs), "given": len(items)}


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


WATCHDOG_FILE = core.HERE / "watchdog.json"  # 開機自動啟動（boot）、當掉自動重開（enabled）的開關，沒有檔案＝都開啟
WATCHDOG_TASK = "TACO 自動重開"


def watchdog_task() -> bool:
    """每 3 分鐘檢查一次的 Windows 排程在不在；沒有它，兩個開關都不會有作用"""
    return subprocess.run(["schtasks", "/Query", "/TN", WATCHDOG_TASK], capture_output=True, creationflags=core.NO_WINDOW).returncode == 0


def watchdog_state() -> dict:
    try:
        w = core.read_json(WATCHDOG_FILE)
    except Exception:
        w = {}
    lf = core.HERE / "taco_watchdog.log"
    lines = lf.read_text(encoding="utf-8").splitlines()[-5:] if lf.exists() else []
    return {"enabled": bool(w.get("enabled", True)), "boot": bool(w.get("boot", True)), "task": watchdog_task(), "log": lines[::-1]}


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
        # 不用排在不相干的工作後面：只等這個分類、這一天還沒分析完的新集數
        move_to(job, lambda: max(_report_slot(cat_id, date, True), prio_slot()) if st.priority else _report_slot(cat_id, date))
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
        self._send(json.dumps(obj, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8", code)

    def _send(self, data: bytes, ctype: str, code: int = 200):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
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
                check_async(ch["id"])
                return self._json({"ok": True, "name": ch["name"]})
            if path == "/api/watch/check_all":
                for c in list(watch.STATE["channels"]):
                    if c.get("enabled", True):
                        check_async(c["id"])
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
                move_to(job, lambda: 0)
                return self._json({"ok": True, "id": job.id})
            if path == "/api/backfill/bulk":  # 一次排入大量回補舊集數（新 → 舊），排在「統一規則」整批重做之前，最後才存一次佇列
                return self._json(bulk_backfill(body.get("items") or []))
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
                st = settings_from(hit.get("settings"))
                st.relevance_ok = True
                if hit.get("video_id"):  # 逐字稿已經有了：留在原資料夾，取消標記後重新分析
                    d = core.video_dir(hit["video_id"])
                    if d:
                        rel.mark_dir(d, "", off=False)
                enqueue(st, "使用者要求仍要分析")
                return self._json({"ok": True})
            m = re.match(r"^/api/videos/(.+)/ontopic$", path)
            if m:
                d = core.video_dir(urllib.parse.unquote(m.group(1)))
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
                    check_async(cid)
                elif action == "update":
                    watch.update_channel(cid, body)
                else:
                    watch.remove_channel(cid)
                return self._json({"ok": True})
        except ValueError as e:
            return self._json({"error": str(e)}, 400)
        return self._json({"error": "not found"}, 404)

    # ---- routes
    def _query(self, key: str) -> str:
        return urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query).get(key, [""])[0]

    def do_GET(self):
        path = urllib.parse.urlparse(self.path).path
        if path in ("/", "/index.html"):
            return self._file(STATIC / "index.html")
        if path in ("/apple-touch-icon.png", "/apple-touch-icon-precomposed.png", "/favicon.ico"):
            return self._file(STATIC / ("favicon.ico" if path.endswith(".ico") else "apple-touch-icon.png"))
        if path.startswith("/static/"):
            p = (STATIC / path[len("/static/"):]).resolve()
            return self._file(p) if p.parent == STATIC.resolve() else self._json({}, 404)
        if path in GET_JSON:
            return self._json(GET_JSON[path]())
        if path == "/api/remote/qr.svg":
            return self._send(remote_qr_svg(), "image/svg+xml")
        if path == "/api/jobs":
            return self._json(jobs_all() if self._query("all") else jobs_page(int(self._query("limit") or 50)))
        if path == "/api/search":
            return self._json(search_videos(self._query("q")))
        if m := re.match(r"^/api/ask/history/(\w+)$", path):
            c = ask.history_get(m[1])
            return self._json(c) if c else self._json({"error": "找不到這段對話"}, 404)
        if m := re.match(r"^/api/reports/([^/]+)(/download)?$", path):
            return self._report(urllib.parse.unquote(m[1]), bool(m[2]))
        if m := re.match(r"^/api/jobs/([\w-]+)$", path):
            j = JOBS.get(m[1])
            return self._json(job_view(j) if j else {"error": "no job"}, 200 if j else 404)
        if m := re.match(r"^/api/videos/([^/]+)$", path):
            return self._video(core.video_dir(urllib.parse.unquote(m[1])))
        m = re.match(r"^/media/([^/]+)/(frames)/([\w.-]+)$", path) \
            or re.match(r"^/api/videos/([^/]+)/(download)/(SUMMARY\.md|NOTES\.md|transcript\.txt)$", path)
        if m:
            d = core.video_dir(urllib.parse.unquote(m[1]))
            if not d:
                return self._json({}, 404)
            return self._file(core.fp(d, "frames") / m[3] if m[2] == "frames" else core.fp(d, m[3]))
        self._json({"error": "not found"}, 404)

    def _report(self, rid: str, download: bool):
        f = report.report_path(rid)
        if not f or not f.exists():
            return self._json({"error": "找不到這份報告"}, 404)
        if download:
            return self._file(report.md_path(f))
        v = self._query("v")
        r = report.old_version(rid, int(v)) if v.isdigit() else None
        if v and not r:
            return self._json({"error": "找不到這個版本"}, 404)
        cur = core.read_json(f)
        r = r or cur
        r.update(id=rid, latest_version=cur.get("version", 1), history=cur.get("history", []), is_old=bool(v))
        return self._json(r)

    def _video(self, d: Path | None):
        if d:
            core.localize_files(d)  # 舊資料夾的英文檔名順便改成中文
        if not d or not core.fp(d, "result.json").exists():
            return self._json({"error": "not found"}, 404)
        r = core.read_json(core.fp(d, "result.json"))
        r["id"] = core.vid_of(d)  # 資料夾可能被改名 / 搬到頻道資料夾
        mf = core.fp(d, "meta.json")
        if mf.exists():
            meta = core.read_json(mf)
            r["name"] = meta.get("name") or r.get("name", "")
            r["channel"] = meta.get("channel") or r.get("channel", "")
        return self._json(r)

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
        if path.startswith(("/api/watch", "/api/relevance", "/api/excluded", "/api/backfill", "/api/failed")) or path.endswith("/ontopic"):
            return self._watch_post(path)  # 追蹤、分類、無關集數過濾
        if path == "/api/backup/pick" and (self.headers.get("Host") or "").split(":")[0] not in ("127.0.0.1", "localhost"):
            return self._json({"error": "選資料夾的視窗只會出現在 TACO 那台電腦上；遠端操作請直接輸入路徑"}, 400)
        if path in POST_JSON:
            fn, catch = POST_JSON[path]
            try:
                return self._json(fn(self._body_json()))
            except catch as e:   # 訊息直接顯示在網頁上
                return self._json({"error": str(e)}, 400)
        if path == "/api/ask":
            return self._ask(self._body_json())
        if m := re.match(r"^/api/ask/history/(\w+)/delete$", path):
            ask.history_delete(m[1])
            return self._json({"ok": True})
        if m := re.match(r"^/api/reports/([^/]+)/delete$", path):
            ok = report.delete_report(urllib.parse.unquote(m[1]))
            return self._json({"ok": True}) if ok else self._json({"error": "找不到這份報告"}, 404)
        m = re.match(r"^/api/jobs/([\w-]+)/(cancel|top)$", path)
        if m and m[1] in JOBS:
            job_action(*m.groups())
            return self._json({"ok": True})
        m = re.match(r"^/api/videos/([^/]+)/(reveal|hide|delete)$", path)
        d = core.video_dir(urllib.parse.unquote(m[1])) if m else core.OUTPUT if path == "/api/output/reveal" else None
        if path.endswith("/reveal") and (m or d):
            if not d or self.client_address[0] not in ("127.0.0.1", "::1"):
                return self._json({"error": "只能在這台電腦上開啟資料夾"}, 400)
            os.startfile(str(d))  # 只在本機操作時開檔案總管
            return self._json({"ok": True})
        if not d:
            return self._json({"error": "not found"}, 404)
        if m[2] == "hide":
            core.set_hidden(d, True)
        else:
            shutil.rmtree(d, ignore_errors=True)
            core._cleanup_parent(d)  # 頻道資料夾空了就一起刪掉
        return self._json({"ok": True})

    def _ask(self, body: dict):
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


# ------------------------------------------------------------------ 各請求的內容
def jobs_all() -> list[dict]:
    """完整清單（很大，只給維護用）"""
    with QLOCK:
        active = [JOBS[i] for i in RUNNING + PENDING if i in JOBS]
        return [job_view(j) for j in active + _finished()]


def _finished() -> list[core.Job]:
    ids = set(RUNNING) | set(PENDING)
    return sorted((j for j in JOBS.values() if j.id not in ids), key=lambda j: -j.created)[:20]


def jobs_page(limit: int) -> dict:
    """網頁用：進行中＋排隊的前 N 筆＋最近完成 20 筆，其餘只給數量（整個佇列有好幾 MB，不能每秒傳）"""
    limit = max(10, min(2000, limit))
    with QLOCK:
        run = [i for i in RUNNING if i in JOBS]
        pend = [i for i in PENDING if i in JOBS]
        by_id, by_name = {}, {}
        for i in run + pend:
            st = JOBS[i].settings
            if st.source.startswith(NOT_EPISODE):
                continue
            cid = (st.meta or {}).get("channel_id")
            box, k = (by_id, cid) if cid else (by_name, (st.label or "").split("｜")[0])
            box[k] = box.get(k, 0) + 1
        views = [JOBS[i].public() | {"position": 0} for i in run]
        views += [JOBS[i].public() | {"position": n + 1} for n, i in enumerate(pend[:limit])]
        views += [j.public() | {"position": 0} for j in _finished()]
        return {"jobs": views, "queued": len(pend), "running": len(run), "by_id": by_id, "by_name": by_name, "failed": len(FAILED),
                "idle": idle.BUSY.is_set()}


def failed_view() -> list[dict]:
    with QLOCK:
        return [{k: v for k, v in f.items() if k != "settings"} for f in FAILED]


def add_jobs(body: dict) -> list[dict]:
    """可一次加入多支：sources = [{"source": ..., "display_name": ...}, ...]"""
    sources = body.pop("sources", None) or [{"source": body.get("source", ""), "display_name": body.get("display_name", "")}]
    sources = [s for s in sources if (s.get("source") or "").strip()]
    if not sources:
        raise ValueError("請貼上網址或選擇影片檔")
    fields = {k: v for k, v in body.items() if k not in ("source", "display_name")}
    jobs = []
    for s in sources:
        st = settings_from(fields, source=s["source"].strip(), display_name=(s.get("display_name") or "").strip())
        st.vision_frames = int(st.vision_frames or 0)
        jobs.append(job_view(enqueue(fill_model(st))))
    return jobs


def job_action(jid: str, action: str) -> None:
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


def set_paused(body: dict) -> dict:
    global PAUSED
    with QLOCK:
        PAUSED = bool(body.get("paused"))
        QLOCK.notify_all()
    return {"paused": PAUSED}


def clear_finished(body: dict) -> dict:
    with QLOCK:
        for jid in [j for j, job in JOBS.items() if job.status in ("done", "error", "cancelled")]:
            JOBS.pop(jid, None)
    return {"ok": True}


def config_view() -> dict:
    q, today = quiet_cfg(), time.strftime("%Y-%m-%d")
    return backup.public() | {"running_port": PORT, "idle": config.personal("idle"), "quiet": {k: q[k] for k in ("enabled", "days", "from", "to", "skip_holidays")},
                              "market": {"open_today": mentions.is_trading_day(today), "until": mentions.trading_days()[2]}}


def save_config(body: dict) -> dict:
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
    return config_view()


def save_push(body: dict) -> dict:
    r = push.save(body)
    backup.refresh_secrets()   # 金鑰有變，更新「機密資料.txt」
    return r


def push_test(body: dict) -> dict:
    push.send("🦥 <b>TACO</b>\n推送設定成功，之後日報／週報會傳到這裡。")
    return {"ok": True}


def push_report_now(body: dict) -> dict:
    r = push.push_report(body.get("id", ""), REMOTE.get("url", ""), manual=True)
    if not r.get("sent"):
        raise RuntimeError(r["reason"])
    return r


def pick_backup_folder(body: dict) -> dict:
    folder = backup.pick_folder(str(body.get("current") or ""))
    logline(f"backup folder picker: {'picked ' + folder if folder else 'closed without choosing'}")
    return {"folder": folder}


def run_backup(kind: str) -> dict:
    if backup.STATE[kind]["running"]:
        raise RuntimeError("備份正在進行中")
    if kind == "db":
        backup.check_folder(config.load()["db_backup"]["folder"])
    threading.Thread(target=backup.run_db_backup if kind == "db" else backup.run_code_backup, daemon=True).start()
    return {"ok": True}


def set_watchdog(body: dict) -> dict:
    now = watchdog_state()
    new = {k: bool(body[k]) if k in body else now[k] for k in ("enabled", "boot")}
    if any(new.values()) and not now["task"]:   # 安裝時沒建立排程，或排程被刪掉了：補建
        r = subprocess.run([sys.executable, str(core.HERE / "taco_watchdog.pyw"), "--install"], capture_output=True, creationflags=core.NO_WINDOW)
        if r.returncode:
            raise ValueError("Windows 排程建立失敗，設定沒有變更")
    core.write_atomic(WATCHDOG_FILE, json.dumps(new))
    return watchdog_state()


def reindex(body: dict) -> dict:
    threading.Thread(target=ask.sync, kwargs={"force": True}, daemon=True).start()
    return {"ok": True}


def save_presets(body: dict) -> dict:
    if not isinstance(body.get("presets"), list) or not body["presets"]:
        raise ValueError("設定檔格式不正確")
    core.write_atomic(PRESETS_FILE, json.dumps(body, ensure_ascii=False, indent=1))
    return {"ok": True}


def generate_report(body: dict) -> dict:
    cat = watch.get_cat(body.get("category_id", ""))
    date = body.get("date") or time.strftime("%Y-%m-%d")
    if body.get("weekly") and re.fullmatch(r"\d{4}-\d{2}-\d{2}", date):
        date = report.WEEK_PREFIX + date  # 週報：以「結束日」為準，涵蓋到那天為止的 7 天
    if not cat or not re.fullmatch(r"(週報_)?\d{4}-\d{2}-\d{2}", date):
        raise ValueError("分類或日期不正確")
    start_report(cat["id"], date, check=bool(body.get("check", True)))
    return {"ok": True}


GET_JSON = {   # 網址 → 回傳內容
    "/api/options": lambda: options(),
    "/api/videos": core.list_videos,
    "/api/remote": lambda: REMOTE,
    "/api/autorestart": watchdog_state,
    "/api/version": lambda: {"ui": int(max((STATIC / f).stat().st_mtime for f in ("index.html", "i18n.js", "en.json")))},  # 網頁用來判斷要不要自動重新載入
    "/api/failed": failed_view,
    "/api/backfill/status": lambda: next(iter(backfill_status().values()), {}),
    "/api/watch": watch.public,
    "/api/status": lambda: {"paused": PAUSED, "remote": REMOTE.get("ok", False), "quiet": f"{quiet_cfg()['from']}–{quiet_cfg()['to']}" if in_quiet() else "", "idle": idle.BUSY.is_set()},
    "/api/presets": load_presets,
    "/api/glossary": core.load_glossary,
    "/api/push": push.public,
    "/api/config": config_view,
    "/api/ask/status": ask.status,
    "/api/ask/history": ask.history_list,
    "/api/reports": report.list_reports,
    "/api/excluded": rel.list_excluded,
}
POST_JSON = {   # 網址 → (處理函式, 哪些錯誤要把訊息顯示給使用者)
    "/api/jobs": (add_jobs, ValueError),
    "/api/queue/pause": (set_paused, ()),
    "/api/queue/clear": (clear_finished, ()),
    "/api/glossary": (core.save_glossary, ()),
    "/api/glossary/apply": (lambda body: core.refix_all(), ()),
    "/api/push": (save_push, ()),
    "/api/push/test": (push_test, Exception),
    "/api/push/chats": (lambda body: {"chats": push.find_chats(body.get("token", ""))}, Exception),
    "/api/push/report": (push_report_now, Exception),
    "/api/config": (save_config, Exception),
    "/api/backup/pick": (pick_backup_folder, Exception),
    "/api/backup/db/stop": (lambda body: {"ok": backup.stop_db_backup()}, ()),
    "/api/backup/db/run": (lambda body: run_backup("db"), Exception),
    "/api/backup/code/run": (lambda body: run_backup("code"), Exception),
    "/api/autorestart": (set_watchdog, ()),
    "/api/ask/reindex": (reindex, ()),
    "/api/presets": (save_presets, ValueError),
    "/api/reports/generate": (generate_report, ValueError),
}


def codex_models() -> list[str]:
    f = Path.home() / ".codex" / "models_cache.json"
    try:
        d = core.read_json(f)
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


REMOTE_LOCK = threading.Lock()


def remote_guard() -> None:
    """開啟遠端連線；沒接上就自動重試（重開機後 Tailscale 常比 TACO 晚準備好）：前 10 分鐘每 30 秒，之後每 5 分鐘"""
    t0 = time.time()
    while True:
        try:
            if not REMOTE.get("ok") and config.load().get("remote_enabled", True):
                start_remote()
        except Exception as e:
            logline(f"remote guard error: {e}")
        time.sleep(30 if time.time() - t0 < 600 else 300)


def start_remote() -> None:
    with REMOTE_LOCK:
        _start_remote()


def _start_remote() -> None:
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
    except Exception:  # 圖檔讀不到：藍底白字 T
        img = Image.new("RGBA", (size, size), (37, 99, 235, 255))
        ImageDraw.Draw(img).text((size / 2, size / 2), "T", font=ImageFont.load_default(46), fill="white", anchor="mm")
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
    try:   # 一定要在佇列開始跑之前
        n, size = core.clean_leftovers()
        if n:
            logline(f"cleaned {n} leftover temp files ({size / 1048576:.0f} MB)")
    except Exception as e:
        logline(f"clean leftovers failed: {e}")
    load_failed()
    restore_queue()
    if idle.in_use():   # 佇列開始前先看一次，免得一開機就搶著跑
        idle.BUSY.set()
    threading.Thread(target=worker, daemon=True).start()
    threading.Thread(target=idle.guard, args=(running_jobs, idle_changed), daemon=True).start()
    threading.Thread(target=quiet_guard, daemon=True).start()
    threading.Thread(target=core.ollama_guard, args=(logline,), daemon=True).start()
    watch.load()
    rel.seed()
    threading.Timer(60, prune_queue).start()  # 佇列恢復後：標題含排除關鍵字的先移出
    threading.Timer(20, ask.sync_async).start()  # 問答索引：補上程式沒開時新增或刪除的內容
    threading.Thread(target=watch.scheduler, args=(watch_enqueue, already_queued_or_done, start_report),
                     daemon=True).start()
    logline(f"started at {URL}")
    if "--no-remote" not in sys.argv:
        threading.Thread(target=remote_guard, daemon=True).start()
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
            pystray.MenuItem(lambda _i: T("打開介面"), lambda: webbrowser.open(URL), default=True),
            pystray.MenuItem(lambda _i: T("打開遠端網頁（Tailscale）"), open_remote),
            pystray.MenuItem(lambda _i: T("手機掃描連線（QR code）"), lambda: webbrowser.open(URL + "#remote")),
            pystray.MenuItem(lambda _i: T("複製遠端網址"), copy_remote, enabled=remote_ok),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem(lambda _i: T("開啟輸出資料夾"), lambda: os.startfile(core.OUTPUT)),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem(lambda _i: T("結束 TACO"), lambda ic: (ic.stop(), shutdown(server))),
        ))
    global NOTIFY
    NOTIFY = icon.notify
    icon.run()
    shutdown(server)


if __name__ == "__main__":
    main()
