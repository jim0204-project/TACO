"""問答：跨所有已分析內容（逐字稿、總結、日報、週報）提問，回答附「頻道・標題・時間點」出處。

- 索引：逐字稿切成約 1 分鐘一段（保留時間點）＋ 每份內容的總結與章節 ＋ 報告的每個段落，
  用本機 Ollama 的 bge-m3 轉成向量，存在 ask_index.sqlite。分析完新內容會自動補進索引。
- 檢索：語意（向量）＋ 關鍵字（中文字的兩字組）混合計分，可依分類、頻道、來源、日期、單一內容、單一報告篩選；
  每份內容最多取幾段，避免一集把其他來源擠掉。
- 回答：用分析設定檔的 AI（預設本地 qwen3:14b），句末標註 [n] 出處；前端把 [n] 變成可點的連結。
- 對話紀錄存在 ask_history.json。
"""
from __future__ import annotations

import json
import math
import re
import sqlite3
import threading
import time
import urllib.request
import uuid
from collections import Counter
from pathlib import Path

import numpy as np

import tva_core as core
import tva_report as report
import tva_watch as watch

DB_FILE = core.HERE / "ask_index.sqlite"
HISTORY_FILE = core.HERE / "ask_history.json"
EMBED_MODEL = "bge-m3"
OLLAMA = "http://127.0.0.1:11434"

SYNC_LOCK = threading.Lock()
HIST_LOCK = threading.Lock()
STATE = {"indexing": False, "progress": "", "last_sync": 0.0, "error": ""}
_CACHE: dict = {"ver": -1}
_VER = [0]

ASK_SYS = """你是使用者的研究助理。使用者追蹤了一些 YouTube 頻道與 Podcast，系統已經把內容轉成逐字稿、總結和每日／每週報告。
你會收到使用者的問題，以及從這些內容裡找出來的相關資料片段（每段以 [編號] 開頭，附頻道、標題、發布日期與時間點）。

請用繁體中文（台灣用語）回答：
- 只根據提供的資料回答，不要用你自己的知識補充事實；資料不足以回答時，直接說明資料裡找不到、或只找到哪些相關內容。
- 每個具體說法、數字或觀點，句末都要標註出處編號，例如：……（[3]）或……[2][5]。只能用資料裡有的編號。
- 問題牽涉不同來源時，要比較各來源的說法，指出共識與分歧；牽涉時間變化時，依日期先後說明怎麼演變。
- 逐字稿是語音辨識，可能有錯字，依上下文理解，但不要編造。
- 標示「整合報告」的片段是系統整理的二手內容；說某位來源怎麼說時，優先引用該頻道自己的逐字稿／總結，報告只當輔助。
- 先用 2～3 句話直接回答，再列重點；用 Markdown（可用條列、小標題、表格）。
- 精簡：一般 300～700 字，不要開場白，不要在結尾重複結論，不要給投資建議。"""


# ------------------------------------------------------------------ 資料庫
def _db() -> sqlite3.Connection:
    con = sqlite3.connect(DB_FILE, timeout=30)
    con.execute("""CREATE TABLE IF NOT EXISTS docs (doc TEXT PRIMARY KEY, mtime REAL)""")
    con.execute("""CREATE TABLE IF NOT EXISTS chunks (
        id INTEGER PRIMARY KEY, doc TEXT, kind TEXT, ref TEXT, channel TEXT, channel_id TEXT, cat TEXT,
        title TEXT, date TEXT, t REAL, url TEXT, src TEXT, text TEXT, emb BLOB)""")
    con.execute("CREATE INDEX IF NOT EXISTS chunks_doc ON chunks(doc)")
    return con


def embed(texts: list[str]) -> np.ndarray:
    out = []
    for i in range(0, len(texts), 32):
        body = json.dumps({"model": EMBED_MODEL, "input": [t[:2000] for t in texts[i:i + 32]],
                           "keep_alive": "2m"}).encode("utf-8")
        req = urllib.request.Request(OLLAMA + "/api/embed", body, {"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=300) as r:
            out += json.loads(r.read())["embeddings"]
    a = np.asarray(out, dtype=np.float32)
    return a / np.maximum(np.linalg.norm(a, axis=1, keepdims=True), 1e-9)


def _ts_sec(t: str) -> float:
    try:
        parts = [float(x) for x in str(t).split(":")]
    except ValueError:
        return 0.0
    sec = 0.0
    for p in parts:
        sec = sec * 60 + p
    return sec


def _src(v: dict) -> str:
    u = (v.get("url") or "").lower()
    if v.get("kind") == "podcast":
        return "pod"
    if "youtube.com" in u or "youtu.be" in u:
        return "yt"
    return "local" if not u else "web"


def _video_chunks(v: dict) -> list[dict]:
    rf = core.fp(core.OUTPUT / v["id"], "result.json")
    r = json.loads(rf.read_text(encoding="utf-8"))
    base = {"kind": "seg", "ref": v["id"], "channel": v.get("channel", ""), "channel_id": v.get("channel_id", ""),
            "cat": "", "title": v.get("title", ""), "date": core.local_date(v.get("published") or v.get("created") or 0),
            "url": v.get("url", ""), "src": _src(v)}
    out = []
    s = r.get("summary") or {}
    head = [s.get("one_liner", "")] + [f"- {k}" for k in s.get("key_points", [])]
    if s.get("conclusion_md"):
        head.append("結論：" + s["conclusion_md"])
    if any(head):
        out.append({**base, "kind": "sum", "t": 0.0, "text": "【重點摘要】\n" + "\n".join(h for h in head if h)})
    for c in s.get("chapters", []):
        out.append({**base, "kind": "chap", "t": _ts_sec(c.get("t", "0")), "text": f"【章節】{c.get('title', '')}：{c.get('desc', '')}"})
    cur, start = [], None
    for seg in r.get("segments", []):
        txt = (seg.get("text") or "").strip()
        if not txt:
            continue
        if start is None:
            start = seg.get("start", 0)
        cur.append(txt)
        if sum(len(x) for x in cur) >= 260 or seg.get("end", 0) - start >= 75:
            out.append({**base, "t": float(start), "text": "".join(cur) if not re.search(r"[a-zA-Z]", "".join(cur)) else " ".join(cur)})
            cur, start = [], None
    if cur:
        out.append({**base, "t": float(start or 0), "text": " ".join(cur)})
    return out


def _report_chunks(rp: dict) -> list[dict]:
    p = report.report_path(rp["id"])
    r = json.loads(p.read_text(encoding="utf-8"))
    md = re.sub(r"\n## 本版更新（.*?(?=\n## )", "\n", r.get("report_md", ""), flags=re.S)
    label = ("週報 " + r.get("start", "") + "～" + r.get("date", "")) if rp.get("kind") == "week" else ("日報 " + r.get("date", ""))
    base = {"kind": "rep", "ref": rp["id"], "channel": f"📊 {r.get('category', '')}{label}", "channel_id": "",
            "cat": r.get("category_id", ""), "title": r.get("title", ""), "date": r.get("date", ""), "t": 0.0,
            "url": "", "src": "report"}
    out = []
    for sec in re.split(r"\n(?=#{2,3} )", md):
        sec = sec.strip()
        if len(sec) < 30:
            continue
        for i in range(0, len(sec), 900):
            out.append({**base, "text": sec[i:i + 900]})
    return out


def sync(force: bool = False) -> dict:
    """把新的／改過的內容與報告補進索引，刪掉已經不存在的"""
    if not SYNC_LOCK.acquire(blocking=False):
        return status()
    STATE["indexing"], STATE["error"] = True, ""
    try:
        con = _db()
        have = dict(con.execute("SELECT doc, mtime FROM docs").fetchall())
        want = {}
        for v in core.list_videos():
            rf = core.fp(core.OUTPUT / v["id"], "result.json")
            if rf.exists():
                want["v:" + v["id"]] = (rf.stat().st_mtime, v)
        for rp in report.list_reports():
            p = report.report_path(rp["id"])
            if p and p.exists():
                want["r:" + rp["id"]] = (p.stat().st_mtime, rp)
        gone = [d for d in have if d not in want]
        todo = [d for d, (m, _) in want.items() if force or have.get(d) != m]
        for d in gone:
            con.execute("DELETE FROM chunks WHERE doc=?", (d,))
            con.execute("DELETE FROM docs WHERE doc=?", (d,))
        for i, d in enumerate(todo):
            STATE["progress"] = f"建立索引 {i + 1}/{len(todo)}"
            m, item = want[d]
            try:
                chs = _video_chunks(item) if d.startswith("v:") else _report_chunks(item)
            except Exception as e:
                STATE["error"] = f"{d}：{e}"
                continue
            embs = embed([f"{c['channel']}｜{c['title']}\n{c['text']}" for c in chs]) if chs else []
            con.execute("DELETE FROM chunks WHERE doc=?", (d,))
            con.executemany(
                "INSERT INTO chunks (doc, kind, ref, channel, channel_id, cat, title, date, t, url, src, text, emb) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                [(d, c["kind"], c["ref"], c["channel"], c["channel_id"], c["cat"], c["title"], c["date"], c["t"],
                  c["url"], c["src"], c["text"], embs[k].tobytes()) for k, c in enumerate(chs)])
            con.execute("INSERT OR REPLACE INTO docs (doc, mtime) VALUES (?,?)", (d, m))
            con.commit()
        con.commit()
        con.close()
        if gone or todo:
            _VER[0] += 1
        STATE["last_sync"] = time.time()
    except Exception as e:
        STATE["error"] = str(e)
    finally:
        STATE["indexing"], STATE["progress"] = False, ""
        SYNC_LOCK.release()
    return status()


def sync_async() -> None:
    threading.Thread(target=sync, daemon=True).start()


def status() -> dict:
    try:
        con = _db()
        n, d = con.execute("SELECT COUNT(*), COUNT(DISTINCT doc) FROM chunks").fetchone()
        con.close()
    except Exception:
        n = d = 0
    return {**STATE, "chunks": n, "docs": d}


# ------------------------------------------------------------------ 檢索
def _bigrams(t: str) -> list[str]:
    t = re.sub(r"\s+", "", t.lower())
    words = re.findall(r"[a-z0-9]+", t)
    han = re.sub(r"[a-z0-9]+", " ", t)
    return words + [han[i:i + 2] for i in range(len(han) - 1) if " " not in han[i:i + 2]]


def _load() -> dict:
    if _CACHE.get("ver") == _VER[0]:
        return _CACHE
    con = _db()
    rows = con.execute("SELECT id, doc, kind, ref, channel, channel_id, cat, title, date, t, url, src, text, emb FROM chunks").fetchall()
    con.close()
    cols = ["id", "doc", "kind", "ref", "channel", "channel_id", "cat", "title", "date", "t", "url", "src", "text"]
    meta = [dict(zip(cols, r[:13])) for r in rows]
    emb = np.frombuffer(b"".join(r[13] for r in rows), dtype=np.float32).reshape(len(rows), -1) if rows else np.zeros((0, 1024), np.float32)
    toks = [Counter(_bigrams(m["text"] + m["title"])) for m in meta]
    df = Counter(k for c in toks for k in c)
    _CACHE.clear()
    _CACHE.update({"ver": _VER[0], "meta": meta, "emb": emb, "toks": toks, "df": df,
                   "avg": (sum(sum(c.values()) for c in toks) / max(len(toks), 1))})
    return _CACHE


def search(q: str, scope: dict, k: int = 14) -> list[dict]:
    c = _load()
    meta = c["meta"]
    if not meta:
        return []
    cat_of = {ch["id"]: ch.get("category", "") for ch in watch.STATE["channels"]}
    keep = np.ones(len(meta), dtype=bool)
    rep_vids = None
    if scope.get("report"):
        p = report.report_path(scope["report"])
        if p and p.exists():
            rep_vids = {v["id"] for v in json.loads(p.read_text(encoding="utf-8")).get("videos", [])}
    for i, m in enumerate(meta):
        cat = m["cat"] or cat_of.get(m["channel_id"], "")
        if scope.get("video") and (m["ref"] != scope["video"] or m["kind"] == "sum"):
            keep[i] = False  # 問單集：不放總結（沒有時間點），讓回答引用逐字稿與章節的時間點
        elif rep_vids is not None and not (m["ref"] in rep_vids or m["ref"] == scope["report"]):
            keep[i] = False
        elif scope.get("cat") and cat != scope["cat"]:
            keep[i] = False
        elif scope.get("channel") and m["channel"] != scope["channel"]:
            keep[i] = False
        elif scope.get("src") and m["src"] != scope["src"]:
            keep[i] = False
        elif scope.get("from") and m["date"] and m["date"] < scope["from"]:
            keep[i] = False
        elif scope.get("to") and m["date"] and m["date"] > scope["to"]:
            keep[i] = False
        elif scope.get("no_reports") and m["kind"] == "rep":
            keep[i] = False
    idx = np.nonzero(keep)[0]
    if not len(idx):
        return []
    qv = embed([q])[0]
    sem = c["emb"][idx] @ qv
    # 關鍵字（BM25 簡化版，中文用兩字組）
    qt = set(_bigrams(q))
    n, avg = len(meta), c["avg"]
    kw = np.zeros(len(idx), dtype=np.float32)
    for j, i in enumerate(idx):
        tk, L = c["toks"][i], sum(c["toks"][i].values())
        s = 0.0
        for w in qt:
            f = tk.get(w, 0)
            if f:
                idf = math.log(1 + (n - c["df"][w] + 0.5) / (c["df"][w] + 0.5))
                s += idf * f * 2.2 / (f + 1.2 * (0.25 + 0.75 * L / max(avg, 1)))
        kw[j] = s
    if kw.max() > 0:
        kw = kw / kw.max()
    score = sem + 0.25 * kw
    order = idx[np.argsort(-score)]
    per_doc_max = k if scope.get("video") else 3
    rep_max = 4 if scope.get("report") else 2
    picked, per = [], Counter()
    for i in order[:200]:
        m = meta[i]
        if per[m["doc"]] >= per_doc_max or (m["kind"] == "rep" and per["__rep"] >= rep_max):
            continue
        per[m["doc"]] += 1
        if m["kind"] == "rep":
            per["__rep"] += 1
        picked.append(m)
        if len(picked) >= k:
            break
    return picked


# ------------------------------------------------------------------ 回答
def _fmt_t(t: float) -> str:
    return core.fmt_ts(t) if t else ""


def ask(q: str, scope: dict, history: list[dict], st: core.Settings) -> dict:
    t0 = time.time()
    if STATE["indexing"]:
        pass  # 索引建立中也能用，只是剛分析完的內容可能還沒進來
    if not status()["chunks"]:
        sync()
    prev_q = " ".join(h.get("q", "") for h in history[-2:])
    hits = search((prev_q + " " + q).strip() if prev_q else q, scope)
    if not hits:
        return {"answer": "在目前選的範圍裡找不到相關內容。可以放寬篩選條件（分類、頻道、日期）再問一次。",
                "sources": [], "took": round(time.time() - t0, 1)}
    hits.sort(key=lambda m: (m["date"], m["ref"], m["t"]))  # 依日期排，方便回答時間變化
    ctx, sources = [], []
    for n, m in enumerate(hits, 1):
        when = f"發布 {m['date']}" + (f"，時間 {_fmt_t(m['t'])}" if m["kind"] in ("seg", "chap") else "")
        kind = {"seg": "逐字稿", "chap": "章節", "sum": "總結", "rep": "整合報告，非原始發言"}[m["kind"]]
        ctx.append(f"[{n}] 【{m['channel']}】{m['title']}（{when}，{kind}）\n{m['text']}")
        sources.append({"n": n, **{k: m[k] for k in ("kind", "ref", "channel", "title", "date", "t", "url", "src")}})
    conv = ""
    if history:
        turns = [(h["q"], re.sub(r"\s+", " ", h.get("a", ""))[:600]) for h in history[-3:]]
        conv = "先前的對話（供理解這次的問題，回答仍以下面的資料為準）：\n" + "\n".join(
            f"問：{hq}\n答：{ha}" for hq, ha in turns) + "\n\n"
    user = f"{conv}今天日期：{time.strftime('%Y-%m-%d')}\n\n資料片段：\n\n" + "\n\n".join(ctx) + f"\n\n問題：{q}"
    job = core.Job(id="ask", settings=st)
    llm = core.LLM(st, job)
    a = llm.chat(ASK_SYS, user, num_ctx=16384)
    keep = core.keep_words_from(*{m["channel"] for m in hits}, *{m["title"] for m in hits},
                                *[ch["name"] for ch in watch.STATE["channels"]])
    a = core.apply_fixes(core.to_trad(core.strip_think(a), keep=keep, phrases=False).strip())[0]
    used = {int(x) for x in re.findall(r"\[(\d+)\]", a)}
    return {"answer": a, "sources": [s for s in sources if s["n"] in used] or sources,
            "all_sources": len(sources), "took": round(time.time() - t0, 1)}


# ------------------------------------------------------------------ 對話紀錄
def _hist() -> list[dict]:
    try:
        return json.loads(HISTORY_FILE.read_text(encoding="utf-8"))
    except Exception:
        return []


def history_list() -> list[dict]:
    with HIST_LOCK:
        return [{"id": c["id"], "title": c["title"], "created": c["created"], "updated": c.get("updated", c["created"]),
                 "turns": len(c["turns"]), "scope": c.get("scope", {})}
                for c in sorted(_hist(), key=lambda c: c.get("updated", c["created"]), reverse=True)]


def history_get(cid: str) -> dict | None:
    with HIST_LOCK:
        return next((c for c in _hist() if c["id"] == cid), None)


def history_delete(cid: str) -> None:
    with HIST_LOCK:
        core.write_atomic(HISTORY_FILE, json.dumps([c for c in _hist() if c["id"] != cid], ensure_ascii=False, indent=1))


def ask_and_save(q: str, scope: dict, cid: str, st: core.Settings) -> dict:
    conv = history_get(cid) if cid else None
    res = ask(q, scope, (conv or {}).get("turns", []), st)
    turn = {"q": q, "a": res["answer"], "sources": res["sources"], "scope": scope, "t": time.time(), "took": res["took"]}
    with HIST_LOCK:
        all_c = _hist()
        conv = next((c for c in all_c if c["id"] == cid), None) if cid else None
        if not conv:
            conv = {"id": uuid.uuid4().hex[:10], "title": q[:40], "created": time.time(), "turns": [], "scope": scope}
            all_c.append(conv)
        conv["turns"].append(turn)
        conv["updated"] = time.time()
        conv["scope"] = scope
        core.write_atomic(HISTORY_FILE, json.dumps(all_c[-200:], ensure_ascii=False, indent=1))
    return {"conv_id": conv["id"], "turn": turn}
