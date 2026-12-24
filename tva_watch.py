"""追蹤 YouTube 頻道：定時看頻道有沒有新影片，有就自動排進分析佇列。

- 新影片來源：頻道的 RSS（youtube.com/feeds/videos.xml?channel_id=…），免 API 金鑰，列出最新 15 支；
  連結是 /shorts/ 的就是 Shorts。
- 會員專屬影片：兩層判斷
  1. 頻道的「會員專屬影片清單」（播放清單 UUMO + 頻道 ID 去掉 UC），一次拿到所有會員影片 ID
  2. 每支新影片用 yt-dlp 讀資訊時，availability = subscriber_only 或錯誤訊息提到 members 也算
- 直播：直播中 / 預告中 / 剛結束還在處理的先「等待」，之後每次檢查再看，回放能下載了才分析。
- 狀態存在 watch.json；看過的影片 ID 記在 seen，不會重複分析。
"""
from __future__ import annotations

import email.utils
import hashlib
import html
import json
import os
import re
import subprocess
import threading
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from dataclasses import fields as dc_fields
from pathlib import Path

import tva_core as core

WATCH_FILE = core.HERE / "watch.json"
LOCK = threading.RLock()
CHECKING: set[str] = set()
STATE: dict = {"interval_min": 30, "channels": []}

SETTING_KEYS = ("lang", "whisper", "backend", "model", "effort", "vision_model", "vision_frames",
                "translate", "cookies_browser")
NS = {"a": "http://www.w3.org/2005/Atom", "yt": "http://www.youtube.com/xml/schemas/2015"}
MEMBER_WORDS = ("members", "member", "會員", "Join this channel")
WAIT_LIVE = ("is_live", "is_upcoming", "post_live")
MAX_SEEN = 600
MAX_LOG = 40


# ------------------------------------------------------------------ 儲存
def load() -> None:
    global STATE
    if WATCH_FILE.exists():
        try:
            STATE = json.loads(WATCH_FILE.read_text(encoding="utf-8"))
        except Exception:
            pass
    STATE.setdefault("interval_min", 30)
    STATE.setdefault("channels", [])
    STATE.setdefault("categories", [])


def save() -> None:
    with LOCK:
        tmp = WATCH_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(STATE, ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(tmp, WATCH_FILE)


def get(cid: str) -> dict | None:
    return next((c for c in STATE["channels"] if c["id"] == cid), None)


def public() -> dict:
    with LOCK:
        chans = []
        for c in STATE["channels"]:
            d = {k: v for k, v in c.items() if k not in ("seen", "retries")}
            d["seen_count"] = len(c.get("seen", []))
            d["checking"] = c["id"] in CHECKING
            d["log"] = c.get("log", [])[-15:][::-1]
            chans.append(d)
        return {"interval_min": STATE["interval_min"], "channels": chans,
                "categories": [dict(c) for c in STATE["categories"]]}


# ------------------------------------------------------------------ yt-dlp / RSS
def _ytdlp(args: list[str], timeout: int = 90) -> subprocess.CompletedProcess:
    exe = core.HERE / ".venv" / "Scripts" / "yt-dlp.exe"
    scripts = str(core.HERE / ".venv" / "Scripts")
    env = dict(os.environ, PYTHONIOENCODING="utf-8", PATH=scripts + os.pathsep + os.environ.get("PATH", ""))
    return subprocess.run([str(exe) if exe.exists() else "yt-dlp", "--no-warnings", *args],
                          capture_output=True, timeout=timeout, creationflags=core.NO_WINDOW, env=env)


def _out(p: subprocess.CompletedProcess) -> str:
    return p.stdout.decode("utf-8", "replace").strip()


def _err(p: subprocess.CompletedProcess) -> str:
    lines = [ln for ln in p.stderr.decode("utf-8", "replace").splitlines() if "ERROR" in ln]
    return (lines[-1] if lines else p.stderr.decode("utf-8", "replace").strip()[-300:]).replace("ERROR: ", "")


def resolve_channel(url: str, cookies: str = "") -> dict:
    """頻道網址 / @帳號 / 影片網址 → {id, name, handle, url}"""
    url = url.strip()
    if re.fullmatch(r"@[\w.\-]+", url):
        url = "https://www.youtube.com/" + url
    if not re.match(r"https?://", url):
        raise ValueError("請貼上 YouTube 頻道網址（例如 https://www.youtube.com/@帳號）")
    ck = ["--cookies-from-browser", cookies] if cookies else []
    m = re.search(r"/channel/(UC[\w-]{22})", url)
    if m:
        cid = m.group(1)
        feed = fetch_feed(cid)
        return {"id": cid, "name": feed["title"] or cid, "handle": "", "url": f"https://www.youtube.com/channel/{cid}"}
    if re.search(r"(watch\?|youtu\.be/|/shorts/|/live/)", url):  # 貼的是影片網址 → 用影片找頻道
        p = _ytdlp([*ck, "--skip-download", "--no-playlist", "--print",
                    "%(channel_id)s\t%(channel)s\t%(uploader_id)s", url])
    else:
        base = re.sub(r"/(videos|streams|shorts|featured|playlists|community|about)/?$", "", url.split("?")[0])
        p = _ytdlp([*ck, "--flat-playlist", "-I", "1", "--print",
                    "%(playlist_channel_id)s\t%(playlist_channel)s\t%(playlist_uploader_id)s", base + "/videos"])
    line = (_out(p).splitlines() or [""])[0]
    parts = (line.split("\t") + ["", "", ""])[:3]
    if p.returncode != 0 or not parts[0].startswith("UC"):
        raise ValueError("找不到這個頻道：" + (_err(p) or "網址格式不對"))
    cid, name, handle = parts
    handle = "" if handle in ("NA", "None") else handle
    return {"id": cid, "name": name if name not in ("NA", "None") else cid, "handle": handle,
            "url": f"https://www.youtube.com/{handle}" if handle.startswith("@") else f"https://www.youtube.com/channel/{cid}"}


def fetch_feed(cid: str) -> dict:
    req = urllib.request.Request(f"https://www.youtube.com/feeds/videos.xml?channel_id={cid}",
                                 headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=30) as r:
        root = ET.fromstring(r.read())
    title = (root.findtext("a:title", "", NS) or "").strip()
    items = []
    for e in root.findall("a:entry", NS):
        vid = e.findtext("yt:videoId", "", NS)
        link = (e.find("a:link", NS).get("href") if e.find("a:link", NS) is not None else "") or ""
        items.append({"id": vid, "title": (e.findtext("a:title", "", NS) or "").strip(),
                      "published": e.findtext("a:published", "", NS), "short": "/shorts/" in link})
    return {"title": title, "items": items}


def members_ids(cid: str) -> set[str]:
    """頻道的會員專屬影片 ID（沒有會員內容的頻道這個清單不存在，回傳空集合）"""
    p = _ytdlp(["--flat-playlist", "-I", "1:60", "--print", "%(id)s",
                f"https://www.youtube.com/playlist?list=UUMO{cid[2:]}"], timeout=60)
    return set(_out(p).split()) if p.returncode == 0 else set()


def probe(vid: str, cookies: str = "") -> dict:
    ck = ["--cookies-from-browser", cookies] if cookies else []
    # 注意：不能加 --ignore-no-formats-error，加了會員影片會被誤判成 public
    p = _ytdlp([*ck, "--skip-download", "--no-playlist", "--print",
                "%(availability)s\t%(live_status)s\t%(duration)s\t%(title)s",
                f"https://www.youtube.com/watch?v={vid}"], timeout=90)
    line = (_out(p).splitlines() or [""])[0]
    if p.returncode != 0 or not line:
        err = _err(p)
        if re.search(r"live event will begin|Premieres in|premiere will begin|is_upcoming", err, re.I):
            return {"availability": "", "live_status": "is_upcoming", "duration": "", "title": "", "members": False}
        return {"error": err, "members": any(w in err for w in MEMBER_WORDS)}
    av, live, dur, title = (line.split("\t") + ["", "", "", ""])[:4]
    return {"availability": av, "live_status": live, "duration": dur, "title": title,
            "members": av in ("subscriber_only", "premium_only")}


# ------------------------------------------------------------------ 追蹤邏輯
def _log(ch: dict, vid: str, title: str, action: str) -> None:
    ch.setdefault("log", []).append({"t": time.time(), "vid": vid, "title": title, "action": action})
    del ch["log"][:-MAX_LOG]


def _seen(ch: dict, vid: str) -> None:
    s = ch.setdefault("seen", [])
    if vid not in s:
        s.append(vid)
        del s[:-MAX_SEEN]
    ch.get("waiting", {}).pop(vid, None)
    ch.get("retries", {}).pop(vid, None)


def _valid_day(d) -> str:
    """回補起始日：YYYY-MM-DD，不能是未來；不合法就當作沒填"""
    d = str(d or "").strip()
    return d if re.fullmatch(r"\d{4}-\d{2}-\d{2}", d) and d <= time.strftime("%Y-%m-%d") else ""


def list_since(ch: dict, since: str, cookies: str = "") -> list[dict]:
    """YouTube 頻道從 since 那天到現在的影片（新 → 舊），遇到更早的影片就停"""
    ck = ["--cookies-from-browser", cookies] if cookies else []
    tabs = ["videos"] + (["streams"] if ch.get("include_live", True) else [])
    out, got = [], set()
    for tab in tabs:
        p = _ytdlp([*ck, "--encoding", "utf-8", "--extractor-args", "youtube:lang=zh-TW", "--skip-download", "--ignore-errors", "--break-match-filters", f"upload_date>={since.replace('-', '')}",
                    "--print", "%(id)s\t%(upload_date)s\t%(title)s", f"{ch['url'].rstrip('/')}/{tab}"], timeout=4 * 3600)
        for ln in _out(p).splitlines():
            vid, day, title = (ln.split("\t") + ["", "", ""])[:3]
            if vid and vid not in got and day >= since.replace("-", ""):
                got.add(vid)
                out.append({"id": vid, "title": title, "day": day})
    return out


def add_channel(url: str, opts: dict) -> dict:
    settings = {k: v for k, v in (opts.get("settings") or {}).items() if k in SETTING_KEYS}
    if is_facebook_url(url):
        raise ValueError(FB_MSG)
    podcast = is_podcast_url(url)  # 依網址判斷，不管是從哪個分頁的「新增」貼進來
    info = resolve_podcast(url) if podcast else resolve_channel(url, settings.get("cookies_browser", ""))
    if podcast:
        info["kind"] = "podcast"
    with LOCK:
        if get(info["id"]):
            raise ValueError(f"已經在追蹤「{info['name']}」了")
        ch = {**info, "enabled": True, "added": time.time(),
              "skip_members": bool(opts.get("skip_members", True)),
              "skip_shorts": bool(opts.get("skip_shorts", True)),
              "include_live": bool(opts.get("include_live", True)),
              "audio_only": bool(opts.get("audio_only", False)),
              "backfill": max(0, min(15, int(opts.get("backfill") or 0))),
              "since": _valid_day(opts.get("since")),
              "settings": settings, "seen": [], "waiting": {}, "retries": {}, "log": [],
              "initialized": False, "last_check": 0, "last_error": "", "last_result": "尚未檢查",
              "queued_total": 0, "category": opts.get("category") or ""}
        STATE["channels"].append(ch)
        save()
    return ch


def update_channel(cid: str, patch: dict) -> dict:
    with LOCK:
        ch = get(cid)
        if not ch:
            raise ValueError("找不到這個追蹤頻道")
        for k in ("enabled", "skip_members", "skip_shorts", "include_live", "audio_only"):
            if k in patch:
                ch[k] = bool(patch[k])
        if isinstance(patch.get("settings"), dict):
            ch["settings"] = {k: v for k, v in patch["settings"].items() if k in SETTING_KEYS}
        if "category" in patch:
            ch["category"] = patch["category"] if get_cat(patch["category"] or "") else ""
        for k in ("fast_on", "fast_weekdays"):
            if k in patch:
                ch[k] = bool(patch[k])
        for k in ("fast_from", "fast_to"):
            if k in patch:
                ch[k] = _valid_time(patch[k])
        if "fast_every" in patch:
            ch["fast_every"] = max(2, min(30, int(patch["fast_every"])))
        save()
        return ch


def remove_channel(cid: str) -> None:
    with LOCK:
        STATE["channels"] = [c for c in STATE["channels"] if c["id"] != cid]
        save()


def check_channel(cid: str, enqueue, already) -> str:
    """檢查一個頻道。enqueue(settings, note) 把影片排進佇列；already(vid) 回傳是否已分析 / 已在佇列。"""
    with LOCK:
        ch = get(cid)
        if not ch or cid in CHECKING:
            return ""
        CHECKING.add(cid)
    try:
        return (_check_podcast if ch.get("kind") == "podcast" else _check)(ch, enqueue, already)
    except Exception as e:
        with LOCK:
            ch["last_error"] = f"檢查失敗：{e}"
            ch["last_check"] = time.time()
            ch["last_result"] = "檢查失敗"
            save()
        return ch["last_error"]
    finally:
        with LOCK:
            CHECKING.discard(cid)


def _check(ch: dict, enqueue, already) -> str:
    feed = fetch_feed(ch["id"])
    items = feed["items"]
    cookies = ch.get("settings", {}).get("cookies_browser", "")
    since = ch.get("since", "") if not ch.get("initialized") else ""
    back = list_since(ch, since, cookies) if since else []  # 回補：從指定日期到現在（可能要列很久，不能拿著鎖）
    with LOCK:
        if feed["title"]:
            ch["name"] = feed["title"]
        if not ch.get("initialized"):
            # 第一次：目前已有的影片當作看過，只有「補分析最近 N 支」或「從某天開始回補」的不算
            keep = {e["id"] for e in [e for e in items if not (e["short"] and ch["skip_shorts"])][:ch.get("backfill", 0)]}
            keep |= {e["id"] for e in back}
            for e in items:
                if e["id"] not in keep:
                    _seen(ch, e["id"])
            feed_ids = {e["id"] for e in items}
            for e in reversed(back):  # 不在 RSS 裡的舊影片：放進等待清單，下面會逐支處理
                if e["id"] not in feed_ids:
                    ch.setdefault("waiting", {})[e["id"]] = {"title": e["title"], "reason": f"回補 {since} 起的舊影片", "since": time.time()}
            if since:
                _log(ch, "", f"從 {since} 開始回補", f"找到 {len(back)} 支")
            ch["initialized"] = True
        seen = set(ch.get("seen", []))
        waiting = dict(ch.get("waiting", {}))
    titles = {e["id"]: e["title"] for e in items}
    shorts = {e["id"] for e in items if e["short"]}
    todo = [e["id"] for e in reversed(items) if e["id"] not in seen]          # 舊 → 新
    todo += [v for v in waiting if v not in todo]
    queued = skipped = wait_n = 0
    members = None
    for vid in todo:
        title = titles.get(vid) or waiting.get(vid, {}).get("title", vid)
        if vid in shorts and ch["skip_shorts"]:
            with LOCK:
                _seen(ch, vid); _log(ch, vid, title, "Shorts，略過")
            skipped += 1
            continue
        if already(vid):
            with LOCK:
                _seen(ch, vid); _log(ch, vid, title, "已分析過 / 已在佇列")
            continue
        if members is None:  # 有新影片才去抓會員清單，一次檢查只抓一次
            members = members_ids(ch["id"])
        if vid in members and ch["skip_members"]:
            with LOCK:
                _seen(ch, vid); _log(ch, vid, title, "會員專屬，略過")
            skipped += 1
            continue
        info = probe(vid, cookies)
        title = info.get("title") or title
        if info.get("error"):
            if info["members"]:
                with LOCK:
                    _seen(ch, vid)
                    _log(ch, vid, title, "會員專屬，略過" if ch["skip_members"]
                         else "會員專屬，但目前的瀏覽器 cookies 沒有會員權限，略過")
                skipped += 1
                continue
            with LOCK:  # 暫時性錯誤：下次再試，連續 3 次失敗就放棄
                r = ch.setdefault("retries", {})
                r[vid] = r.get(vid, 0) + 1
                if r[vid] >= 3:
                    _seen(ch, vid); _log(ch, vid, title, f"讀取失敗，放棄：{info['error'][:120]}")
                else:
                    ch.setdefault("waiting", {})[vid] = {"title": title, "reason": "讀取失敗，稍後重試", "since": time.time()}
            continue
        if info["members"] and ch["skip_members"]:
            with LOCK:
                _seen(ch, vid); _log(ch, vid, title, "會員專屬，略過")
            skipped += 1
            continue
        live = info.get("live_status", "")
        if live in WAIT_LIVE or live == "was_live":
            if not ch["include_live"]:
                with LOCK:
                    _seen(ch, vid); _log(ch, vid, title, "直播，略過")
                skipped += 1
                continue
            if live in WAIT_LIVE:
                reason = {"is_live": "直播中，結束後再分析", "is_upcoming": "直播 / 首播預告，等開播結束",
                          "post_live": "直播剛結束，等 YouTube 處理完回放"}[live]
                with LOCK:
                    w = ch.setdefault("waiting", {})
                    if vid not in w:
                        _log(ch, vid, title, reason)
                    w[vid] = {"title": title, "reason": reason, "since": w.get(vid, {}).get("since", time.time())}
                wait_n += 1
                continue
        st = core.Settings(source=f"https://www.youtube.com/watch?v={vid}",
                           **{k: v for k, v in ch.get("settings", {}).items()
                              if k in {f.name for f in dc_fields(core.Settings)}})
        st.vision_frames = int(st.vision_frames or 0)
        st.label = f"{ch['name']}｜{title}"
        st.priority = not str(waiting.get(vid, {}).get("reason", "")).startswith("回補")  # 回補舊影片不插隊
        st.audio_only = bool(ch.get("audio_only"))  # 談話節目：只抓聲音
        enqueue(st, f"追蹤頻道「{ch['name']}」的新影片")
        with LOCK:
            _seen(ch, vid); _log(ch, vid, title, "已加入佇列")
            ch["found_today"] = time.strftime("%Y-%m-%d")
            ch["queued_total"] = ch.get("queued_total", 0) + 1
        queued += 1
    with LOCK:
        parts = [f"新增 {queued} 支" if queued else "沒有新影片"]
        if skipped:
            parts.append(f"略過 {skipped} 支")
        if ch.get("waiting"):
            parts.append(f"等待中 {len(ch['waiting'])} 支")
        ch["last_result"] = "、".join(parts)
        ch["last_error"] = ""
        ch["last_check"] = time.time()
        save()
        return ch["last_result"]


# ------------------------------------------------------------------ Podcast
# Apple Podcasts / Spotify / RSS 網址 → 節目的公開 RSS；RSS 裡每一集都附音檔網址。
# Spotify 獨家節目沒有公開 RSS，音檔也有保護，抓不到。
ITUNES_NS = "{http://www.itunes.com/dtds/podcast-1.0.dtd}"
SHORT_SEC = 180  # 3 分鐘以下（或標題有 #shorts）當作短集數


FB_MSG = ("Facebook 粉專目前沒辦法自動追蹤：Facebook 不提供公開的影片清單（需要登入，yt-dlp 也不支援列出粉專影片）。"
          "單支 Facebook 影片可以到「新增分析」貼網址分析。")


def is_facebook_url(url: str) -> bool:
    return bool(re.search(r"(^|[/.])(facebook\.com|fb\.watch|fb\.com)(/|$)", url.strip().lower()))


def is_podcast_url(url: str) -> bool:
    u = url.strip().lower()
    return "podcasts.apple.com" in u or "open.spotify.com/show" in u or "open.spotify.com/episode" in u \
        or (u.startswith("http") and "youtube.com" not in u and "youtu.be" not in u and not is_facebook_url(u))


def _http(url: str, ua: str = "Mozilla/5.0", timeout: int = 30) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": ua, "Accept-Language": "zh-TW,zh;q=0.9"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def _itunes(params: str) -> list[dict]:
    return json.loads(_http("https://itunes.apple.com/" + params)).get("results", [])


def _norm(s: str) -> str:
    return re.sub(r"[\s|｜:：\-_·・]+", "", (s or "").lower())


def resolve_podcast(url: str) -> dict:
    """節目網址 → {id, name, author, feed, url, image}"""
    url = url.strip()
    m = re.search(r"podcasts\.apple\.com/.*?id(\d+)", url)
    if m:
        res = [r for r in _itunes(f"lookup?id={m.group(1)}&entity=podcast") if r.get("feedUrl")]
        if not res:
            info = _itunes(f"lookup?id={m.group(1)}&entity=podcast")
            name = f"「{info[0].get('collectionName')}」" if info else "這個節目"
            raise ValueError(f"{name}沒有公開的 RSS（Apple 獨家，或發布者不開放），沒辦法用 Podcast 追蹤。"
                             "如果節目也有 YouTube 頻道，可以改貼 YouTube 頻道網址追蹤")
        r = res[0]
        return {"id": f"pd{r['collectionId']}", "name": r.get("collectionName", ""), "author": r.get("artistName", ""),
                "feed": r["feedUrl"], "url": r.get("collectionViewUrl", url).split("?")[0], "image": r.get("artworkUrl600", "")}
    m = re.search(r"open\.spotify\.com/(?:intl-\w+/)?(show|episode)/(\w+)", url)
    if m:
        if m.group(1) == "episode":
            raise ValueError("這是單集的網址，請貼 Spotify「節目」頁的網址（open.spotify.com/show/…）")
        # 一般瀏覽器會拿到空殼網頁；用簡單的 User-Agent 才會有節目名稱與作者
        h = _http(f"https://open.spotify.com/show/{m.group(2)}", ua="curl/8.0").decode("utf-8", "replace")
        t = re.search(r'og:title" content="([^"]*)"', h)
        d = re.search(r'og:description" content="([^"]*)"', h)
        if not t:
            raise ValueError("讀不到這個 Spotify 節目的資訊")
        name = html.unescape(t.group(1))
        desc = html.unescape(d.group(1)) if d else ""
        author = (desc.split("·")[1].strip() if desc.count("·") >= 2 else "")
        cands = []
        for country in ("tw", "us"):
            cands += [r for r in _itunes(f"search?media=podcast&country={country}&limit=15&term=" + urllib.parse.quote(name))
                      if r.get("feedUrl")]
        best = next((r for r in cands if _norm(r.get("collectionName")) == _norm(name)
                     and (not author or _norm(author) in _norm(r.get("artistName")) or _norm(r.get("artistName")) in _norm(author))), None) \
            or next((r for r in cands if _norm(r.get("collectionName")) == _norm(name)), None)
        if not best:
            raise ValueError(f"「{name}」找不到公開的 RSS，可能是 Spotify 獨家節目（獨家節目的音檔有保護，沒辦法分析）")
        return {"id": f"pd{best['collectionId']}", "name": best.get("collectionName", name), "author": best.get("artistName", author),
                "feed": best["feedUrl"], "url": f"https://open.spotify.com/show/{m.group(2)}", "image": best.get("artworkUrl600", "")}
    # 其他網址：當作 RSS 直接讀
    try:
        feed = fetch_podcast(url)
    except Exception:
        raise ValueError("看不懂這個網址：請貼 Apple Podcasts、Spotify 節目頁，或節目的 RSS 網址")
    return {"id": "pd" + hashlib.md5(url.encode()).hexdigest()[:10], "name": feed["title"], "author": feed["author"],
            "feed": url, "url": feed["link"] or url, "image": feed["image"]}


def _ep_key(guid: str) -> str:
    return "pod_" + re.sub(r"[^A-Za-z0-9_-]+", "_", guid)[-40:].strip("_")


def _dur(s: str) -> int:
    try:
        parts = [float(x) for x in (s or "").split(":")]
    except ValueError:
        return 0
    v = 0.0
    for p in parts:
        v = v * 60 + p
    return int(v)


def fetch_podcast(feed_url: str, limit: int = 30) -> dict:
    root = ET.fromstring(_http(feed_url, timeout=40))
    ch = root.find("channel")
    if ch is None:
        raise ValueError("不是 Podcast RSS")
    img_el = ch.find(ITUNES_NS + "image")
    image = (img_el.get("href") if img_el is not None else "") or ch.findtext("image/url", "") or ""
    items = []
    for it in ch.findall("item")[:limit]:
        enc = it.find("enclosure")
        if enc is None or not enc.get("url"):
            continue
        title = (it.findtext("title") or "").strip()
        guid = (it.findtext("guid") or enc.get("url")).strip()
        try:
            pub = email.utils.parsedate_to_datetime(it.findtext("pubDate") or "").timestamp()
        except Exception:
            pub = 0
        dur = _dur(it.findtext(ITUNES_NS + "duration"))
        ie = it.find(ITUNES_NS + "image")
        items.append({"id": _ep_key(guid), "title": title, "audio": enc.get("url"), "published": pub,
                      "link": (it.findtext("link") or "").strip(), "duration": dur,
                      "image": (ie.get("href") if ie is not None else "") or image,
                      "short": "#shorts" in title.lower() or (0 < dur < SHORT_SEC)})
    return {"title": (ch.findtext("title") or "").strip(), "author": (ch.findtext(ITUNES_NS + "author") or "").strip(),
            "link": (ch.findtext("link") or "").strip(), "image": image, "items": items}


def _check_podcast(ch: dict, enqueue, already) -> str:
    since = ch.get("since", "") if not ch.get("initialized") else ""
    feed = fetch_podcast(ch["feed"], limit=100000 if since else 30)
    items = feed["items"]
    with LOCK:
        if not ch.get("initialized"):
            keep = {e["id"] for e in [e for e in items if not (e["short"] and ch["skip_shorts"])][:ch.get("backfill", 0)]}
            if since:  # 從指定日期開始回補（依發布日期）
                keep |= {e["id"] for e in items if e["published"] and core.local_date(e["published"]) >= since}
                _log(ch, "", f"從 {since} 開始回補", f"找到 {sum(1 for e in items if e['id'] in keep)} 集")
            for e in items:
                if e["id"] not in keep:
                    _seen(ch, e["id"])
            ch["initialized"] = True
        seen = set(ch.get("seen", []))
    queued = skipped = 0
    for e in reversed(items):  # 舊 → 新
        if e["id"] in seen:
            continue
        if e["short"] and ch["skip_shorts"]:
            with LOCK:
                _seen(ch, e["id"]); _log(ch, e["id"], e["title"], "短集數，略過")
            skipped += 1
            continue
        if already(e["id"]):
            with LOCK:
                _seen(ch, e["id"]); _log(ch, e["id"], e["title"], "已分析過 / 已在佇列")
            continue
        st = core.Settings(source=e["audio"], **{k: v for k, v in ch.get("settings", {}).items()
                                                  if k in {f.name for f in dc_fields(core.Settings)}})
        st.vision_model, st.vision_frames = "", 0
        st.label = f"{ch['name']}｜{e['title']}"
        st.meta = {"kind": "podcast", "key": e["id"], "channel": ch["name"], "title": e["title"],
                   "channel_id": ch["id"], "published": e["published"], "page": e["link"] or ch.get("url", ""),
                   "thumb": e["image"] or ch.get("image", "")}
        st.priority = time.time() - float(e["published"] or 0) < 3 * 86400  # 三天內發布的才算每天的新集數
        enqueue(st, f"追蹤 Podcast「{ch['name']}」的新集數")
        with LOCK:
            _seen(ch, e["id"]); _log(ch, e["id"], e["title"], "已加入佇列")
            ch["queued_total"] = ch.get("queued_total", 0) + 1
            if core.local_date(e["published"] or 0) == time.strftime("%Y-%m-%d"):
                ch["found_today"] = time.strftime("%Y-%m-%d")  # 今天的集數已抓到 → 加快檢查可以停了
        queued += 1
    with LOCK:
        parts = [f"新增 {queued} 集" if queued else "沒有新集數"]
        if skipped:
            parts.append(f"略過 {skipped} 集")
        ch["last_result"] = "、".join(parts)
        ch["last_error"] = ""
        ch["last_check"] = time.time()
        save()
        return ch["last_result"]


# ------------------------------------------------------------------ 分類與每日報告
REPORT_KEYS = ("backend", "model", "effort")


def get_cat(cat_id: str) -> dict | None:
    return next((c for c in STATE["categories"] if c["id"] == cat_id), None)


def _valid_time(t: str) -> str:
    m = re.fullmatch(r"(\d{1,2}):(\d{2})", (t or "").strip())
    if not m or int(m.group(1)) > 23 or int(m.group(2)) > 59:
        raise ValueError("時間格式要像 22:00")
    return f"{int(m.group(1)):02d}:{m.group(2)}"


def add_category(name: str, report_time: str = "22:00", settings: dict | None = None) -> dict:
    name = core.safe_name(name, 30)
    if not name:
        raise ValueError("請輸入分類名稱")
    with LOCK:
        if any(c["name"] == name for c in STATE["categories"]):
            raise ValueError(f"已經有「{name}」這個分類了")
        cat = {"id": "c" + str(int(time.time() * 1000))[-9:], "name": name, "report_time": _valid_time(report_time),
               "report_enabled": True, "settings": {k: v for k, v in (settings or {}).items() if k in REPORT_KEYS},
               "weekly_enabled": True, "weekly_day": 6, "weekly_time": "22:00",
               "created": time.time(), "last_report_date": time.strftime("%Y-%m-%d", time.localtime(time.time() - 86400))}
        STATE["categories"].append(cat)
        save()
        return cat


def update_category(cat_id: str, patch: dict) -> tuple[dict, str]:
    """回傳 (分類, 舊名稱)；改名時報告資料夾由呼叫端搬移"""
    with LOCK:
        cat = get_cat(cat_id)
        if not cat:
            raise ValueError("找不到這個分類")
        old = cat["name"]
        if "name" in patch:
            name = core.safe_name(patch["name"], 30)
            if not name:
                raise ValueError("請輸入分類名稱")
            if any(c["name"] == name and c["id"] != cat_id for c in STATE["categories"]):
                raise ValueError(f"已經有「{name}」這個分類了")
            cat["name"] = name
        if "report_time" in patch:
            cat["report_time"] = _valid_time(patch["report_time"])
        if "report_enabled" in patch:
            cat["report_enabled"] = bool(patch["report_enabled"])
        if "weekly_enabled" in patch:
            cat["weekly_enabled"] = bool(patch["weekly_enabled"])
        if "weekly_day" in patch:
            cat["weekly_day"] = max(0, min(6, int(patch["weekly_day"])))
        if "weekly_time" in patch:
            cat["weekly_time"] = _valid_time(patch["weekly_time"])
        for k in ("push_daily", "push_weekly", "auto_rewrite"):
            if k in patch:
                cat[k] = bool(patch[k])
        if isinstance(patch.get("push_sections"), list):
            cat["push_sections"] = [str(x) for x in patch["push_sections"]]
        if isinstance(patch.get("settings"), dict):
            cat["settings"] = {k: v for k, v in patch["settings"].items() if k in REPORT_KEYS}
        save()
        return cat, old


def remove_category(cat_id: str) -> None:
    with LOCK:
        STATE["categories"] = [c for c in STATE["categories"] if c["id"] != cat_id]
        for ch in STATE["channels"]:
            if ch.get("category") == cat_id:
                ch["category"] = ""
        save()


def cat_channels(cat_id: str) -> list[dict]:
    return [c for c in STATE["channels"] if c.get("category") == cat_id]


def due_reports() -> list[tuple[str, str]]:
    """到了報告時間、今天（或昨天漏掉的）還沒產生的 → [(分類 id, 日期)]，並先記下避免重複觸發"""
    out = []
    now = time.time()
    today = time.strftime("%Y-%m-%d", time.localtime(now))
    yday = time.strftime("%Y-%m-%d", time.localtime(now - 86400))
    changed = False
    with LOCK:
        for cat in STATE["categories"]:
            if not cat.get("report_enabled", True) or not cat_channels(cat["id"]):
                continue
            hh, mm = map(int, cat["report_time"].split(":"))
            last = cat.get("last_report_date", "")
            t_today = time.mktime(time.strptime(f"{today} {hh}:{mm}", "%Y-%m-%d %H:%M"))
            t_yday = t_today - 86400
            if last < yday and cat.get("created", 0) < t_yday:  # 昨天那時程式沒開 → 補做
                out.append((cat["id"], yday))
                cat["last_report_date"] = yday
            if now >= t_today and cat.get("last_report_date", "") < today:
                out.append((cat["id"], today))
                cat["last_report_date"] = today
        # 週報：每週固定一天（預設週日 weekly_day=6，0=週一）、固定時間，涵蓋到那天為止的 7 天
        for cat in STATE["categories"]:
            if not cat.get("weekly_enabled", True) or not cat_channels(cat["id"]):
                continue
            wd, wt = int(cat.get("weekly_day", 6)), cat.get("weekly_time") or "22:00"
            hh, mm = map(int, wt.split(":"))
            # 最近一次「應該產生週報」的時間點
            back = (time.localtime(now).tm_wday - wd) % 7
            day = time.strftime("%Y-%m-%d", time.localtime(now - back * 86400))
            due = time.mktime(time.strptime(f"{day} {hh}:{mm}", "%Y-%m-%d %H:%M"))
            if due > now:  # 今天就是週報日但還沒到時間 → 看上一週
                day = time.strftime("%Y-%m-%d", time.localtime(due - 7 * 86400))
                due -= 7 * 86400
            last = cat.get("last_weekly_date", "")
            if not last:  # 週報功能剛開始用：以前的週不補做，從下一次開始
                cat["last_weekly_date"] = day
                changed = True
                continue
            if last < day and cat.get("created", 0) < due and now - due < 7 * 86400:
                out.append((cat["id"], "週報_" + day))
                cat["last_weekly_date"] = day
        if out or changed:
            save()
    return out


def fast_active(c: dict, now: float | None = None) -> bool:
    """這個來源現在是否在「加快檢查」時段（例如平日 08:30～10:30）；今天的新集數已抓到就恢復一般間隔"""
    if not c.get("fast_on"):
        return False
    lt = time.localtime(now or time.time())
    if c.get("fast_weekdays", True) and lt.tm_wday >= 5:
        return False
    hm = time.strftime("%H:%M", lt)
    if not (c.get("fast_from", "08:30") <= hm < c.get("fast_to", "10:30")):
        return False
    return c.get("found_today") != time.strftime("%Y-%m-%d", lt)


def due_channels() -> list[str]:
    with LOCK:
        now, iv = time.time(), max(5, int(STATE.get("interval_min", 30))) * 60
        return [c["id"] for c in STATE["channels"]
                if c.get("enabled", True) and c["id"] not in CHECKING
                and now - c.get("last_check", 0) >= (max(2, int(c.get("fast_every", 5))) * 60 - 20 if fast_active(c, now) else iv)]


def scheduler(enqueue, already, start_report=None, stop: threading.Event | None = None) -> None:
    """背景排程：每分鐘看一次哪些頻道到了檢查時間、哪些分類到了報告時間"""
    time.sleep(15)  # 程式剛開時先讓其他東西啟動
    while not (stop and stop.is_set()):
        try:
            if start_report:
                for cat_id, date in due_reports():
                    start_report(cat_id, date)
            for cid in due_channels():
                check_channel(cid, enqueue, already)
        except Exception as e:  # 排程不能因為一次錯誤就停掉
            print("scheduler error:", e)
        time.sleep(60)
