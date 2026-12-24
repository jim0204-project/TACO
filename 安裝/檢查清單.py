"""檢查「程式實際用到的」和「安裝清單列出的」有沒有對上。

- 程式 import 的第三方套件，要在 requirements.txt 裡。
- 程式呼叫的外部程式（ffmpeg、ollama…），要在 安裝/需求清單.json 裡。
- 程式裡寫到的 Ollama 模型名稱，要在需求清單的模型裡。
有缺就列出來（結束碼 1），代表安裝檔要跟著更新。每次程式碼備份前會自動跑一次，結果顯示在 設定 → 備份。
用法：python 安裝/檢查清單.py [--json]
"""
import ast
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
M = json.loads((ROOT / "安裝" / "需求清單.json").read_text(encoding="utf-8"))
SOURCES = sorted(list(ROOT.glob("*.py")) + list(ROOT.glob("*.pyw")))


def main() -> list[str]:
    problems = []
    reqs = {re.split(r"[=<>!~\[ ]", ln.strip(), 1)[0].lower().replace("_", "-")
            for ln in (ROOT / "requirements.txt").read_text(encoding="utf-8").splitlines() if ln.strip() and not ln.startswith("#")}
    local = {p.stem for p in SOURCES}
    stdlib = set(sys.stdlib_module_names)
    alias = {k: v.lower() for k, v in M["套件對照"].items()}
    known_exe = set(M["Windows內建"]) | set(M["隨套件安裝"]) | {"git"}
    for prog in M["程式"]:
        known_exe |= set(prog["指令"])
    known_models = {m["名稱"] for m in M["模型"]} | set(M["程式裡出現但不需要安裝的模型名稱"])
    exe_pat = re.compile(r"""(?:shutil\.which\(|subprocess\.(?:run|Popen)\(\s*\[)\s*["']([A-Za-z][\w.-]*)["']""")
    model_pat = re.compile(r"""["']((?:qwen|bge-|gpt-oss|llama|gemma|mistral|deepseek|phi)[\w.-]*(?::[\w.-]+)?)["']""")
    for f in SOURCES:
        text = f.read_text(encoding="utf-8")
        try:
            tree = ast.parse(text)
        except SyntaxError as e:
            problems.append(f"{f.name} 語法錯誤：{e}")
            continue
        for node in ast.walk(tree):
            mods = []
            if isinstance(node, ast.Import):
                mods = [a.name.split(".")[0] for a in node.names]
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                mods = [node.module.split(".")[0]]
            for mod in mods:
                if mod in stdlib or mod in local or mod == "__future__":
                    continue
                pkg = alias.get(mod, mod.lower().replace("_", "-"))
                if pkg not in reqs:
                    problems.append(f"{f.name} 用到套件 {mod}，但 requirements.txt 沒有 {pkg}")
        for exe in exe_pat.findall(text):
            if exe not in known_exe:
                problems.append(f"{f.name} 會呼叫外部程式 {exe}，但 安裝/需求清單.json 沒有列")
        for model in model_pat.findall(text):
            if model not in known_models:
                problems.append(f"{f.name} 寫到模型 {model}，但 安裝/需求清單.json 的模型清單沒有列")
    return sorted(set(problems))


if __name__ == "__main__":
    out = main()
    if "--json" in sys.argv:
        sys.stdout.buffer.write(json.dumps(out, ensure_ascii=False).encode("utf-8"))
    else:
        print("\n".join(out) if out else "安裝清單和程式一致。")
    sys.exit(1 if out else 0)
