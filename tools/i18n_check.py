"""檢查英文介面有沒有漏翻：列出介面（index.html）和伺服器訊息裡、static/en.json 還沒有的中文字串。

用法：python tools/i18n_check.py [--json]     有漏翻時結束碼 1
"""
import ast
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CJK = re.compile(r"[\u4e00-\u9fff]")
IGNORE = ["週報_", "一二三四五六日", "日一二三四五六", "機密資料.txt", "中文", "繁體中文"]    # 資料用的字，不是畫面文字
SHOWN = {"say", "notify", "T"}                        # 這些函式的字會出現在畫面上
KEYS = {"error", "msg", "stage", "reason", "name"}
SKIP_PY = {"tva_ask.py", "tva_ground.py", "tva_crv.py"}      # 裡面的中文是給 AI 的內容


def js_strings(s: str, i: int = 0, out: list | None = None, nested: bool = False) -> int:
    """掃過 JavaScript，把字串和樣板文字收進 out；樣板裡的 ${…} 用 \\0 代表"""
    depth, prev, n = 0, "", len(s)
    while i < n:
        c = s[i]
        if nested and c == "}" and depth == 0:
            return i
        if s.startswith("//", i):
            j = s.find("\n", i)
            i = n if j < 0 else j
            continue
        if s.startswith("/*", i):
            i = s.find("*/", i) + 2
            continue
        if c in "'\"":
            j, b = i + 1, ""
            while s[j] != c:
                if s[j] == "\\":
                    b += "\n" if s[j + 1] == "n" else s[j + 1]
                    j += 2
                else:
                    b += s[j]
                    j += 1
            out.append(b)
            i, prev = j + 1, "x"
            continue
        if c == "`":
            j, b = i + 1, ""
            while s[j] != "`":
                if s[j] == "\\":
                    b += "\n" if s[j + 1] == "n" else s[j + 1]
                    j += 2
                elif s.startswith("${", j):
                    j = js_strings(s, j + 2, out, True) + 1
                    b += "\0"
                else:
                    b += s[j]
                    j += 1
            out.append(b)
            i, prev = j + 1, "x"
            continue
        if c == "/" and prev in "(,=:[!&|?{};":      # 正規表示式
            j, cls = i + 1, False
            while s[j] != "/" or cls:
                if s[j] == "\\":
                    j += 1
                elif s[j] == "[":
                    cls = True
                elif s[j] == "]":
                    cls = False
                j += 1
            i, prev = j + 1, "x"
            continue
        depth += (c == "{") - (c == "}")
        if not c.isspace():
            prev = c
        i += 1
    return i


def ui_strings() -> list[str]:
    h = (ROOT / "static" / "index.html").read_text(encoding="utf-8")
    a = h.index(">", h.index("<script>")) + 1
    raw: list[str] = []
    js_strings(h[a:h.rindex("</script>")], 0, raw)
    raw.append(h[h.index("<body"):a])
    out = []
    for b in raw:
        if not CJK.search(b):
            continue
        b = re.sub(r"on\w+=\"[^\"]*\"", "", b)
        parts = [x or y for x, y in re.findall(r"""(?:title|placeholder|aria-label|alt)=(?:"([^"]*)"|'([^']*)')""", b)]
        parts += re.sub(r"<[^>]*>", "\1", b).split("\1")
        for x in parts:
            x = re.sub(r"\s+", " ", x.replace("\0", "{}").replace("&#10;", "\n").replace("&lt;", "<").replace("&gt;", ">")).strip()
            x = x.split('">')[-1]
            if CJK.search(x) and x not in out:
                out.append(x)
    return out


def _texts(n) -> list[str]:
    if isinstance(n, ast.Constant) and isinstance(n.value, str):
        return [n.value]
    if isinstance(n, ast.JoinedStr):
        return ["".join(v.value if isinstance(v, ast.Constant) else "{}" for v in n.values)]
    if isinstance(n, ast.BinOp):
        a, b = _texts(n.left), _texts(n.right)
        return [x + y for x in a or ["{}"] for y in b or ["{}"]] if a or b else []
    if isinstance(n, ast.IfExp):
        return _texts(n.body) + _texts(n.orelse)
    if isinstance(n, ast.BoolOp):
        return [x for v in n.values for x in _texts(v)]
    return []


def server_strings() -> list[str]:
    out = []
    for f in [ROOT / "app.py"] + sorted(ROOT.glob("tva_*.py")):
        if f.name in SKIP_PY:
            continue
        for n in ast.walk(ast.parse(f.read_text(encoding="utf-8"))):
            got = []
            if isinstance(n, ast.Call):
                fn = n.func.attr if isinstance(n.func, ast.Attribute) else getattr(n.func, "id", "")
                if fn in SHOWN or fn.endswith("Error"):
                    got = [x for a in n.args for x in _texts(a)]
            elif isinstance(n, ast.Dict):
                got = [x for k, v in zip(n.keys, n.values) if isinstance(k, ast.Constant) and k.value in KEYS for x in _texts(v)]
            elif isinstance(n, ast.Assign) and any(
                    (isinstance(t, ast.Attribute) and t.attr in KEYS) or
                    (isinstance(t, ast.Subscript) and isinstance(t.slice, ast.Constant) and t.slice.value in KEYS) for t in n.targets):
                got = _texts(n.value)
            for x in got:
                x = re.sub(r"\s+", " ", x).strip()
                if CJK.search(x) and x not in out:
                    out.append(x)
    return out


def missing() -> list[str]:
    en = json.loads((ROOT / "static" / "en.json").read_text(encoding="utf-8"))
    return [x for x in ui_strings() + server_strings() if x not in en and x not in IGNORE]


if __name__ == "__main__":
    m = missing()
    if "--json" in sys.argv:
        sys.stdout.buffer.write(json.dumps(m, ensure_ascii=False).encode("utf-8"))
    else:
        sys.stdout.reconfigure(encoding="utf-8")
        print("\n".join(m) if m else "英文介面沒有漏翻。")
    sys.exit(1 if m else 0)
