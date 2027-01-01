"""改版後發布到 GitHub：檢查 → 重畫介紹圖 → 提交 → 上傳。有一項沒過就停下，不會上傳。

用法：python tools/release.py "改了什麼" [--new 檔案 ...] [--dry]
  --new  允許上傳的新檔案（圖片、資料檔等不是程式碼的，要明講才會上傳）
  --dry  只檢查和重畫，不提交也不上傳
"""
from __future__ import annotations

import argparse
import re
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import tva_backup as backup   # noqa: E402

DOCS = ("README.md", "README.en.md")
NEVER = ("push.json", "機密資料.txt", "config.json", "watch.json", "queue.json")


def run(*cmd: str) -> tuple[int, str]:
    r = subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True, encoding="utf-8", errors="replace", creationflags=0x08000000)
    return r.returncode, (r.stdout + r.stderr).strip()


def git(*a: str) -> str:
    code, out = run("git", "-c", "core.quotepath=false", *a)
    if code:
        raise SystemExit(f"git {a[0]} 失敗：{out[-500:]}")
    return out


def changed() -> tuple[list[str], list[str]]:
    lines = lambda s: [x for x in s.split("\n") if x and not x.startswith("warning:")]
    return lines(git("diff", "--name-only", "HEAD")), lines(git("ls-files", "--others", "--exclude-standard"))


def main() -> int:
    sys.stdout.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser()
    ap.add_argument("message")
    ap.add_argument("--new", nargs="*", default=[])
    ap.add_argument("--dry", action="store_true")
    o = ap.parse_args()
    py = sys.executable
    tests = {"程式語法": (py, "-X", "utf8", "-m", "py_compile", *[str(p.relative_to(ROOT)) for d in (ROOT, ROOT / "tools") for p in d.glob("*.py")]),
             "安裝清單": (py, "-X", "utf8", "安裝/檢查清單.py"), "英文漏翻": (py, "-X", "utf8", "tools/i18n_check.py"),
             "英文畫面": (py, "-X", "utf8", "tools/make_images.py", "--check")}
    bad = []
    with ThreadPoolExecutor() as ex:
        for name, (code, out) in zip(tests, ex.map(lambda c: run(*c), tests.values())):
            print(("✔ " if code == 0 else "✘ ") + name + ("" if code == 0 else "\n" + out[-1500:]))
            bad += [name] if code else []
    heads = [len(re.findall(r"^## ", (ROOT / f).read_text(encoding="utf-8"), re.M)) for f in DOCS]
    if heads[0] != heads[1]:
        bad.append("中英文介紹的段落數不同")
        print(f"✘ {DOCS[0]} 有 {heads[0]} 段、{DOCS[1]} 有 {heads[1]} 段，兩邊要一起更新")
    if bad:
        print("沒有上傳：" + "、".join(bad))
        return 1
    code, out = run(py, "-X", "utf8", "tools/make_images.py")
    print(("✔ " if code == 0 else "✘ ") + out[-500:])
    if code:
        return 1
    mod, new = changed()
    hold = [n for n in new if Path(n).suffix.lower() not in backup.CODE_EXT and n not in o.new]
    if hold:
        print("沒有上傳：這些新檔案要用 --new 指定，或加進 .gitignore：" + "、".join(hold))
        return 1
    files = mod + new
    secret = [n for n in files if Path(n).name in NEVER]
    leaks = backup.find_leaks(files)
    if secret or leaks:
        print("沒有上傳，有機密或個人資料：" + "、".join(secret + leaks))
        return 1
    print("✔ 沒有機密或個人資料")
    if any(f in files for f in ("app.py", "static/index.html")) and not set(DOCS) & set(files):
        print("提醒：介面或程式有變動，但介紹（README）沒有更新，請確認是否需要")
    if o.dry:
        print("只檢查，沒有上傳：" + "、".join(files))
        return 0
    if files:
        git("add", "-A", "--", *files)
        git("commit", "-q", "-m", o.message)
    git("push", "-q", "origin", "HEAD:main")
    git("fetch", "-q", "origin")
    ok = git("rev-parse", "HEAD") == git("rev-parse", "origin/main")
    print(f"✔ 已上傳到 GitHub（{len(files)} 個檔案）" if ok else "✘ 上傳後版本對不起來")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
