"""命令列版本：tva.bat <網址或影片檔> [參數]。網頁版請用「Take Video Apart」捷徑。"""
from __future__ import annotations

import argparse
import sys
import threading
import time

import tva_core as core


def main() -> None:
    for s in (sys.stdout, sys.stderr):
        try:
            s.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
    p = argparse.ArgumentParser(description="用本地模型拆解並總結影片")
    p.add_argument("source", help="影片網址、本機影片路徑，或已拆解好的資料夾")
    p.add_argument("--backend", default="ollama", choices=["ollama", "claude", "codex"])
    p.add_argument("--model", default="qwen3:14b")
    p.add_argument("--effort", default="normal", choices=["fast", "normal", "deep"])
    p.add_argument("--vision", default="", help="Ollama 視覺模型，例如 qwen2.5vl:7b")
    p.add_argument("--vision-frames", type=int, default=24)
    p.add_argument("--whisper", default="turbo",
                   choices=["tiny", "base", "small", "medium", "turbo", "large"])
    p.add_argument("--lang", default="auto")
    p.add_argument("--from", dest="start", default="")
    p.add_argument("--to", dest="end", default="")
    p.add_argument("--cookies-from-browser", default="")
    p.add_argument("--no-translate", action="store_true")
    p.add_argument("--redo", action="store_true")
    a = p.parse_args()

    st = core.Settings(source=a.source, lang=a.lang, whisper=a.whisper, start=a.start, end=a.end,
                       cookies_browser=a.cookies_from_browser, backend=a.backend,
                       model=a.model if a.backend == "ollama" or a.model != "qwen3:14b" else "",
                       effort=a.effort, vision_model=a.vision, vision_frames=a.vision_frames,
                       translate=not a.no_translate, redo=a.redo)
    job = core.Job(id="cli", settings=st)
    t = threading.Thread(target=core.run_job, args=(job,), daemon=True)
    t.start()
    shown = 0
    try:
        while t.is_alive() or shown < len(job.log):
            for line in job.log[shown:]:
                print(line, flush=True)
            shown = len(job.log)
            time.sleep(0.3)
    except KeyboardInterrupt:
        job.cancel()
        t.join()
    if job.status == "done":
        print(f"→ {core.fp(core.OUTPUT / job.video_id, 'SUMMARY.md')}")
    sys.exit(0 if job.status == "done" else 1)


if __name__ == "__main__":
    main()
