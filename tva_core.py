"""take_video_apart 核心流程（給網頁介面與命令列共用）。

  1. claude-real-video (crv)：下載 / 讀取影片 → 場景抽幀 + 字幕或 Whisper 逐字稿
  2. (選用) Ollama 視覺模型描述關鍵畫面
  3. 非中文逐字稿 → 繁體中文翻譯；簡體 → 繁體轉換
  4. AI 後端（Ollama / Claude CLI / Codex CLI）分段筆記 → 合併總結
  5. 寫出 分析結果.json / 總結.md / 分段筆記.md（檔名皆為中文），並刪掉影片檔
"""
from __future__ import annotations

import base64
import json
import os
import re
import shutil
import socket
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.request
from contextlib import contextmanager
from dataclasses import dataclass, field, asdict
from pathlib import Path
from typing import Callable

import tva_config as config
import tva_idle as idle
import tva_lang as lang

HERE = Path(__file__).resolve().parent
OUTPUT = HERE / "output"


def read_json(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


def write_atomic(path: Path, text: str) -> None:
    """先寫暫存檔、寫完再改名成正式檔名，別的程式不會讀到寫到一半的檔案"""
    path = Path(path)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    with open(tmp, "w", encoding="utf-8", newline="") as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())
    for i in range(10):  # 正式檔剛好被別的程式開著（Windows 會拒絕取代）：稍等再試
        try:
            os.replace(tmp, path)
            return
        except PermissionError:
            time.sleep(0.3 * (i + 1))
    tmp.unlink(missing_ok=True)
    raise PermissionError(f"無法寫入 {path}（檔案被其他程式鎖住）")


# 股票分類用的掛勾（app.py 設定）：STRICT_HOOK(info) → 該集是否套用「只根據逐字稿」規則；
# MENTIONS_HOOK(job, out, info, segs, llm, summary) → 產生點名紀錄
STRICT_HOOK: "Callable[[dict], bool] | None" = None
RELEVANCE_HOOK = None  # 無關集數過濾（tva_relevance.check），由 app.py 設定
MENTIONS_HOOK: "Callable | None" = None
OLLAMA_HOST = os.environ.get("OLLAMA_HOST", "http://localhost:11434")
if not OLLAMA_HOST.startswith("http"):
    OLLAMA_HOST = "http://" + OLLAMA_HOST
# 本地模型閒置超過 2 分鐘就由 Ollama 自動卸載，釋放顯存
KEEP_ALIVE = "2m"
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

try:
    from opencc import OpenCC
    _s2t = OpenCC("s2twp")   # 字＋台灣用語（视频→影片、软件→軟體），給 Whisper 的簡體逐字稿
    _s2t_char = OpenCC("s2tw")  # 只轉字，給 AI 產生的文字（本來就是繁體，避免「數據」被改成「資料」）
except Exception:  # opencc 不在時只是少了簡轉繁
    _s2t = _s2t_char = None

# 這些字串在轉換前先保護起來：OpenCC 會把本來就是繁體的「游」當簡體轉成「遊」（例如人名游庭皓）
KEEP_WORDS: set[str] = set()


def to_trad(text: str, keep=(), phrases: bool = True) -> str:
    """簡轉繁。keep：不要轉的字串（頻道名稱、人名等）；phrases=False 時不做台灣用語替換。"""
    cc = _s2t if phrases else _s2t_char
    if not (cc and text):
        return text
    words = sorted({w for w in (*keep, *KEEP_WORDS) if w and len(w) >= 2 and w in text}, key=len, reverse=True)
    for i, w in enumerate(words):
        text = text.replace(w, f"{i}")
    text = cc.convert(text).replace("臺", "台")  # 台灣常用「台」
    for i, w in enumerate(words):
        text = text.replace(f"{i}", w)
    return text


# --------------------------------------------------------------- 詞彙表
# terms：專有名詞正確寫法 → 給 Whisper 當 hotwords、給 AI 當參考
# fixes：常見誤聽 → 正確寫法，逐字稿與 AI 輸出都會直接替換
GLOSSARY_FILE = HERE / "glossary.json"
DEFAULT_GLOSSARY = {
    "terms": ["黃仁勳", "輝達", "台積電", "鮑爾", "華許", "聯準會", "巴菲特", "蒙格", "費半", "那斯達克",
              "道瓊", "標普", "川普", "馬斯克", "特斯拉", "蘇姿丰", "超微", "博通", "美光", "鴻海", "聯發科"],
    "fixes": {w: "黃仁勳" for w in ["黃文勳", "黃恩勳", "黃倫勳", "黃雲勳", "黃昀勳", "黃南勳",
                                  "黃仁君", "黃仁軍", "黃仁遜", "黃仁炫", "黃仁駿"]}
             | {"揮達": "輝達", "灰達": "輝達", "包爾": "鮑爾"},
}


def load_glossary() -> dict:
    try:
        g = read_json(GLOSSARY_FILE)
    except Exception:
        g = DEFAULT_GLOSSARY
        write_atomic(GLOSSARY_FILE, json.dumps(g, ensure_ascii=False, indent=1))
    return {"terms": [t for t in g.get("terms", []) if t], "fixes": {k: v for k, v in g.get("fixes", {}).items() if k and k != v}}


def save_glossary(g: dict) -> dict:
    terms, seen = [], set()
    for t in g.get("terms", []):
        t = str(t).strip()
        if t and t not in seen:
            seen.add(t)
            terms.append(t)
    fixes = {str(k).strip(): str(v).strip() for k, v in (g.get("fixes") or {}).items()
             if str(k).strip() and str(v).strip() and str(k).strip() != str(v).strip()}
    write_atomic(GLOSSARY_FILE, json.dumps({"terms": terms, "fixes": fixes}, ensure_ascii=False, indent=1))
    return load_glossary()


def apply_fixes(text: str, fixes: dict | None = None) -> tuple[str, int]:
    """把誤聽詞換成正確寫法，回傳（新文字, 替換次數）。長的詞先換，避免被短的詞切壞。"""
    fixes = load_glossary()["fixes"] if fixes is None else fixes
    n = 0
    for w in sorted(fixes, key=len, reverse=True):
        c = text.count(w)
        if c:
            text = text.replace(w, fixes[w])
            n += c
    return text, n


def fix_transcript(out: Path, segs: list[dict]) -> int:
    fixes = load_glossary()["fixes"]
    n = 0
    for s in segs:
        s["text"], c = apply_fixes(s["text"], fixes)
        n += c
    for en in ("transcript.txt", "transcript.json"):
        f = fp(out, en)
        if f.exists():
            t, _ = apply_fixes(f.read_text(encoding="utf-8"), fixes)
            write_atomic(f, t)
    return n


def refix_all() -> dict:
    """把目前的誤聽替換表套用到所有已分析的影片與報告（逐字稿、筆記、總結）"""
    fixes = load_glossary()["fixes"]
    files = total = 0
    for f in OUTPUT.rglob("*"):
        if f.is_file() and f.suffix.lower() in (".txt", ".md", ".json") and f.stat().st_size < 30_000_000:
            try:
                t = f.read_text(encoding="utf-8")
            except Exception:
                continue
            t2, n = apply_fixes(t, fixes)
            if n:
                write_atomic(f, t2)
                files += 1
                total += n
    return {"files": files, "replaced": total}


def glossary_hint() -> str:
    g = load_glossary()
    return ("專有名詞正確寫法（逐字稿若出現發音相近的錯字，請改用這些寫法）：" + "、".join(g["terms"])) if g["terms"] else ""


def keep_words_from(*texts: str) -> list[str]:
    """從頻道名稱、影片標題切出可能是專有名詞的片段，避免被誤轉"""
    out = []
    for t in texts:
        if not t:
            continue
        out.append(t)
        parts = [p for p in re.split(r"[\s_|｜/\\()（）【】\[\]「」『』:：,，.。!！?？~～\-–—的]+", t) if len(p) >= 2]
        out += parts
        # 人名多半在開頭（例如「游庭皓的財經皓角」→ 游庭皓），前 2～4 個字也保護
        out += [p[:n] for p in parts for n in (2, 3, 4) if len(p) > n and re.match(r"[一-鿿]{%d}" % n, p)]
    return out


def fmt_ts(sec: float) -> str:
    sec = int(sec)
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"


def parse_ts(s: str) -> float:
    parts = [float(p) for p in s.strip().split(":")]
    v = 0.0
    for p in parts:
        v = v * 60 + p
    return v


def slug_for(source: str) -> str:
    if re.match(r"https?://", source):
        m = re.search(r"(?:v=|youtu\.be/|shorts/|live/|embed/|reel/|reels/|p/|video/)([A-Za-z0-9_-]{5,})", source)
        if m:
            return m.group(1)
        return re.sub(r"[^A-Za-z0-9_-]+", "_", source.split("//", 1)[1])[-40:].strip("_")
    return re.sub(r"[^\w\-]+", "_", Path(source).stem)[:60] or "video"


def safe_name(text: str, limit: int = 80) -> str:
    """把頻道 / 標題轉成 Windows 可用的資料夾名稱"""
    text = (text or "").replace("/", "-").replace("\\", "-").replace(":", "：").replace("'", "’")
    text = re.sub(r'[<>"|?*\x00-\x1f#%]+', " ", text)
    text = re.sub(r"\s+", " ", text).strip(" ._")
    return text[:limit].rstrip(" ._")


def published_ts(ts: str, upload_date: str) -> float:
    """影片發布時間（直播取開播時間）→ epoch 秒；只有日期時取當天中午，避免時區把日期推到隔天"""
    try:
        if ts:
            return float(ts)
    except ValueError:
        pass
    if re.fullmatch(r"\d{8}", upload_date or ""):
        return time.mktime(time.strptime(upload_date + " 12", "%Y%m%d %H"))
    return 0.0


def local_date(epoch: float) -> str:
    return time.strftime("%Y-%m-%d", time.localtime(epoch)) if epoch else ""


def fetch_meta(st: "Settings", job: "Job | None" = None) -> dict:
    """用 yt-dlp 只讀取網址影片的頻道與標題（不下載），失敗則回傳空 dict"""
    if not re.match(r"https?://", st.source):
        return {}
    exe = HERE / ".venv" / "Scripts" / "yt-dlp.exe"
    cmd = [str(exe) if exe.exists() else "yt-dlp", "--skip-download", "--no-playlist", "--no-warnings",
           "--print", "%(channel,uploader,creator,uploader_id)s\t%(title,fulltitle)s\t%(id)s\t"
                      "%(channel_id)s\t%(release_timestamp,timestamp)s\t%(upload_date)s"]
    if st.cookies_browser:
        cmd += ["--cookies-from-browser", st.cookies_browser]
    try:
        p = subprocess.run(cmd + [st.source], capture_output=True, timeout=90, creationflags=NO_WINDOW,
                           env=dict(os.environ, PYTHONIOENCODING="utf-8"))
        line = p.stdout.decode("utf-8", "replace").strip().splitlines()
        if p.returncode == 0 and line:
            ch, title, vid, cid, ts, ud = [("" if x.strip() in ("NA", "None") else x.strip())
                                           for x in (line[0].split("\t") + [""] * 6)[:6]]
            return {"channel": ch, "title": title, "vid": vid, "channel_id": cid,
                    "published": published_ts(ts, ud), "upload_date": ud}
    except Exception as e:
        if job:
            job.say(f"讀取影片標題失敗（{e}），改用影片 ID 當資料夾名稱")
    return {}


# claude-real-video 產生的英文檔名 → 資料夾裡實際使用的中文檔名
FN = {
    "result.json": "分析結果.json", "meta.json": "影片資訊.json",
    "frames.json": "關鍵畫面.json", "frames": "關鍵畫面", "frame_captions.json": "畫面描述.json",
    "transcript.json": "逐字稿.json", "transcript.txt": "逐字稿.txt",
    "MANIFEST.txt": "拆解清單.txt", "crv_params.json": "拆解參數.json",
    "SUMMARY.md": "總結.md", "NOTES.md": "分段筆記.md",
}
VIDEO_EXT = {".mp4", ".mkv", ".webm", ".mov", ".m4a", ".mp3", ".part", ".ytdl", ".wav", ".flv", ".avi"}
SUB_EXT = (".vtt", ".srt", ".ass")
AUDIO_EXT = {".mp3", ".m4a", ".wav", ".aac", ".ogg", ".opus", ".flac"}


def direct_audio(st: "Settings") -> bool:
    """來源本身就是音檔（Podcast、上傳的 mp3 等）"""
    if st.meta.get("kind") == "podcast":
        return True
    path = st.source.split("?")[0] if re.match(r"https?://", st.source) else st.source
    return Path(path).suffix.lower() in AUDIO_EXT


def is_audio(st: "Settings") -> bool:
    """當成純音檔處理（沒有畫面，要先包成影片才能給 crv）：音檔本身，或設定成「只抓聲音」的網址影片"""
    return direct_audio(st) or bool(st.audio_only and re.match(r"https?://", st.source))


def fp(d: Path, en: str) -> Path:
    """取得資料夾裡某個檔案的路徑（中文檔名）"""
    return d / FN[en]


def localize_files(d: Path) -> None:
    """把英文檔名改成中文（已有中文版就覆蓋），字幕 source.xx.vtt → 字幕.xx.vtt"""
    for en, zh in FN.items():
        a, b = d / en, d / zh
        if not a.exists():
            continue
        if b.exists():
            shutil.rmtree(b) if b.is_dir() else b.unlink()
        a.rename(b)
    for f in d.glob("source.*"):
        if f.suffix.lower() in SUB_EXT:
            dst = d / ("字幕" + f.name[len("source"):])
            dst.unlink(missing_ok=True)
            f.rename(dst)


def delete_video_files(d: Path) -> int:
    """分析完成後刪掉下載 / 複製來的影片檔，回傳釋放的 MB"""
    freed = 0
    for f in d.iterdir():
        if f.is_file() and (f.suffix.lower() in VIDEO_EXT or f.name.startswith("source."))                 and f.suffix.lower() not in SUB_EXT:
            freed += f.stat().st_size
            f.unlink(missing_ok=True)
    return freed // 1048576


LOCAL_DIR = "本機影片"   # 電腦上傳的影片放這個母資料夾
OTHER_DIR = "其他"       # 讀不到頻道名稱的網址影片


def vid_of(d: Path) -> str:
    """影片 ID = 相對於 output 的路徑，例如「頻道名稱/影片標題」"""
    return d.relative_to(OUTPUT).as_posix()


def video_dirs() -> list[Path]:
    """output 底下所有影片資料夾（頻道母資料夾內一層，也相容舊的單層資料夾）"""
    found = []
    if not OUTPUT.exists():
        return found
    marks = ("result.json", "meta.json", "frames.json", FN["result.json"], FN["meta.json"], FN["frames.json"])
    for d in OUTPUT.iterdir():
        if not d.is_dir():
            continue
        if any((d / m).exists() for m in marks):
            found.append(d)
            continue
        for c in d.iterdir():
            if c.is_dir() and any((c / m).exists() for m in marks):
                found.append(c)
    return found


TEMP_AUDIO = re.compile(r"(audio|ra)_[0-9a-f]{10}([_.].*)?")   # prepare_audio、recover_audio 產生的檔名（audio_／ra_＋工作 id）
TEMP_MEDIA = {".mp4", ".webm", ".mkv", ".m4a", ".mp3", ".wav", ".part", ".ytdl"}


def clean_leftovers() -> tuple[int, int]:
    """刪掉分析到一半被中斷而留下的暫存影音檔，回傳（個數, bytes）。只能在還沒開始跑佇列時呼叫。
    只刪：uploads 裡程式自己命名的音檔、output 影片資料夾裡的 source*.影音檔 和 audio.wav。使用者上傳的檔案不碰。"""
    up = HERE / "uploads"
    found = [f for f in up.iterdir() if TEMP_AUDIO.fullmatch(f.name)] if up.exists() else []
    for d in video_dirs():
        found += [f for f in d.iterdir() if f.name == "audio.wav" or (f.name.startswith("source.") and f.suffix.lower() in TEMP_MEDIA)]
    n = size = 0
    for f in found:
        try:
            if f.is_dir():   # ra_<id>_out：補抓聲音時的暫存輸出
                shutil.rmtree(f)
            else:
                b = f.stat().st_size
                f.unlink()
                size += b
            n += 1
        except OSError:
            pass   # 還被其他程式開著：下次啟動再清
    return n, size


def video_dir(vid: str) -> Path | None:
    """把網頁傳來的影片 ID 轉回資料夾，並確認不會跑出 output 之外"""
    d = (OUTPUT / vid).resolve()
    root = OUTPUT.resolve()
    if d.is_dir() and root in d.parents and len(d.relative_to(root).parts) <= 2:
        return d
    return None


def find_video_dir(key: str) -> Path | None:
    """找出同一支影片已存在的輸出資料夾（新式靠 meta.json 的 key，舊式名稱就是 key 本身）"""
    for d in video_dirs():
        mf = fp(d, "meta.json")
        if mf.exists():
            try:
                if read_json(mf).get("key") == key:
                    return d
            except Exception:
                pass
        elif d.name == key:
            return d
    return None


def _cleanup_parent(d: Path) -> None:
    p = d.parent
    if p != OUTPUT and p.parent == OUTPUT and p.is_dir() and not any(p.iterdir()):
        p.rmdir()


def resolve_out_dir(st: "Settings", job: "Job | None" = None) -> tuple[Path, dict]:
    key = st.meta.get("key") or slug_for(st.display_name or st.source)
    is_url = bool(re.match(r"https?://", st.source))
    meta = dict(st.meta) if st.meta else (fetch_meta(st, job) if is_url else {})
    old = find_video_dir(key)
    if is_url and not meta and old:  # 讀不到標題就沿用原本的資料夾
        mf = fp(old, "meta.json")
        info = read_json(mf) if mf.exists() else {"key": key}
        return old, info
    if meta:
        ch = safe_name(meta.get("channel", ""), 40) or OTHER_DIR
        title = safe_name(meta.get("title", ""), 80) or key
        name = "_".join(x for x in (safe_name(meta.get("channel", ""), 40), title) if x)
    elif is_url:
        ch, title, name = OTHER_DIR, key, ""
    else:
        ch, title, name = LOCAL_DIR, key, ""
    target = OUTPUT / ch / title
    if target.exists() and target != old:
        target = OUTPUT / ch / f"{title}_{key}"  # 不同影片剛好同名
    if old and old != target:
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            old.rename(target)
            _cleanup_parent(old)
        except OSError:
            target = old  # 檔案被占用就沿用舊位置
    target.mkdir(parents=True, exist_ok=True)
    info = {"key": key, "url": st.source if is_url else "",
            "channel": meta.get("channel", ""), "title": meta.get("title", ""), "name": name,
            "channel_id": meta.get("channel_id", ""), "published": meta.get("published", 0),
            "upload_date": meta.get("upload_date", "")}
    for k in ("kind", "page", "thumb"):  # Podcast：集數網頁、封面圖
        if meta.get(k):
            info[k] = meta[k]
    write_atomic(fp(target, "meta.json"), json.dumps(info, ensure_ascii=False))
    return target, info


class Cancelled(Exception):
    pass


class Unfinished(RuntimeError):
    """本地模型的回答寫到長度上限還沒寫完，重做一次也一樣：寫到一半的內容不採用"""


# ------------------------------------------------------------------ settings
@dataclass
class Settings:
    source: str = ""
    display_name: str = ""
    label: str = ""                 # 佇列顯示用的名稱（追蹤頻道帶入影片標題）
    backfill: bool = False          # 補分析舊集數：排在新集數後面，完成時不觸發報告重寫／推送
    priority: bool = False          # 每天的新集數、近兩天的日報：自動插到佇列最前面（新的之間依加入先後）
    audio_only: bool = False        # 網址影片只抓聲音（談話節目）：不下載畫面、不抽幀、不描述畫面，快很多
    attempt: int = 0                # 失敗後自動重試的次數（最多重試一次）
    meta: dict = field(default_factory=dict)  # 來源已知的資訊（Podcast：節目、集數標題、發布時間、key…），有就不用 yt-dlp 讀
    lang: str = "auto"              # Whisper 語言：auto / zh / en / ja / ...
    whisper: str = "turbo"          # tiny / base / small / medium / turbo / large
    start: str = ""
    end: str = ""
    cookies_browser: str = ""       # chrome / edge / firefox
    backend: str = "ollama"         # ollama / claude / codex
    model: str = "qwen3:14b"        # ollama 模型名；claude: sonnet/opus/haiku；codex: 留空=預設
    effort: str = "normal"          # fast / normal / deep
    vision_model: str = ""          # 空 = 不分析畫面
    vision_frames: int = 24
    translate: bool = True          # 影片語言和輸出語言不同時，翻譯逐字稿
    redo: bool = False
    out_lang: str = ""              # 輸出語言（zh／en），每次開始分析時照「設定 → 系統」填入
    relevance_ok: bool = False      # 已確認跟分類主題有關（使用者按「仍要分析」或標題含保留關鍵字），不再做無關過濾


# ------------------------------------------------------------------ ollama
# 本地模型一次回答的長度上限（token）。正常的回答 99.9% 在 7,500 以內；沒有上限的話，模型偶爾會一直重複同樣的話，
# 寫滿 30 分鐘才被中斷，這段時間顯示卡都被佔住。寫到上限（約 2 分半）還沒寫完就當作沒完成：馬上重做一次，再不行就算失敗。
MAX_ANSWER = 10000
MAX_CAPTION = 800      # 一張畫面的描述（正常不到 300 字）


OLLAMA_LOCK = threading.Lock()
_OLLAMA_TRY = [0.0]      # 上次由 TACO 啟動 Ollama 的時間
_OLLAMA_DOWN = [0.0]     # 從什麼時候發現它沒開（0＝開著）


def ollama_up() -> bool:
    try:
        with urllib.request.urlopen(OLLAMA_HOST + "/api/version", timeout=5) as r:
            up = r.status == 200
    except Exception:
        up = False
    _OLLAMA_DOWN[0] = 0.0 if up else _OLLAMA_DOWN[0] or time.time()
    return up


def ollama_yield() -> float:
    """還要讓另一個程式優先啟動 Ollama 幾秒；沒有設定、或那個程式沒開著，就是 0（由 TACO 啟動）"""
    c = config.personal("ollama")
    left = _OLLAMA_DOWN[0] + c["yield_seconds"] - time.time() if _OLLAMA_DOWN[0] else 0
    if not c["yield_port"] or left <= 0:
        return 0
    try:
        socket.create_connection(("127.0.0.1", c["yield_port"]), timeout=2).close()
        return left
    except OSError:
        return 0


def ollama_guard(log=print) -> None:
    """設定有開時，每分鐘看一次 Ollama 有沒有開著；開著就不管它"""
    while True:
        try:
            if config.personal("ollama")["watch"] and ollama_exe() and not ollama_up():
                if ollama_start():
                    log("ollama: 沒有在執行，由 TACO 啟動")
                elif ollama_yield():
                    log("ollama: 沒有在執行，先讓優先的程式啟動")
        except Exception as e:
            log(f"ollama guard error: {e}")
        time.sleep(60)


def ollama_exe() -> str:
    """這台電腦的 ollama.exe；Ollama 設在別台電腦、或沒有安裝就回傳空字串"""
    if not re.match(r"https?://(127\.0\.0\.1|localhost)(:|/|$)", OLLAMA_HOST):
        return ""
    p = Path(os.environ.get("LOCALAPPDATA", "")) / "Programs" / "Ollama" / "ollama.exe"
    return str(p) if p.exists() else shutil.which("ollama") or ""


def ollama_start() -> bool:
    """Ollama 沒在執行時，不開視窗把它啟動（重開機後不會自己起來）。已經在跑、或一分鐘內才啟動過就不動"""
    with OLLAMA_LOCK:
        exe = ollama_exe()
        if not exe or time.time() - _OLLAMA_TRY[0] < 60 or ollama_up() or ollama_yield():
            return False
        _OLLAMA_TRY[0] = time.time()
        subprocess.Popen([exe, "serve"], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         creationflags=NO_WINDOW, close_fds=True)
        return True


def ollama_wait(job: "Job | None" = None) -> None:
    """等 Ollama 可以用。佇列工作會一直等（可以取消），不會記成失敗；使用者當場要的（問答等）啟動後最多等一分鐘"""
    t0, told, stage = time.time(), False, job.stage if job else ""
    while not ollama_up():
        if not ollama_exe() and "localhost" in OLLAMA_HOST.replace("127.0.0.1", "localhost"):
            raise RuntimeError("找不到 Ollama，請先安裝（執行「安裝TACO.bat」）")
        ollama_start()
        if job:
            job.check()
            if not told:
                told = True
                job.say("Ollama 沒有在執行：正在啟動，等它準備好再繼續", "等待 Ollama 啟動")
        if not (job and job.queued_work) and time.time() - t0 > 60 + config.personal("ollama")["yield_seconds"] * bool(config.personal("ollama")["yield_port"]):
            raise RuntimeError("Ollama 沒有回應，已嘗試啟動但沒有成功")
        time.sleep(2)
    if told:
        job.say("Ollama 已經可以使用，繼續", stage)


def ollama_answer(payload: dict, limit: int, job: "Job | None" = None, note=None) -> str:
    """問本地模型並拿回完整的回答；寫到長度上限還沒寫完就重做一次，還是不行就丟出 Unfinished"""
    for again in (False, True):
        if job:
            job.check()
        opts = {**payload["options"], "num_predict": limit}
        if again:   # 換個寫法，避開剛才那個一直重複的迴圈
            opts.update(temperature=0.6, repeat_penalty=1.1)
        res = ollama_call("/api/chat", {**payload, "options": opts}, job=job)
        if res.get("done_reason") != "length":
            return strip_think(res["message"]["content"])
        if note and not again:
            note("AI 的回答寫到長度上限還沒寫完（多半是一直重複同樣的話），重做一次")
    raise Unfinished(f"AI 的回答寫到長度上限（{limit:,}）還沒寫完，重做一次也一樣")


def ollama_call(path: str, payload: dict, timeout: int = 1800, job: "Job | None" = None) -> dict:
    """呼叫 Ollama；沒在執行就啟動並等它。回答到一半斷線（Ollama 被關掉或重開）最多重做 2 次"""
    broken = 0
    while True:
        try:
            return _post(path, payload, timeout)
        except urllib.error.HTTPError:
            raise
        except OSError as e:       # URLError、ConnectionResetError、RemoteDisconnected 都算
            why = getattr(e, "reason", e)
            if not isinstance(why, ConnectionError):
                raise
            if not isinstance(why, ConnectionRefusedError):
                broken += 1
                if broken > 2:
                    raise
        ollama_wait(job)


def _post(path: str, payload: dict, timeout: int = 1800) -> dict:
    req = urllib.request.Request(OLLAMA_HOST + path, data=json.dumps(payload).encode(),
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def ollama_models() -> list[dict]:
    if ollama_start():       # 剛開機、Ollama 還沒起來：打開網頁時也順便啟動，稍等一下
        for _ in range(12):
            if ollama_up():
                break
            time.sleep(0.5)
    try:
        with urllib.request.urlopen(OLLAMA_HOST + "/api/tags", timeout=5) as r:
            data = json.loads(r.read())["models"]
    except Exception:
        return []
    out = []
    for m in data:
        name = m["name"]
        fam = " ".join(m.get("details", {}).get("families") or [])
        vision = any(k in name.lower() for k in ("vl", "llava", "vision", "gemma3", "minicpm-v")) \
            or "clip" in fam
        embed = "bge" in name or "embed" in name
        out.append({"name": name, "size_gb": round(m.get("size", 0) / 1e9, 1),
                    "vision": vision, "embed": embed})
    return out


def ollama_unload(model: str) -> None:
    try:
        _post("/api/generate", {"model": model, "keep_alive": 0}, timeout=30)
    except Exception:
        pass


def ollama_loaded() -> list[str]:
    try:
        with urllib.request.urlopen(OLLAMA_HOST + "/api/ps", timeout=5) as r:
            return [m["name"] for m in json.loads(r.read()).get("models", [])]
    except Exception:
        return []


def strip_think(text: str) -> str:
    return re.sub(r"<think>.*?</think>", "", text, flags=re.S).strip()


# ---------------------------------------------------------------- LLM 後端
class LLM:
    """統一介面：chat(system, user) -> str。"""

    def __init__(self, st: Settings, job: "Job"):
        self.st, self.job = st, job

    def chat(self, system: str, user: str, num_ctx: int = 16384) -> str:
        self.job.check()
        b = self.st.backend
        if b == "ollama":
            return self._ollama(system, user, num_ctx)
        if b == "claude":
            return self._claude(system, user)
        if b == "codex":
            return self._codex(system, user)
        raise ValueError(f"未知的後端 {b}")

    def _ollama(self, system: str, user: str, num_ctx: int) -> str:
        payload = {
            "model": self.st.model,
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
            "stream": False, "think": self.st.effort == "deep", "keep_alive": KEEP_ALIVE,
            "options": {"num_ctx": num_ctx, "temperature": 0.3},
        }
        # 「深入」會先寫思考過程，也算在長度裡，所以放寬一倍
        limit = min(MAX_ANSWER * (2 if payload["think"] else 1), num_ctx)
        say = lambda msg: self.job.say("  " + msg)
        try:
            return ollama_answer(payload, limit, self.job, say)
        except urllib.error.HTTPError as e:
            body = e.read().decode("utf-8", "replace")
            if "think" in body.lower():
                payload.pop("think")
                return ollama_answer(payload, limit, self.job, say)
            else:
                raise RuntimeError(f"Ollama 錯誤 {e.code}: {body}") from e

    def _run_cli(self, cmd: list[str], prompt: str, outfile: Path | None = None) -> str:
        p = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE, cwd=tempfile.gettempdir(),
                             creationflags=NO_WINDOW)
        self.job.procs.append(p)
        try:
            out, err = p.communicate(prompt.encode("utf-8"), timeout=1800)
        finally:
            self.job.procs.remove(p)
        self.job.check()
        if p.returncode != 0:
            raise RuntimeError(f"{cmd[0]} 失敗：{err.decode('utf-8', 'replace')[-600:]}")
        if outfile and outfile.exists():
            return outfile.read_text(encoding="utf-8").strip()
        return out.decode("utf-8", "replace").strip()

    def _claude(self, system: str, user: str) -> str:
        exe = shutil.which("claude")
        if not exe:
            raise RuntimeError("找不到 claude 指令（Claude Code）")
        cmd = [exe, "-p", "--output-format", "text", "--no-session-persistence",
               "--tools", "", "--system-prompt", system]
        if self.st.model:
            cmd += ["--model", self.st.model]
        cmd += ["--effort", {"fast": "low", "deep": "high"}.get(self.st.effort, "medium")]
        return self._run_cli(cmd, user)

    def _codex(self, system: str, user: str) -> str:
        exe = shutil.which("codex")
        if not exe:
            raise RuntimeError("找不到 codex 指令（Codex CLI）")
        fd, tmp = tempfile.mkstemp(suffix=".txt")
        os.close(fd)
        out = Path(tmp)
        cmd = [exe, "exec", "--skip-git-repo-check", "--ephemeral", "-s", "read-only",
               "-o", str(out), "-c",
               f"model_reasoning_effort={ {'fast': 'low', 'deep': 'high'}.get(self.st.effort, 'medium') }"]
        if self.st.model:
            cmd += ["-m", self.st.model]
        cmd.append("-")
        try:
            return self._run_cli(cmd, f"{system}\n\n---\n\n{user}", out)
        finally:
            out.unlink(missing_ok=True)


# --------------------------------------------------------------------- job
@dataclass
class Job:
    id: str
    settings: Settings
    status: str = "queued"          # queued / running / done / error / cancelled
    stage: str = "排隊中"
    progress: float = 0.0
    log: list[str] = field(default_factory=list)
    video_id: str = ""
    title: str = ""
    error: str = ""
    created: float = field(default_factory=time.time)
    mentions_error: str = ""        # 總結已完成、但點名紀錄沒寫完的原因（app.py 會另外排一個只補點名的工作）
    procs: list = field(default_factory=list, repr=False)
    queued_work: bool = False       # 佇列裡的工作（問答、測試等使用者當場要的不用等閒置）
    cancel_flag: threading.Event = field(default_factory=threading.Event, repr=False)

    def say(self, msg: str, stage: str | None = None, progress: float | None = None) -> None:
        if stage:
            self.stage = stage
        if progress is not None:
            self.progress = max(0.0, min(1.0, progress))
        if msg:
            self.log.append(f"{time.strftime('%H:%M:%S')} {msg}")
            del self.log[:-300]

    def check(self, wait: bool = True) -> None:
        """取消了就停；佇列工作遇到有人在用電腦（設定有開）就在這裡等，閒置夠久再往下做"""
        if self.cancel_flag.is_set():
            raise Cancelled()
        while wait and self.queued_work and idle.BUSY.is_set():
            if self.cancel_flag.wait(1):
                raise Cancelled()

    def cancel(self) -> None:
        self.cancel_flag.set()
        for p in list(self.procs):
            kill_tree(p)

    def public(self) -> dict:
        return {"id": self.id, "settings": asdict(self.settings), "status": self.status,
                "stage": self.stage, "progress": self.progress, "video_id": self.video_id,
                "title": self.title, "error": self.error, "created": self.created, "log": self.log[-40:]}


@contextmanager
def job_guard(job: Job):
    """包住一個佇列工作：開始時標成進行中；取消、排除、出錯時設定狀態和訊息，不讓例外跑出去"""
    job.status = "running"
    try:
        yield
    except Cancelled:
        job.status = "cancelled"
        job.say("已取消", "已取消")
    except Exception as e:
        if type(e).__name__ == "Excluded":  # 跟分類主題無關：不分析
            job.status = "cancelled"
            job.error = f"已排除（跟交易市場無關）：{e}"
            job.say(job.error, "已排除")
        else:
            job.status = "error"
            job.error = str(e)
            job.say(f"錯誤：{e}", "發生錯誤")


def kill_tree(p: subprocess.Popen) -> None:
    if p.poll() is not None:
        return
    if os.name == "nt":
        subprocess.run(["taskkill", "/F", "/T", "/PID", str(p.pid)],
                       capture_output=True, creationflags=NO_WINDOW)
    else:
        p.kill()


# --------------------------------------------------------------- crv step
def find_crv() -> list[str]:
    py = HERE / ".venv" / "Scripts" / "python.exe"
    if py.exists():
        return [str(py), str(HERE / "tva_crv.py")]  # 包一層：把詞彙表當成 Whisper 的 hotwords
    exe = HERE / ".venv" / "Scripts" / "crv.exe"
    return [str(exe)] if exe.exists() else ["crv"]


def crv_env(st: "Settings") -> dict:
    """讓 crv 用本專案 .venv 裡最新的 yt-dlp / deno，而不是系統上舊版的 yt-dlp；中文時帶入詞彙表"""
    return dict(os.environ, HF_HUB_DISABLE_SYMLINKS_WARNING="1", PYTHONIOENCODING="utf-8", PYTHONUNBUFFERED="1",
                PATH=str(HERE / ".venv" / "Scripts") + os.pathsep + os.environ.get("PATH", ""),
                TVA_HOTWORDS=" ".join(load_glossary()["terms"]) if st.lang in ("zh", "auto", "") else "")


def download_audio(st: "Settings", out_tmpl: str, *extra: str) -> subprocess.CompletedProcess:
    """用 yt-dlp 只下載原始語言的音軌"""
    exe = HERE / ".venv" / "Scripts" / "yt-dlp.exe"
    ck = ["--cookies-from-browser", st.cookies_browser] if st.cookies_browser else []
    return subprocess.run([str(exe) if exe.exists() else "yt-dlp", *ck, "--no-playlist", "--no-warnings", *extra,
                           "-f", "ba[format_note*=original]/ba/b", "-o", out_tmpl, st.source],
                          capture_output=True, creationflags=NO_WINDOW, timeout=3600)


def wrap_black_video(src: str, vid: Path, audio_map: str) -> subprocess.CompletedProcess:
    """把音檔包成 1 fps 黑畫面的影片，拆解工具才能辨識語音"""
    return subprocess.run([shutil.which("ffmpeg") or "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
                           "-f", "lavfi", "-i", "color=c=black:s=320x180:r=1", "-i", src, "-map", "0:v", "-map", audio_map,
                           "-c:v", "libx264", "-preset", "ultrafast", "-tune", "stillimage", "-c:a", "aac", "-b:a", "96k",
                           "-shortest", str(vid)], capture_output=True, creationflags=NO_WINDOW)


def _watch_crv(job: Job, out: Path, done: threading.Event) -> None:
    """crv 在下載 / 辨識時幾乎不輸出訊息，這裡看輸出資料夾裡的檔案推估目前階段與進度。"""
    t0 = time.time()

    def fresh(p: Path) -> bool:  # 只算這次執行後產生的檔案
        try:
            return p.exists() and p.stat().st_mtime >= t0 - 2
        except OSError:
            return False

    while not done.wait(2):
        el = int(time.time() - t0)
        elapsed = f"已 {el // 60} 分 {el % 60:02d} 秒"
        parts = [f for f in out.glob("*") if f.suffix in (".part", ".ytdl") or ".part" in f.name or ".f" in f.suffix]
        if not fresh(out / "source.mp4"):
            mb = sum(f.stat().st_size for f in parts if f.exists()) / 1048576 if parts else 0
            stage, prog = (f"下載影片中（{mb:.0f} MB，{elapsed}）" if mb else f"準備下載 / 讀取影片（{elapsed}）"), 0.03 + min(0.07, mb / 2000)
        elif not fresh(out / "transcript.json"):
            stage, prog = f"語音辨識中（{elapsed}）", 0.12
        else:
            stage, prog = f"偵測場景、挑選關鍵畫面（{elapsed}）", 0.25
        job.say("", stage, max(job.progress, prog))


def run_crv(job: Job, out: Path) -> None:
    st = job.settings
    params = {"source": st.source, "lang": st.lang, "whisper": st.whisper,
              "start": st.start, "end": st.end}
    localize_files(out)  # 舊資料夾可能還是英文檔名
    pfile = fp(out, "crv_params.json")
    if fp(out, "frames.json").exists() and not st.redo and pfile.exists() \
            and read_json(pfile) == params:
        job.say("沿用之前的拆解結果（相同來源與辨識設定）", "拆解影片", 0.35)
        return
    audio = is_audio(st)
    tmp_files: list[Path] = []
    src = st.source
    if audio:
        src = prepare_audio(job, tmp_files)
    cmd = find_crv() + [src, "-o", str(out), "--whisper-model", st.whisper, "--lang", st.lang]
    if out.exists() and any(out.iterdir()):
        cmd.append("--overwrite")
    if audio:
        cmd += ["--fps-floor", "36000", "--max-frames", "3"]  # 畫面是全黑的，不用抽幀
    elif st.cookies_browser:
        cmd += ["--cookies-from-browser", st.cookies_browser]
    if st.start:
        cmd += ["--from", st.start]
    if st.end:
        cmd += ["--to", st.end]
    job.say("開始下載 / 抽幀 / 語音辨識（第一次使用某個辨識模型會先下載它）", "拆解影片", 0.03)
    if re.match(r"https?://", src):
        # 抽幀只用 640px 寬，不必下載 1080p/4K 原檔
        cmd += ["--yt-dlp-arg=-S", "--yt-dlp-arg=res:720"]
    job.check()
    p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, env=crv_env(st),
                         creationflags=NO_WINDOW)
    idle.adopt(p)
    job.procs.append(p)
    done_flag = threading.Event()
    threading.Thread(target=_watch_crv, args=(job, out, done_flag), daemon=True).start()
    try:
        for raw in p.stdout:
            line = raw.decode("utf-8", "replace").rstrip()
            if not line or "warn" in line.lower() or "leoaido" in line or "pro:" in line \
                    or "Pro labels" in line or "symlink" in line.lower():
                continue
            job.say(line[:300], progress=min(0.33, job.progress + 0.004))
        p.wait()
    finally:
        done_flag.set()
        job.procs.remove(p)
        for f in tmp_files:
            f.unlink(missing_ok=True)
    job.check()
    if p.returncode != 0 or not (out / "frames.json").exists():
        raise RuntimeError(f"影片拆解失敗（claude-real-video exit {p.returncode}），詳見上方紀錄")
    localize_files(out)
    pfile.write_text(json.dumps(params, ensure_ascii=False), encoding="utf-8")
    job.say("拆解完成", progress=0.35)


def recover_audio(job: Job, out: Path) -> bool:
    """網址影片拆解後沒有聲音（下載到只有畫面的格式）：另外只下載音軌，用 Whisper 補做逐字稿"""
    st = job.settings
    tmpdir = HERE / "uploads"
    tmpdir.mkdir(exist_ok=True)
    base = tmpdir / f"ra_{job.id}"
    tmp_files: list[Path] = []
    job.say("拆解結果沒有聲音：改成只下載音軌，重新做語音辨識", "補抓聲音", 0.34)
    p = download_audio(st, str(base) + ".%(ext)s")
    got = list(tmpdir.glob(base.name + ".*"))
    tmp_files += got
    tmp = tmpdir / f"ra_{job.id}_out"
    try:
        if p.returncode != 0 or not got:
            job.say("只下載音軌也失敗：" + p.stderr.decode("utf-8", "replace")[-200:])
            return False
        vid = base.with_name(base.name + "_v.mp4")
        tmp_files.append(vid)
        q = wrap_black_video(str(got[0]), vid, "1:a:0")
        if q.returncode != 0 or not vid.exists():
            job.say("下載到的檔案也沒有聲音")
            return False
        cmd = find_crv() + [str(vid), "-o", str(tmp), "--whisper-model", st.whisper, "--lang", st.lang,
                            "--fps-floor", "36000", "--max-frames", "3", "--overwrite"]
        job.check()
        r = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=crv_env(st), creationflags=NO_WINDOW)
        idle.adopt(r)
        job.procs.append(r)
        try:
            r.wait()
        finally:
            job.procs.remove(r)
        job.check()
        localize_files(tmp)
        tj = fp(tmp, "transcript.json")
        if r.returncode != 0 or not tj.exists() or not read_json(tj).get("segments"):
            job.say("補做語音辨識失敗")
            return False
        shutil.copy2(tj, fp(out, "transcript.json"))
        mf = fp(out, "MANIFEST.txt")
        if mf.exists():  # 讓逐字稿來源顯示成 Whisper
            mf.write_text(mf.read_text(encoding="utf-8").replace(
                "transcript: (none — this video has no subtitles and no audio track)", "transcript: whisper (另外下載音軌)"), encoding="utf-8")
        job.say("已另外下載音軌並補做逐字稿")
        return True
    finally:
        for f in tmp_files:
            f.unlink(missing_ok=True)
        shutil.rmtree(tmp, ignore_errors=True)


def prepare_audio(job: Job, tmp_files: list[Path]) -> str:
    """純音檔 → 下載（網址）→ 用 ffmpeg 包成 1 fps 黑畫面的影片，crv 才能辨識語音"""
    st = job.settings
    tmpdir = HERE / "uploads"
    tmpdir.mkdir(exist_ok=True)
    base = tmpdir / f"audio_{job.id}"
    src = st.source
    if re.match(r"https?://", src) and not direct_audio(st):
        # 只抓聲音的網址影片（YouTube 談話節目）：用 yt-dlp 只下載原始語言的音軌
        job.say("只下載聲音（這個頻道設定成不分析畫面）", "下載聲音", 0.04)
        p = download_audio(st, str(base) + "_a.%(ext)s", "--encoding", "utf-8")
        got = list(tmpdir.glob(base.name + "_a.*"))
        tmp_files.extend(got)
        if p.returncode != 0 or not got:
            raise RuntimeError("只下載聲音失敗：" + p.stderr.decode("utf-8", "replace")[-300:])
        job.say(f"聲音下載完成（{got[0].stat().st_size / 1048576:.0f} MB）")
        src = str(got[0])
    elif re.match(r"https?://", src):
        ext = Path(src.split("?")[0]).suffix.lower()
        dl = base.with_suffix(ext if ext in AUDIO_EXT else ".mp3")
        tmp_files.append(dl)
        req = urllib.request.Request(src, headers={"User-Agent": "Mozilla/5.0"})
        t0, got = time.time(), 0
        with urllib.request.urlopen(req, timeout=60) as r, dl.open("wb") as f:
            total = int(r.headers.get("Content-Length") or 0)
            while True:
                job.check(wait=False)       # 下載不會卡，中途停太久連線反而會斷
                chunk = r.read(1 << 20)
                if not chunk:
                    break
                f.write(chunk)
                got += len(chunk)
                pct = f"／{total / 1048576:.0f}" if total > 1 << 20 else ""
                job.say("", f"下載音檔中（{got / 1048576:.0f}{pct} MB，已 {int(time.time() - t0)} 秒）",
                        0.03 + (0.06 * got / total if total > 1 << 20 else 0))
        job.say(f"音檔下載完成（{got / 1048576:.0f} MB）")
        src = str(dl)
    vid = base.with_suffix(".mp4")
    tmp_files.append(vid)
    job.say("把音檔包成影片格式（沒有畫面，只為了讓拆解工具辨識語音）", "準備音檔", 0.09)
    p = wrap_black_video(src, vid, "1:a")
    if p.returncode != 0 or not vid.exists():
        raise RuntimeError("音檔轉換失敗：" + p.stderr.decode("utf-8", "replace")[-300:])
    return str(vid)


def load_crv(out: Path) -> tuple[list[dict], list[dict], str, str]:
    segs = []
    tj = fp(out, "transcript.json")
    if tj.exists():
        segs = read_json(tj).get("segments", [])
    frames = read_json(fp(out, "frames.json"))["frames"]
    source, tsrc = "", ""
    mf = fp(out, "MANIFEST.txt")
    if mf.exists():
        for ln in mf.read_text(encoding="utf-8").splitlines()[:8]:
            if ln.startswith("source:"):
                source = ln.split(":", 1)[1].strip()
            if ln.startswith("transcript:"):
                tsrc = "影片字幕" if "subtitle" in ln else ("Whisper 語音辨識" if "whisper" in ln else ln)
    return segs, frames, source, tsrc


# ------------------------------------------------------------- language
_EN_WORDS = re.compile(r"\b(?:the|and|of|to|is|that|in|it|you|for|this|we|are|have)\b", re.I)
_SIMP = set("们这说时来对会过还发经么没样从现进动为门问间个国们着点长东车开关给让认识应该")


def detect_lang(segs: list[dict]) -> str:
    text = "".join(s["text"] for s in segs)[:8000]
    if not text:
        return "none"
    cjk = sum(1 for c in text if "一" <= c <= "鿿")
    kana = sum(1 for c in text if "぀" <= c <= "ヿ")
    hangul = sum(1 for c in text if "가" <= c <= "힯")
    letters = sum(1 for c in text if c.isalpha())
    if kana > letters * 0.1:
        return "ja"
    if hangul > letters * 0.3:
        return "ko"
    if cjk > letters * 0.5:
        simp = sum(1 for c in text if c in _SIMP)
        return "zh-hans" if simp > cjk * 0.02 else "zh-hant"
    if len(_EN_WORDS.findall(text)) > len(text.split()) * 0.1:
        return "en"
    return "other"


def trad_transcript(out: Path, segs: list[dict]) -> None:
    """把簡體逐字稿直接改成繁體（記憶體裡的句子 + 逐字稿.txt / 逐字稿.json 檔案）"""
    for s in segs:
        s["text"] = to_trad(s["text"])
        s.pop("zh", None)
    for en in ("transcript.txt", "transcript.json"):
        f = fp(out, en)
        if f.exists():
            write_atomic(f, to_trad(f.read_text(encoding="utf-8")))


LANG_NAME = {"zh-hant": "繁體中文", "zh-hans": "簡體中文", "ja": "日文", "ko": "韓文",
             "en": "英文", "other": "外語", "none": "無語音"}

TRANSLATE_SYS = """你是專業影片字幕翻譯。把每一行翻成自然、通順的繁體中文（台灣用語）。
輸入每行格式為「編號|原文」，輸出必須維持完全相同的編號與行數，格式「編號|譯文」。
只輸出譯文行，不要任何說明。專有名詞可保留原文並在括號內附中文。"""


def translate_segments(job: Job, llm: LLM, segs: list[dict], p0: float, p1: float) -> None:
    batch = 40
    total = (len(segs) + batch - 1) // batch
    en = job.settings.out_lang == "en"
    system, key = lang.pick("TRANSLATE_SYS", TRANSLATE_SYS, job.settings.out_lang), "en" if en else "zh"
    for bi in range(total):
        part = segs[bi * batch:(bi + 1) * batch]
        job.say(f"翻譯逐字稿 {bi + 1}/{total}", "翻譯成英文" if en else "翻譯成繁體中文",
                p0 + (p1 - p0) * bi / max(total, 1))
        src = "\n".join(f"{bi * batch + i}|{s['text'].strip()}" for i, s in enumerate(part))
        try:
            res = llm.chat(system, src)
        except (Cancelled, Unfinished):
            raise
        except Exception as e:
            job.say(f"  此段翻譯失敗：{e}")
            continue
        for ln in res.splitlines():
            m = re.match(r"\s*(\d+)\s*[|｜]\s*(.*)", ln)
            if m:
                idx = int(m.group(1))
                if 0 <= idx < len(segs):
                    segs[idx][key] = m.group(2).strip() if en else to_trad(m.group(2).strip(), phrases=False)


# ------------------------------------------------------------ vision
VISION_SYS = ("你是影片畫面分析助手。用繁體中文、1~2 句話客觀描述畫面：場景、人物動作、"
              "畫面上可讀到的文字或圖表重點。不要猜測，不要加開場白。")


def describe_frames(job: Job, out: Path, frames: list[dict], segs: list[dict],
                    p0: float, p1: float) -> list[dict]:
    st = job.settings
    model, n = st.vision_model, st.vision_frames
    cache_f = fp(out, "frame_captions.json")
    cached = {}
    if cache_f.exists():
        data = read_json(cache_f)
        if data.get("model") == model and data.get("lang", "zh") == (st.out_lang or "zh"):
            cached = {c["file"]: c for c in data["captions"]}
    if not frames or n <= 0:
        return []
    step = len(frames) / min(n, len(frames))
    picked = [frames[int(i * step)] for i in range(min(n, len(frames)))]
    caps = []
    for i, f in enumerate(picked):
        job.check()
        t = f["timestamp_sec"]
        job.say("", f"分析畫面 {i + 1}/{len(picked)}", p0 + (p1 - p0) * i / len(picked))
        if f["file"] in cached:
            caps.append(cached[f["file"]])
            continue
        near = " ".join(s["text"] for s in segs if s["start"] - 3 <= t <= s["end"] + 3)[:200]
        img = base64.b64encode((fp(out, "frames") / f["file"]).read_bytes()).decode()
        prompt = ("Describe this video frame in English." + (f' (Narration at this moment: "{near}")' if near else "") if st.out_lang == "en"
                  else "描述這張影片畫面。" + (f"（此刻旁白：「{near}」）" if near else ""))
        try:
            text = ollama_answer({
                "model": model, "stream": False, "keep_alive": KEEP_ALIVE,
                "messages": [{"role": "system", "content": lang.pick("VISION_SYS", VISION_SYS, st.out_lang)},
                             {"role": "user", "content": prompt, "images": [img]}],
                "options": {"num_ctx": 4096, "temperature": 0.2}}, MAX_CAPTION, job)
            text = to_trad(text.replace("\n", " "), phrases=False)
        except Cancelled:
            raise
        except Exception as e:   # 一張畫面描述不出來：略過那一張，不影響整支影片
            text = f"(無法描述：{e})"
        caps.append({"file": f["file"], "t": t, "caption": text})
        cache_f.write_text(json.dumps({"model": model, "lang": st.out_lang or "zh", "captions": caps}, ensure_ascii=False,
                                      indent=1), encoding="utf-8")
    job.say(f"已描述 {len(caps)} 張畫面")
    ollama_unload(model)
    return caps


# ----------------------------------------------------------- summary
MAP_SYS = """你是專業的影片筆記整理員。你會收到影片某一段的逐字稿（含時間碼，可能有語音辨識錯字，可能附中文翻譯）以及畫面描述。
請用繁體中文整理這一段的筆記：
- 依內容自然分成 1~4 個小節，每個小節格式：
  ### [起始時間] 小節標題
  - 重點（具體、保留數字、名稱、步驟、例子）
- 依上下文修正明顯的辨識錯字，但不要編造逐字稿沒有的資訊。
只輸出筆記本身，不要開場白或結語。"""

REDUCE_SYS = """你是專業的影片內容編輯。你會收到一部影片各段落的筆記（已按時間排序）。
請用繁體中文（台灣用語）、Markdown 輸出完整的影片總結，必須完全照下面的標題結構：

# （為影片取一個貼切的標題）

## 一句話總結
（一句話說清楚這支影片在講什麼）

## 重點摘要
- （5~10 點最重要的觀點或資訊，每點一行，具體不空泛）

## 章節時間軸
- [mm:ss] 章節名稱 — 一句說明
（依主題合併成 4~15 個章節，短片可以更少；涵蓋整部影片，時間沿用筆記中的時間）

## 詳細內容
（依章節用 ### [mm:ss] 章節名稱 展開，保留關鍵數字、步驟、例子、引述）

## 結論
（觀眾看完可以帶走的結論或可直接採用的做法）

規則：只根據筆記內容，不要捏造；不要輸出上述以外的段落。"""


MERGE_SYS = """下面是一部影片過於細碎的章節清單。請依主題把相鄰章節合併成 6~12 個大章節，用繁體中文輸出。
每行格式：- [mm:ss] 章節名稱 — 一句說明
時間用該大章節第一個小章節的時間。只輸出清單，不要其他文字。"""


# 股票分類：只能根據該集逐字稿（加在 MAP／REDUCE 的系統提示後面）
STRICT_RULES = """

【嚴格規則：本集發布日期 {date}】
- 只能根據這一集的逐字稿內容。不要加入逐字稿以外的事實、背景知識或你自己知道的資訊，也不要寫 {date} 之後才發生的事。
- 逐字稿用「明年」「下週」「月底」等相對時間時，照樣寫相對時間，不要自己換算成具體日期。
- 每一個數字（漲跌幅、營收、價位、指數點位、EPS、目標價…）都必須是逐字稿裡講者說出的數字；逐字稿裡沒有的數字一律不要寫，也不要自己計算或推估。
- 提到公司時一律寫公司名稱（可以在後面括號加代號），不可以只寫代號或用數字代替公司名稱。
- 每一條重點的結尾都要用 [mm:ss] 標出它在逐字稿中的時間，讓讀者能對回原文。"""

REDO_SYS = """上一版總結沒有通過檢查，問題如下：
{problems}
請重新輸出完整總結（同樣的標題結構），修正方式：
- 有問題的日期：逐字稿沒講過、又晚於本集日期 {date} 的日期一律刪掉；講者用相對時間就寫相對時間。
- 對不回逐字稿的數字：把含有這些數字的敘述刪掉或改成不含數字的說法，不可以換成別的數字。
- 缺少 [mm:ss] 的重點要補上時間。"""


def build_chunks(segs: list[dict], caps: list[dict], chunk_chars: int) -> list[str]:
    events = []
    for s in segs:
        line = f"[{fmt_ts(s['start'])}] {s['text'].strip()}"
        if s.get("zh"):
            line += f"（中譯：{s['zh']}）"
        elif s.get("en"):
            line += f" (translation: {s['en']})"
        events.append((s["start"], line))
    events += [(c["t"], f"[{fmt_ts(c['t'])}] （畫面：{c['caption']}）") for c in caps]
    events.sort(key=lambda e: e[0])
    chunks, cur, size = [], [], 0
    for _, line in events:
        if size + len(line) > chunk_chars and cur:
            chunks.append("\n".join(cur))
            cur, size = [], 0
        cur.append(line)
        size += len(line) + 1
    if cur:
        chunks.append("\n".join(cur))
    return chunks


def parse_summary(md: str) -> dict:
    md = to_trad(md.strip(), phrases=False)
    md = re.sub(r"^```(?:markdown)?\s*|\s*```$", "", md)
    title = ""
    m = re.search(r"^#\s+(.+)$", md, flags=re.M)
    if m:
        title = m.group(1).strip()
    sections: dict[str, str] = {}
    for part in re.split(r"^##\s+", md, flags=re.M)[1:]:
        head, _, body = part.partition("\n")
        sections[head.strip()] = body.strip()

    def get(*keys: str) -> str:
        for k in keys:
            for h, b in sections.items():
                if k in h.lower():
                    return b
        return ""

    bullets = lambda b: [re.sub(r"^(?:[-*•]\s*|\d{1,2}[.)、]\s+|\d{1,2}[)、]\s*)+", "", ln.strip()).strip()
                         for ln in b.splitlines() if ln.strip() and not ln.strip().startswith("(")]
    chapters = []
    for ln in get("章節", "時間軸", "chapter").splitlines():
        m = re.search(r"\[?(\d{1,2}:\d{2}(?::\d{2})?)\]?\s*[\-–—:：]?\s*(.+)", ln)
        if m:
            parts = re.split(r"\s+[—–-]{1,2}\s+", m.group(2), maxsplit=1)
            name, desc = parts[0], (parts[1] if len(parts) > 1 else "")
            chapters.append({"t": m.group(1), "sec": parse_ts(m.group(1)),
                             "title": name.strip(" *`"), "desc": desc.strip()})
    return {
        "title": title,
        "one_liner": get("一句話", "one-sentence").strip(),
        "key_points": [b for b in bullets(get("重點", "key point")) if b],
        "chapters": chapters,
        "details_md": get("詳細", "detail"),
        "conclusion_md": get("結論", "行動", "conclusion"),
        "markdown": md,
    }


def summarize(job: Job, llm: LLM, segs: list[dict], caps: list[dict], meta: str, out: Path,
              p0: float, p1: float, strict_date: str = "") -> tuple[str, dict]:
    o = job.settings.out_lang
    en = o == "en"
    map_sys, reduce_sys = lang.pick("MAP_SYS", MAP_SYS, o), lang.pick("REDUCE_SYS", REDUCE_SYS, o)
    if strict_date:
        rules = lang.pick("STRICT_RULES", STRICT_RULES, o).format(date=strict_date)
        map_sys += rules.replace("每一條重點", "每一條筆記").replace("every key point", "every note")
        reduce_sys += rules
    chunk_chars = 6000 if job.settings.backend == "ollama" else 20000
    chunks = build_chunks(segs, caps, chunk_chars)
    if not chunks:
        raise RuntimeError("沒有逐字稿也沒有畫面描述，無法總結（沒有語音的影片請開啟畫面分析）")
    notes = []
    for i, ch in enumerate(chunks):
        job.say(f"整理第 {i + 1}/{len(chunks)} 段筆記", f"分段筆記 {i + 1}/{len(chunks)}",
                p0 + (p1 - p0) * 0.8 * i / len(chunks))
        notes.append(apply_fixes(to_trad(llm.chat(map_sys, f"{meta}\n\n" + (f"Part {i + 1}/{len(chunks)}:" if en else f"第 {i + 1}/{len(chunks)} 段：") + f"\n{ch}"), phrases=False))[0])
    notes_md = "\n\n".join(notes)
    keep_old_text(out)
    write_atomic(fp(out, "NOTES.md"), notes_md)
    job.say("合併成最終總結", "產生總結", p0 + (p1 - p0) * 0.85)
    final = apply_fixes(llm.chat(reduce_sys, f"{meta}\n\n{'Notes on each part:' if en else '各段筆記：'}\n\n{notes_md}"))[0]
    grounding = None
    if strict_date:
        final, grounding = ground_check(job, llm, reduce_sys, meta, notes_md, final, segs, strict_date,
                                        p0 + (p1 - p0) * 0.88)
    summary = parse_summary(final)
    if grounding:
        summary["grounding"] = grounding
    if len(summary["chapters"]) > 15:
        job.say(f"章節太細（{len(summary['chapters'])} 個），合併中", "整理章節", p0 + (p1 - p0) * 0.95)
        listing = "\n".join(f"- [{c['t']}] {c['title']} — {c['desc']}" for c in summary["chapters"])
        merged = llm.chat(lang.pick("MERGE_SYS", MERGE_SYS, o), listing)
        chapters = parse_summary("## 章節時間軸\n" + merged)["chapters"]
        if 3 <= len(chapters) < len(summary["chapters"]):
            summary["chapters"] = chapters
            new_sec = "\n".join(f"- [{c['t']}] {c['title']} — {c['desc']}" for c in chapters)
            summary["markdown"] = re.sub(r"(^##\s*(?:章節|Chapters)[^\n]*\n)(.*?)(?=^##\s)", lambda m: m.group(1) + new_sec + "\n\n",
                                         summary["markdown"], count=1, flags=re.S | re.M)
    return notes_md, summary


def ground_check(job: Job, llm: LLM, reduce_sys: str, meta: str, notes_md: str, final: str,
                 segs: list[dict], ep_date: str, progress: float) -> tuple[str, dict]:
    """自我檢查：日期晚於本集日期（逐字稿沒講過）、數字對不回逐字稿、重點缺少時間 → 重做（最多 2 次），
    還是不行就把有問題的那幾行刪掉，並把檢查結果記在 summary["grounding"]"""
    import tva_ground as g
    transcript = "\n".join(f"{s.get('text', '')} {s.get('zh', '')} {s.get('en', '')}" for s in segs)
    codes = set(g.tw_stocks())
    duration = max([s["end"] for s in segs] + [0])
    en = job.settings.out_lang == "en"
    names = (lambda t: t) if en else g.codes_to_names   # 英文摘要不把代號換成中文公司名

    def problems(md: str) -> tuple[list[str], list[str], int, int]:
        md = names(md)
        dates = g.later_dates(md, ep_date, transcript) + (g.later_dates_en(md, ep_date, transcript) if en else [])
        nums = (g.unverified_numbers_en if en else g.unverified_numbers)(md, transcript, codes)
        pts = parse_summary(md)["key_points"]
        refs = [p for p in pts if re.search(r"\[\d{1,2}:\d{2}(?::\d{2})?\]", p)]
        return dates, nums, len(refs), len(pts)

    final = names(final)
    dates, nums, nref, npts = problems(final)
    history = []
    tries = 0
    while (dates or nums or nref < npts) and tries < 2:
        tries += 1
        history.append({"dates": dates, "numbers": nums, "points_without_time": npts - nref})
        msg = []
        if dates:
            msg.append(("- Dates not said in the transcript and later than the episode: " if en else "- 逐字稿沒講過、又晚於本集日期的日期：") + "、".join(dates))
        if nums:
            msg.append(("- Numbers not found in the transcript: " if en else "- 逐字稿裡找不到的數字：") + "、".join(nums))
        if nref < npts:
            msg.append(f"- {npts - nref} key points have no [mm:ss]" if en else f"- 有 {npts - nref} 條重點沒有標 [mm:ss]")
        job.say(f"自我檢查未通過（{'；'.join(m.strip('- ') for m in msg)[:120]}），重寫總結（第 {tries} 次）",
                "檢查並重寫總結", progress)
        redo = lang.pick("REDO_SYS", REDO_SYS, job.settings.out_lang).format(problems="\n".join(msg), date=ep_date)
        final = apply_fixes(llm.chat(reduce_sys + "\n\n" + redo,
                                     f"{meta}\n\n{'Notes on each part:' if en else '各段筆記：'}\n\n{notes_md}\n\n"
                                     f"===== {'Previous summary' if en else '上一版總結'} =====\n{final}"))[0]
        final = names(final)
        dates, nums, nref, npts = problems(final)
    removed = []
    if dates or nums:
        final, removed = g.drop_lines(final, dates + nums)
        job.say(f"重寫後仍有 {len(dates)} 個日期、{len(nums)} 個數字對不回逐字稿，已刪除相關的 {len(removed)} 行")
    bad_time = [p for p in re.findall(r"\[(\d{1,2}:\d{2}(?::\d{2})?)\]", final) if parse_ts(p) > duration + 5]
    result = {"episode_date": ep_date, "passed": not (dates or nums), "redo": tries, "history": history,
              "removed_lines": removed, "points_with_time": f"{nref}/{npts}",
              "times_out_of_range": bad_time, "checked": time.time()}
    if not history:
        job.say(f"自我檢查通過：沒有晚於 {ep_date} 的日期，數字都對得回逐字稿，重點 {nref}/{npts} 條有時間")
    return final, result


# --------------------------------------------------------------- pipeline
def run_job(job: Job) -> None:
    st = job.settings
    st.out_lang = lang.out()
    with job_guard(job):
        src_dir = Path(st.source)
        if src_dir.is_dir() and (fp(src_dir, "frames.json").exists() or (src_dir / "frames.json").exists()):
            out = src_dir
            localize_files(out)
            mf = fp(out, "meta.json")
            info = read_json(mf) if mf.exists() else {}
        else:
            if RELEVANCE_HOOK:
                RELEVANCE_HOOK(job, "title")  # 下載前：標題跟分類主題無關就不分析
            job.say("讀取影片資訊（頻道、標題）", "讀取影片資訊", 0.01)
            out, info = resolve_out_dir(st, job)
            if info.get("name"):
                job.title = info["name"]
                job.say(f"輸出資料夾：output/{vid_of(out)}")
            job.check()
            run_crv(job, out)
            up = Path(st.source)
            if up.parent.name == "uploads" and up.parent.parent == HERE and up.exists() \
                    and fp(out, "frames.json").exists():
                up.unlink(missing_ok=True)  # 已複製到輸出資料夾，刪掉暫存上傳檔
        job.video_id = vid_of(out)
        # 頻道名稱、標題裡的字不要被簡轉繁誤改（例如人名「游」→「遊」）
        KEEP_WORDS.clear()
        KEEP_WORDS.update(keep_words_from(info.get("channel", ""), info.get("title", "")))
        segs, frames, source, tsrc = load_crv(out)
        duration = max([s["end"] for s in segs] + [f["timestamp_sec"] for f in frames] + [0])
        if not segs and duration > 120 and re.match(r"https?://", st.source) and not direct_audio(st):
            # 下載到只有畫面、沒有聲音的格式：另外抓音軌補逐字稿；還是沒有就停下來，不要只靠畫面寫分析
            if recover_audio(job, out):
                segs, frames, source, tsrc = load_crv(out)
            if not segs:
                raise RuntimeError("這支影片抓不到聲音，沒有逐字稿可以分析（已試過另外下載音軌）")
        src_lang = detect_lang(segs)
        job.say(f"逐字稿 {len(segs)} 句（{tsrc or '無'}）、關鍵畫面 {len(frames)} 張、"
                f"長度 {fmt_ts(duration)}、語言：{LANG_NAME.get(src_lang, src_lang)}", progress=0.36)

        llm = LLM(st, job)
        if src_lang == "zh-hans":
            # Whisper 的中文輸出多半是簡體（zh 不分簡繁，訓練資料又以簡體為主）。
            # 用 OpenCC 在本機瞬間轉成台灣繁體、直接取代原文，不需要 AI 再翻譯一次。
            # （實測給 Whisper 繁體提示雖然能直接出繁體，但會讓斷句變成 30 秒一大段、還會聽錯字，所以不採用）
            trad_transcript(out, segs)
            src_lang = "zh-hant"
            tsrc = (tsrc + "，已轉繁體") if tsrc else "已轉繁體"
            job.say("逐字稿是簡體中文，已在本機轉成繁體（OpenCC，不經 AI）")
        if src_lang == "zh-hant":
            n = fix_transcript(out, segs)
            if n:
                job.say(f"依詞彙表修正逐字稿裡的誤聽詞 {n} 處")
        if RELEVANCE_HOOK and not src_dir.is_dir():
            RELEVANCE_HOOK(job, "transcript", info, segs, out)  # 逐字稿出來後再看一次內容
        en = st.out_lang == "en"
        if st.translate and src_lang not in (("en", "none") if en else ("zh-hant", "none")):
            translate_segments(job, llm, segs, 0.36, 0.55)

        caps = []
        if st.vision_model and not is_audio(st):
            if st.backend == "ollama":
                ollama_unload(st.model)
            caps = describe_frames(job, out, frames, segs, 0.55, 0.70)

        meta = (f"{'Podcast' if direct_audio(st) else '節目'}：{info.get('channel', '')}｜{info.get('title', '')}\n長度：{fmt_ts(duration)}" if is_audio(st) and info.get("title")
                else f"影片來源：{st.display_name or source or st.source}\n影片長度：{fmt_ts(duration)}")
        if en:
            meta = (f"{'Podcast' if direct_audio(st) else 'Show'}: {info.get('channel', '')} | {info.get('title', '')}\nLength: {fmt_ts(duration)}" if is_audio(st) and info.get("title")
                    else f"Video source: {st.display_name or source or st.source}\nVideo length: {fmt_ts(duration)}")
        if src_lang == "zh-hant" and glossary_hint():
            meta += "\n" + glossary_hint()
        strict_date = ""
        if STRICT_HOOK and info.get("published"):
            try:
                if STRICT_HOOK(info):
                    strict_date = local_date(float(info["published"]))
            except Exception as e:
                job.say(f"（判斷分類失敗，使用一般規則：{e}）")
        if strict_date:
            meta += f"\nPublished on: {strict_date} (Taipei time)" if en else f"\n本集發布日期：{strict_date}（台北時間）"
            job.say(f"股票分類：摘要只根據本集逐字稿，並檢查日期與數字（本集日期 {strict_date}）")
        p_end = 0.90 if strict_date and MENTIONS_HOOK else 0.99
        notes_md, summary = summarize(job, llm, segs, caps, meta, out, 0.70, p_end, strict_date)

        backend_label = {"ollama": "Local Ollama" if en else "本地 Ollama", "claude": "Claude", "codex": "Codex"}[st.backend]
        result = {
            "id": vid_of(out), "source": source or st.source,
            "display_name": st.display_name or source or st.source,
            "channel": info.get("channel", ""), "video_title": info.get("title", ""),
            "name": info.get("name", ""),
            "duration": duration, "created": time.time(),
            "language": src_lang, "language_name": LANG_NAME.get(src_lang, src_lang), "out_lang": st.out_lang,
            "transcript_source": tsrc,
            "engine": f"{backend_label} {st.model or '(預設模型)'}",
            "vision": st.vision_model, "settings": asdict(st),
            "summary": summary, "notes_md": notes_md,
            "segments": segs, "captions": caps,
            "has_video": False,
            "model": st.model, "backend": st.backend,
            "mode": "事後回補" if (st.backfill or (info.get("published") and time.time() - float(info["published"]) > 2 * 86400))
            else "當時整理",
        }
        rf = fp(out, "result.json")
        if rf.exists():  # 重新分析：舊版保留在 舊版/ 資料夾，不覆蓋
            try:
                old = read_json(rf)
                ov = int(old.get("version", 1))
                (out / "舊版").mkdir(exist_ok=True)
                write_atomic(out / "舊版" / f"{rf.stem}_第{ov}版.json", json.dumps(old, ensure_ascii=False, indent=1))
                result["version"] = ov + 1
            except Exception as e:
                job.say(f"（舊版分析結果保存失敗：{e}）")
        result.setdefault("version", 1)
        write_atomic(rf, json.dumps(result, ensure_ascii=False, indent=1))
        write_atomic(fp(out, "SUMMARY.md"), summary["markdown"] + f"\n\n---\n{'Source: ' if en else '來源：'}{result['source']}"
                     + (f"　｜　{result['engine']}｜Created: {time.strftime('%Y-%m-%d %H:%M')}\n" if en else
                        f"　｜　{result['engine']}｜{result['mode']}｜產生時間：{time.strftime('%Y-%m-%d %H:%M')}\n"))
        if strict_date and MENTIONS_HOOK:
            try:
                MENTIONS_HOOK(job, out, info, segs, llm, result)
            except Cancelled:
                raise
            except Exception as e:
                if isinstance(e, Unfinished):
                    job.mentions_error = str(e)
                job.say(f"點名紀錄產生失敗：{e}")
        mb = delete_video_files(out)
        if mb:
            job.say(f"已刪除影片檔（釋放 {mb} MB），只保留分析結果")
        job.status = "done"
        job.say("完成！", "完成", 1.0)


def keep_old_text(out: Path) -> None:
    """重新分析前：把舊的 總結.md、分段筆記.md 另存到 舊版/（檔名加版本），不覆蓋"""
    rf = fp(out, "result.json")
    if not rf.exists():
        return
    try:
        ov = int(read_json(rf).get("version", 1))
    except Exception:
        ov = 1
    for key in ("SUMMARY.md", "NOTES.md"):
        f = fp(out, key)
        if f.exists():
            dst = out / "舊版" / f"{f.stem}_第{ov}版.md"
            if not dst.exists():
                dst.parent.mkdir(exist_ok=True)
                write_atomic(dst, f.read_text(encoding="utf-8"))


def ensure_video_info(d: Path) -> dict:
    """舊的分析資料夾沒有頻道 ID / 發布時間時，補抓一次寫回 影片資訊.json"""
    mf = fp(d, "meta.json")
    meta = read_json(mf) if mf.exists() else {}
    if (meta.get("published") and meta.get("channel_id")) or meta.get("kind") == "podcast":
        return meta
    url = meta.get("url", "")
    if not url:
        rf = fp(d, "result.json")
        if rf.exists():
            url = read_json(rf).get("source", "")
    if not re.match(r"https?://", url or ""):
        return meta
    m = fetch_meta(Settings(source=url))
    if m:
        meta.update({k: m[k] for k in ("channel_id", "published", "upload_date") if m.get(k)})
        meta.setdefault("key", slug_for(url))
        meta.setdefault("url", url)
        write_atomic(mf, json.dumps(meta, ensure_ascii=False))
    return meta


def set_hidden(d: Path, hidden: bool = True) -> None:
    """只從網頁清單隱藏，不刪資料夾；之後重新分析同一支影片會自動再出現"""
    mf = fp(d, "meta.json")
    meta = read_json(mf) if mf.exists() else {"key": d.name}
    meta["hidden"] = hidden
    write_atomic(mf, json.dumps(meta, ensure_ascii=False))


_LV_CACHE: dict[str, tuple] = {}   # 資料夾 → (檔案時間簽章, 清單項目)；檔案沒變就不重讀
_LV_LOCK = threading.Lock()


def list_videos() -> list[dict]:
    items, seen = [], set()
    with _LV_LOCK:
        for d in video_dirs():
            rf, mf = fp(d, "result.json"), fp(d, "meta.json")
            try:
                rs = rf.stat()
            except OSError:
                continue
            try:
                ms = mf.stat().st_mtime_ns
            except OSError:
                ms = 0
            key, sig = str(d), (rs.st_mtime_ns, rs.st_size, ms)
            seen.add(key)
            c = _LV_CACHE.get(key)
            if not c or c[0] != sig:
                c = (sig, _video_item(d, rf, mf, ms))
                _LV_CACHE[key] = c
            if c[1]:
                items.append(dict(c[1]))
        for k in [k for k in _LV_CACHE if k not in seen]:
            _LV_CACHE.pop(k, None)
    return sorted(items, key=lambda x: -x["created"])


def _video_item(d: Path, rf: Path, mf: Path, has_meta) -> dict | None:
    if True:
        if True:
            try:
                r = read_json(rf)
                meta = read_json(mf) if has_meta else {}
                if meta.get("hidden"):
                    return None  # 使用者選了「只從清單移除」，資料夾還在
                name = meta.get("name", "")
                return ({"id": vid_of(d), "title": name or r["summary"].get("title") or d.name,
                              "channel": d.parent.name if d.parent != OUTPUT else "",
                              "ai_title": r["summary"].get("title", ""),
                              "source": r.get("display_name", ""), "duration": r.get("duration", 0),
                              "created": r.get("created", rf.stat().st_mtime),
                              "language_name": r.get("language_name", ""),
                              "one_liner": r["summary"].get("one_liner", ""),
                              "url": meta.get("url") or (r.get("source", "") if str(r.get("source", "")).startswith("http") else ""),
                              "channel_id": meta.get("channel_id", ""), "published": meta.get("published", 0),
                              "key": meta.get("key", ""), "kind": meta.get("kind", ""),
                              "page": meta.get("page", ""), "thumb": meta.get("thumb", ""),
                              "off_topic": (meta.get("off_topic") or {}).get("reason", "")})
            except Exception:
                return None
