"""備份：
1. 資料庫備份：把分析結果（output）、佇列、設定複製到使用者選的資料夾（問答索引不備份，可以從分析結果重建）。預設只新增和更新；開啟「只保留最新一份」（mirror）時，備份完成後會刪掉電腦上已經沒有的舊檔。
2. 程式碼備份：把程式碼提交到本機 git，設定了 GitHub 倉庫網址就一併上傳。分析資料太大，不上傳。
3. 機密資料清單：把金鑰、token 這類資料整理到專案最上層的「機密資料.txt」（不上傳），換電腦時照著重新填。

排程：設定頁可以各自設定每天自動執行的時間；也可以手動按開始。
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

import tva_config as config

HERE = config.HERE
NO_WINDOW = 0x08000000 if os.name == "nt" else 0
SECRETS_FILE = HERE / "機密資料.txt"
LOG = None                      # app.py 會塞進 logline
STATE = {"db": {"running": False, "stage": "", "started": 0.0},
         "code": {"running": False, "stage": "", "started": 0.0}}
_LOCK = threading.Lock()
_CANCEL = threading.Event()     # 使用者按了「停止備份」
_PROC: dict = {"p": None}       # 正在跑的 robocopy


class Stopped(Exception):
    pass


def stop_db_backup() -> bool:
    """停止進行中的資料庫備份。已經複製到備份資料夾的檔案會留著，下次備份會接著補齊。"""
    if not STATE["db"]["running"]:
        return False
    _CANCEL.set()
    p = _PROC.get("p")
    if p is not None and p.poll() is None:
        subprocess.run(["taskkill", "/F", "/T", "/PID", str(p.pid)], capture_output=True, creationflags=NO_WINDOW)
    return True


def _log(msg: str) -> None:
    if LOG:
        try:
            LOG(msg)
        except Exception:
            pass


def _now() -> str:
    return time.strftime("%Y-%m-%d %H:%M")


# ------------------------------------------------------------------ 機密資料清單
SECRET_KEY = re.compile(r"token|api[_-]?key|apikey|secret|password|passwd|credential|cookie(?!s_browser)|chat_id", re.I)
SECRET_NOTE = {"push.json": "Telegram 推送（設定 → 報告推送）"}


def _walk(obj, path=""):
    if isinstance(obj, dict):
        for k, v in obj.items():
            p = f"{path}.{k}" if path else str(k)
            if isinstance(v, (dict, list)):
                yield from _walk(v, p)
            elif SECRET_KEY.search(str(k)) and isinstance(v, (str, int)) and str(v).strip() and not isinstance(v, bool):
                yield p, str(v)
    elif isinstance(obj, list):
        for i, v in enumerate(obj[:50]):
            yield from _walk(v, f"{path}[{i}]")


def find_secrets() -> list[dict]:
    """掃描專案最上層和 data/ 的設定檔（不掃分析結果），找出像金鑰、token 的欄位"""
    found = []
    files = sorted(HERE.glob("*.json")) + sorted((HERE / "data").glob("*.json"))
    for f in files:
        if f.name in ("queue.json", "ask_history.json") or f.stat().st_size > 2_000_000:
            continue
        try:
            data = json.loads(f.read_text(encoding="utf-8-sig"))
        except Exception:
            continue
        for key, val in _walk(data):
            found.append({"file": str(f.relative_to(HERE)), "key": key, "value": val,
                          "note": SECRET_NOTE.get(f.name, "")})
    return found


def refresh_secrets() -> int:
    """重寫「機密資料.txt」；內容沒變就不動檔案。回傳找到幾項。"""
    items = find_secrets()
    body = ["【專案裡存的機密資料】", ""]
    if not items:
        body.append("（目前沒有）")
    for it in items:
        body += [f"檔案：{it['file']}" + (f"　用途：{it['note']}" if it["note"] else ""),
                 f"欄位：{it['key']}", f"內容：{it['value']}", ""]
    body += ["", "【不存在專案裡、換電腦要重新登入的】", "",
             "GitHub：登入資料存在 Windows 認證管理員（Git Credential Manager），第一次上傳時會跳出登入視窗。",
             "Tailscale：在 Tailscale 程式裡登入同一個帳號，新電腦會拿到新的遠端網址。",
             "Claude Code、Codex（選用）：各自在終端機執行 claude / codex 登入。",
             "YouTube 會員影片（選用）：用瀏覽器登入 YouTube，分析設定裡選那個瀏覽器的 cookies。", ""]
    head = ["TACO 機密資料清單（自動產生，請勿分享、請勿上傳）",
            "這個檔案只存在這台電腦，不會上傳到 GitHub；資料庫備份時會一起複製到備份資料夾。",
            "換電腦時，照下面的內容到 TACO 設定頁重新填入。", ""]
    text = "\n".join(body)
    try:
        old = SECRETS_FILE.read_text(encoding="utf-8-sig")
        if old.split("\n\n", 2)[-1].strip() == text.strip() or text.strip() in old:
            return len(items)
    except Exception:
        pass
    stamp = f"最後更新：{_now()}"
    tmp = SECRETS_FILE.with_suffix(".tmp")
    tmp.write_text("\ufeff" + "\n".join(head[:3] + [stamp, ""]) + "\n" + text + "\n", encoding="utf-8")
    os.replace(tmp, SECRETS_FILE)
    return len(items)


# ------------------------------------------------------------------ 資料庫備份
SMALL_FILES = ("queue.json", "watch.json", "config.json", "push.json", "glossary.json", "ask_history.json",
               "watchdog.json", "機密資料.txt")


def check_folder(folder: str) -> Path:
    if not str(folder or "").strip():
        raise ValueError("還沒選備份資料夾")
    p = Path(str(folder).strip().strip('"'))
    if not p.is_absolute():
        raise ValueError("備份資料夾要填完整路徑，例如 D:\\TACO備份")
    rp, here = p.resolve(), HERE.resolve()
    if rp == here or here in rp.parents:
        raise ValueError("備份資料夾不能放在 TACO 專案資料夾裡面")
    if rp in here.parents:
        raise ValueError("備份資料夾不能是 TACO 專案的上層資料夾")
    return rp


PICK_TITLE = "選擇 TACO 資料庫備份資料夾"
_PICK_CODE = (
    "import sys, tkinter as tk, tkinter.filedialog as fd\n"
    "r = tk.Tk(); r.withdraw(); r.attributes('-topmost', True); r.lift(); r.focus_force()\n"
    "p = fd.askdirectory(parent=r, title=sys.argv[1], mustexist=False, initialdir=(sys.argv[2] or None))\n"
    "sys.stdout.buffer.write((p or '').encode('utf-8'))\n")


def pick_folder(initial: str = "") -> str:
    """在這台電腦跳出選資料夾的視窗（只有在本機操作時有用）。
    用的是跟檔案總管一樣的視窗，所以雲端硬碟（Google Drive、OneDrive）、外接硬碟、網路磁碟都選得到；視窗會顯示在最上層。"""
    exe = sys.executable.replace("pythonw.exe", "python.exe")
    start = initial if initial and Path(initial).exists() else ""
    r = subprocess.run([exe, "-X", "utf8", "-c", _PICK_CODE, PICK_TITLE, start], capture_output=True, timeout=600,
                       creationflags=NO_WINDOW)
    out = r.stdout.decode("utf-8", "replace").strip()
    return str(Path(out)) if out else ""


FRAME_DIRS = ("關鍵畫面", "frames")                     # 影片的關鍵畫面截圖（佔備份大部分空間）
RAW_VIDEO = ("source*.mp4", "source*.webm", "source*.mkv", "source*.m4a", "source*.part")  # 沒清掉的下載暫存檔，不是分析成果


def _robocopy(src: Path, dst: Path, skip_frames: bool = False, dry: bool = False) -> tuple[bool, str]:
    """只複製新增或較新的檔案；不刪除目的地的任何東西。dry=True 只計算、不複製。"""
    xd = ["__pycache__"] + (list(FRAME_DIRS) if skip_frames else [])
    p = subprocess.Popen(["robocopy", str(src), str(dst), "/E", "/XO", "/R:1", "/W:1", "/MT:8", "/NP", "/NFL", "/NDL", "/NJH",
                          "/BYTES", "/XD", *xd, "/XF", *RAW_VIDEO, *(["/L"] if dry else [])],
                         stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, creationflags=NO_WINDOW)
    if not dry:
        _PROC["p"] = p
    raw = p.communicate()[0]
    if not dry:
        _PROC["p"] = None
        if _CANCEL.is_set():
            raise Stopped()
    r = p
    out = raw.decode("cp950", "replace")
    rows = re.findall(r":\s+(\d+)\s+(\d+)\s+(\d+)\s+(\d+)\s+(\d+)\s+(\d+)", out)
    info = ""
    if len(rows) >= 3:
        files, size = rows[1], rows[2]
        info = f"檔案 {int(files[0]):,} 個，這次複製 {int(files[1]):,} 個（{int(size[1]) / 1073741824:.2f} GB），失敗 {int(files[4]):,} 個"
    return r.returncode < 8, info or f"robocopy 結束碼 {r.returncode}"


def _long(p) -> str:
    """Windows 長路徑寫法，避免路徑超過 260 字時被誤判成檔案不存在"""
    s = str(p)
    return s if os.name != "nt" or s.startswith("\\\\") else "\\\\?\\" + s


def prune_backup(dst: Path, names: list[str]) -> str:
    """只保留最新一份：刪掉備份裡有、電腦上已經沒有的檔案。只處理 TACO 自己備份的資料夾，
    要刪的檔案異常多（超過 50 個且超過備份的 20%）時不刪，避免電腦上的資料出問題時連備份一起刪掉。"""
    extra, total = [], 0
    for name in names:
        src, top = _long(HERE / name), _long(dst / name)
        if not os.path.isdir(src) or not os.path.isdir(top):
            continue
        for d, _, files in os.walk(top):
            for f in files:
                total += 1
                p = os.path.join(d, f)
                try:
                    os.lstat(src + p[len(top):])
                except (FileNotFoundError, NotADirectoryError):   # 其他錯誤（讀不到、沒權限）不算不存在
                    extra.append(p)
    if len(extra) > 50 and len(extra) > total * 0.2:
        return f"要刪的舊檔太多（{len(extra):,} 個），這次沒有刪，請先確認電腦上的資料"
    extra += [_long(p) for p in dst.glob("ask_index.*") if p.is_file()]   # 以前備份的問答索引，現在不再備份
    done = 0
    for p in extra:
        if _CANCEL.is_set():
            raise Stopped()
        try:
            os.remove(p)
            done += 1
        except OSError:
            continue
        d = os.path.dirname(p)
        while len(d) > len(_long(dst)) + 1:   # 順手移除空資料夾；有東西的資料夾 rmdir 會失敗，不會被刪
            try:
                os.rmdir(d)
            except OSError:
                break
            d = os.path.dirname(d)
    return f"刪掉舊檔 {done:,} 個" + (f"，{len(extra) - done} 個刪不掉" if done < len(extra) else "") if extra else ""


def run_db_backup(auto: bool = False) -> dict:
    st = STATE["db"]
    with _LOCK:
        if st["running"]:
            raise ValueError("資料庫備份正在進行中")
        st.update(running=True, stage="準備中", started=time.time())
    _CANCEL.clear()
    result, ok = "", False
    try:
        cfg = config.load()["db_backup"]
        dst, skip = check_folder(cfg["folder"]), bool(cfg.get("skip_frames"))
        dst.mkdir(parents=True, exist_ok=True)
        refresh_secrets()
        parts = []
        for name in ("output", "data", "_已移除_YouTube版"):
            if (HERE / name).is_dir():
                st["stage"] = f"複製 {name}"
                good, info = _robocopy(HERE / name, dst / name, skip_frames=skip)
                if not good:
                    raise RuntimeError(f"{name} 複製失敗：{info}")
                if name == "output":
                    parts.append(info)
        if _CANCEL.is_set():
            raise Stopped()
        # 問答索引（*.sqlite）不備份：很大、每天整份更新，放雲端硬碟會塞滿垃圾桶；不見時 TACO 會自動從分析結果重建
        st["stage"] = "複製設定檔"
        (dst / "設定").mkdir(exist_ok=True)
        for name in SMALL_FILES:
            if (HERE / name).exists():
                shutil.copy2(HERE / name, dst / "設定" / name)
        if cfg.get("mirror"):
            st["stage"] = "刪除舊檔"
            info = prune_backup(dst, ["output", "data", "_已移除_YouTube版"])
            if info:
                parts.append(info)
        mins = (time.time() - st["started"]) / 60
        result, ok = f"完成（{mins:.1f} 分鐘）：" + "；".join(parts) + ("（略過關鍵畫面截圖）" if skip else ""), True
    except Stopped:
        result = "已手動停止（已經複製的檔案留在備份資料夾，下次備份會接著補齊）"
    except Exception as e:
        result = f"失敗：{e}"
    finally:
        patch = {"last": _now(), "last_result": result}
        if auto:
            patch["last_auto_day"] = due_day(config.load()["db_backup"]["time"])
        config.save({"db_backup": patch})
        st.update(running=False, stage="")
        _log(f"db backup {'auto' if auto else 'manual'}: {result}")
    return {"ok": ok, "result": result}


# ------------------------------------------------------------------ 程式碼備份（git / GitHub）
REPO_RE = re.compile(r"https://github\.com/[\w.-]+/[\w.-]+?(\.git)?/?")


def _git(*args: str, timeout: int = 120) -> subprocess.CompletedProcess:
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0")
    env.pop("GCM_INTERACTIVE", None)   # 啟動 TACO 的環境如果關掉了登入視窗，這裡要還原，否則 GitHub 登入過期時無法重新登入
    return subprocess.run(["git", "-c", "core.quotepath=false", *args], cwd=str(HERE), capture_output=True, timeout=timeout,
                          creationflags=NO_WINDOW, env=env)


def _txt(p: subprocess.CompletedProcess) -> str:
    return (p.stdout + p.stderr).decode("utf-8", "replace").strip()


# 倉庫可能是公開的：上傳＝發布，所以先檢查
CODE_EXT = {".py", ".pyw", ".bat", ".ps1", ".html", ".css", ".js", ".md"}   # 新檔案只有這些類型會自動上傳
LEAKS = [("金鑰", re.compile(r"\b\d{8,10}:AA[\w-]{30,}|sk-ant-[\w-]{10,}|\bgh[pousr]_\w{30,}|github_pat_\w{20,}|BEGIN [A-Z ]*PRIVATE KEY")),
         ("電子郵件", re.compile(r"[\w.+-]+@(?!users\.noreply\.|example\.|anthropic\.com)[\w-]+\.(?:com|net|org|tw|io)\b", re.I)),
         ("Tailscale 網址", re.compile(r"[\w-]+\.tail[0-9a-f]{4,}\.ts\.net", re.I)),
         ("Windows 使用者資料夾", re.compile(r"[A-Z]:[\\/]+Users[\\/]+(?!Public|<|%|\{)[\w.-]+", re.I))]


def find_leaks(names: list[str], root: Path = HERE) -> list[str]:
    """檢查要上傳的檔案內容有沒有金鑰或個人資料；回傳「檔名（哪一類）」，不含內容本身"""
    values = [it["value"] for it in find_secrets() if len(it["value"]) >= 6]
    out = []
    for n in names:
        try:
            raw = (root / n).read_bytes()
        except OSError:
            continue   # 這次是刪除
        if b"\0" in raw[:8000]:
            continue   # 圖片等二進位檔
        text = raw.decode("utf-8", "replace")
        kinds = [k for k, rx in LEAKS if rx.search(text)]
        if any(v in text for v in values):
            kinds.append("專案裡存的機密資料")
        if kinds:
            out.append(f"{n}（{'、'.join(kinds)}）")
    return out


def install_check() -> list[str]:
    """程式用到、但安裝清單沒列的套件或外部程式（有的話要更新安裝檔）"""
    try:
        r = subprocess.run([sys.executable.replace("pythonw.exe", "python.exe"), str(HERE / "安裝" / "檢查清單.py"), "--json"],
                           capture_output=True, timeout=120, creationflags=NO_WINDOW, cwd=str(HERE))
        return list(json.loads(r.stdout.decode("utf-8", "replace") or "[]"))
    except Exception as e:
        return [f"安裝清單檢查沒有跑成功：{e}"]


def refresh_images() -> list[str]:
    """介面有變動時重畫 GitHub 介紹圖；畫不出來只提醒，不擋上傳"""
    tool = HERE / "tools" / "make_images.py"
    if not tool.exists():
        return []
    try:
        r = subprocess.run([sys.executable.replace("pythonw.exe", "python.exe"), "-X", "utf8", str(tool)], cwd=HERE, capture_output=True,
                           timeout=300, creationflags=0x08000000)
        return [] if r.returncode == 0 else ["介紹圖沒有更新：" + _txt(r)[-150:]]
    except Exception as e:
        return [f"介紹圖沒有更新：{e}"]


def run_code_backup(auto: bool = False) -> dict:
    st = STATE["code"]
    with _LOCK:
        if st["running"]:
            raise ValueError("程式碼備份正在進行中")
        st.update(running=True, stage="準備中", started=time.time())
    result, ok, warn = "", False, []
    try:
        if not shutil.which("git"):
            raise RuntimeError("這台電腦沒有安裝 Git")
        if not (HERE / ".git").exists():
            raise RuntimeError("這個資料夾還不是 git 版本庫")
        refresh_secrets()
        warn = install_check()
        st["stage"] = "更新介紹圖"
        warn += refresh_images()
        st["stage"] = "提交變動"
        _git("add", "-A")
        staged = _git("diff", "--cached", "--name-only").stdout.decode("utf-8", "replace").split("\n")
        staged = [s for s in staged if s.strip()]
        bad = [s for s in staged if s in ("push.json", "機密資料.txt", "config.json", "watch.json", "queue.json")]
        if bad:
            _git("reset", "-q", "--", *bad)
            raise RuntimeError(f"偵測到機密檔案差點被提交，已停止：{bad}")
        added = _git("diff", "--cached", "--name-only", "--diff-filter=A").stdout.decode("utf-8", "replace").split("\n")
        held = [n for n in added if n.strip() and Path(n).suffix.lower() not in CODE_EXT]
        if held:   # 不是程式碼的新檔案不自動上傳，要的話自己 git add 並提交
            _git("reset", "-q", "--", *held)
            staged = [n for n in staged if n not in held]
        leaks = find_leaks(staged)
        if leaks:
            _git("reset", "-q")
            raise RuntimeError("沒有上傳，這些檔案裡有個人資料：" + "、".join(leaks[:8]))
        msg = "沒有變動"
        if staged:
            c = _git("commit", "-q", "-m", f"自動備份 {_now()}（{len(staged)} 個檔案）")
            if c.returncode != 0:
                raise RuntimeError("提交失敗：" + _txt(c)[-300:])
            msg = f"提交 {len(staged)} 個檔案"
        repo = (config.load()["code_backup"].get("repo") or "").strip()
        if repo:
            if not REPO_RE.fullmatch(repo):
                raise RuntimeError("GitHub 倉庫網址格式不對，應該像 https://github.com/帳號/倉庫名稱")
            st["stage"] = "上傳到 GitHub"
            cur = _git("remote", "get-url", "origin")
            if cur.returncode != 0:
                _git("remote", "add", "origin", repo)
            elif cur.stdout.decode().strip() != repo:
                _git("remote", "set-url", "origin", repo)
            p = _git("push", "-u", "origin", "HEAD:main", timeout=300)
            if p.returncode != 0:
                raise RuntimeError(f"{msg}，但上傳失敗：" + _txt(p)[-300:])
            msg += "，已上傳到 GitHub"
        else:
            msg += "（只存在本機，還沒設定 GitHub 倉庫網址）"
        if held:
            msg += "；這些新檔案不是程式碼，沒有上傳：" + "、".join(held[:5]) + ("…" if len(held) > 5 else "")
        result, ok = "完成：" + msg, True
    except Exception as e:
        result = f"失敗：{e}"
    finally:
        patch = {"last": _now(), "last_result": result, "check": warn}
        if auto:
            patch["last_auto_day"] = due_day(config.load()["code_backup"]["time"])
        config.save({"code_backup": patch})
        st.update(running=False, stage="")
        _log(f"code backup {'auto' if auto else 'manual'}: {result}")
    return {"ok": ok, "result": result, "check": warn}


# ------------------------------------------------------------------ 排程
def save_settings(patch: dict) -> dict:
    """設定頁存檔。改了自動備份時間、而今天那個時間已經過了，就從明天開始（不會一存檔就馬上跑）。"""
    cur, out = config.load(), {}
    today, now = time.strftime("%Y-%m-%d"), time.strftime("%H:%M")
    for key in ("db_backup", "code_backup"):
        p = patch.get(key)
        if not isinstance(p, dict):
            continue
        new = {}
        if "auto" in p:
            new["auto"] = bool(p["auto"])
        if "time" in p:
            new["time"] = config.valid_time(p["time"], cur[key]["time"])
        for k in ("skip_frames", "mirror"):
            if key == "db_backup" and k in p:
                new[k] = bool(p[k])
        if key == "db_backup" and "folder" in p:
            new["folder"] = str(check_folder(p["folder"])) if str(p["folder"]).strip() else ""
        if key == "code_backup" and "repo" in p:
            repo = str(p["repo"]).strip()
            if repo and not REPO_RE.fullmatch(repo):
                raise ValueError("GitHub 倉庫網址格式不對，應該像 https://github.com/帳號/倉庫名稱")
            new["repo"] = repo
        t = new.get("time", cur[key]["time"])
        if new.get("auto", cur[key]["auto"]) and (new.get("time", cur[key]["time"]) != cur[key]["time"] or not cur[key]["auto"]):
            new["last_auto_day"] = due_day(t, -1)   # 剛開啟或剛改時間：從下一個時間點開始算
        out[key] = new
    if isinstance(patch.get("idle"), dict):    # 電腦閒置才分析
        i = patch["idle"]
        new = {"enabled": bool(i["enabled"])} if "enabled" in i else {}
        if "minutes" in i:
            new["minutes"] = int(i["minutes"] or 0)
            if not 1 <= new["minutes"] <= 240:
                raise ValueError("閒置分鐘數要在 1 到 240 之間")
        out.setdefault("personal", {})["idle"] = new
    if isinstance(patch.get("quiet"), dict):   # 不跑分析的時段
        q = patch["quiet"]
        new = {k: bool(q[k]) for k in ("enabled", "skip_holidays") if k in q}
        for k in ("from", "to"):
            if k in q:
                new[k] = config.valid_time(q[k], "")
                if not new[k]:
                    raise ValueError("時間格式不對，應該像 05:50")
        if "days" in q:
            new["days"] = sorted({int(d) for d in q["days"] if 0 <= int(d) <= 6})
        full = cur["personal"]["quiet"] | new
        if full["enabled"] and not full["days"]:
            raise ValueError("請至少選一天")
        if full["enabled"] and full["from"] == full["to"]:
            raise ValueError("開始和結束時間不能一樣")
        out.setdefault("personal", {})["quiet"] = new
    if patch.get("lang") in ("zh", "en"):    # 系統匣選單和通知的語言
        out["lang"] = patch["lang"]
    if patch.get("output_lang") in ("zh", "en"):    # 摘要、報告、問答的語言
        out["output_lang"] = patch["output_lang"]
    if "port" in patch:
        port = int(patch["port"])
        if not 1024 <= port <= 65535:
            raise ValueError("埠號要在 1024 到 65535 之間")
        out["port"] = port
    if "remote_enabled" in patch:
        out["remote_enabled"] = bool(patch["remote_enabled"])
    return config.save(out)


def due_day(t: str, shift: int = 0) -> str:
    """最近一次「應該要備份」的日期：現在已經過了今天的設定時間就是今天，還沒到就是昨天。
    shift=-1 用在剛開啟自動備份時：把那一次當作已經做過，從下一個時間點開始。"""
    now = time.localtime()
    passed = time.strftime("%H:%M", now) >= t
    days = 0 if passed else -1
    return time.strftime("%Y-%m-%d", time.localtime(time.time() + days * 86400))


def scheduler() -> None:
    """每分鐘看一次：最近一次該備份的時間點還沒做過就執行。
    電腦（或 TACO）在設定的時間沒開，下次開啟後會自動補做，不用等到隔天的設定時間。"""
    time.sleep(90)
    while True:
        try:
            cfg, today, now = config.load(), time.strftime("%Y-%m-%d"), time.strftime("%H:%M")
            for key, fn in (("code_backup", run_code_backup), ("db_backup", run_db_backup)):
                c = cfg[key]
                if c["auto"] and (c.get("last_auto_day") or "") < due_day(c["time"]) and not STATE[key[:-7]]["running"]:
                    if key == "db_backup" and not c["folder"]:
                        continue
                    fn(auto=True)
        except Exception as e:
            _log(f"backup scheduler error: {e}")
        time.sleep(60)


def public() -> dict:
    cfg = config.load()
    return {"port": cfg["port"], "output_lang": "en" if cfg["output_lang"] == "en" else "zh", "remote_enabled": cfg["remote_enabled"], "db_backup": cfg["db_backup"],
            "code_backup": cfg["code_backup"], "state": STATE, "secrets_file": SECRETS_FILE.name,
            "secrets_count": len(find_secrets()), "git": (HERE / ".git").exists()}
