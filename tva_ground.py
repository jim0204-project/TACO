"""摘要／點名的「對回逐字稿」檢查工具（股票分類用）：
- later_dates：摘要裡晚於該集日期、而且逐字稿裡沒講過的日期
- unverified_numbers：摘要裡的漲跌幅、金額、價位等數字，逐字稿裡找不到的
- codes_to_names：摘要裡單獨出現的台股代號 → 換回「公司名稱（代號）」
- drop_lines：把含有問題字串的條列行刪掉
逐字稿的中文數字（百分之三、兩萬九、一點五）會先轉成阿拉伯數字再比對。
"""
from __future__ import annotations

import json
import re
from pathlib import Path

HERE = Path(__file__).resolve().parent
DATA = HERE / "data"

_CN = {"零": 0, "〇": 0, "一": 1, "二": 2, "兩": 2, "两": 2, "三": 3, "四": 4, "五": 5,
       "六": 6, "七": 7, "八": 8, "九": 9}
_CN_UNIT = {"十": 10, "百": 100, "千": 1000}
_CN_BIG = {"萬": 10 ** 4, "億": 10 ** 8, "兆": 10 ** 12}


def _cn_int(s: str) -> int | None:
    """「三千五百二十」→ 3520、「兩萬九」→ 29000（口語省略單位）、「二五」→ 25"""
    if not s:
        return None
    if all(c in _CN for c in s):  # 逐位唸：二五、一零五
        return int("".join(str(_CN[c]) for c in s))
    if not any(c in _CN or c in _CN_UNIT for c in s):
        return None
    total, section, num, tail = 0, 0, 0, 1
    for c in s:
        if c in _CN:
            num = _CN[c]
        elif c in _CN_UNIT:
            section += (num or 1) * _CN_UNIT[c]
            tail = max(_CN_UNIT[c] // 10, 1)
            num = 0
        elif c in _CN_BIG:
            total += (section + num) * _CN_BIG[c]
            tail = _CN_BIG[c] // 10
            section, num = 0, 0
        else:
            return None
    if num and s[-1] in _CN and len(s) > 1 and s[-2] not in "零〇":  # 兩萬九 → 九千、三百五 → 五十
        num *= tail
    return total + section + num


_CN_RE = re.compile(r"[零〇一二兩两三四五六七八九十百千萬億兆]+(?:點[零〇一二兩两三四五六七八九]+)?")


def cn_to_digits(text: str) -> str:
    """把逐字稿裡的中文數字轉成阿拉伯數字（保留原本的萬、億單位以外的文字）"""
    text = text.replace("百分之", "\x00")
    # 口語範圍「四五百」「七八十」→「四百到五百」：兩個相連的數字再接單位
    text = re.sub(r"([一二三四五六七八])([二三四五六七八九])([十百千萬億])",
                  lambda m: f"{m.group(1)}{m.group(3)}到{m.group(2)}{m.group(3)}"
                  if _CN[m.group(2)] == _CN[m.group(1)] + 1 else m.group(0), text)

    def rep(m):
        s = m.group(0)
        if len(s) == 1 and s in "一二兩两":  # 單字「一」「兩」多半不是數字（一些、兩邊）
            return s
        intpart, _, dec = s.partition("點")
        v = _cn_int(intpart)
        if v is None:
            return s
        if dec:
            return f"{v}." + "".join(str(_CN[c]) for c in dec)
        return str(v)
    return _CN_RE.sub(rep, text).replace("\x00", "百分之")


_SCALE = {"萬": 1e4, "億": 1e8, "兆": 1e12, "千": 1e3, "k": 1e3, "K": 1e3}
_NUM_RE = re.compile(r"(?<![0-9A-Za-z_.:/])(\d{1,3}(?:,\d{3})+|\d+)(?:\.(\d+))?\s*(萬億|萬|億|兆|千|[kK])?(\d)?")


def _values(text: str) -> set[float]:
    """文字裡所有數字可能代表的值（原數、乘上單位後的值、2萬9 這種口語）"""
    vals = set()
    for m in _NUM_RE.finditer(text):
        base = float(m.group(1).replace(",", "") + ("." + m.group(2) if m.group(2) else ""))
        vals.add(round(base, 4))
        unit = m.group(3)
        if unit:
            sc = 1e12 if unit == "萬億" else _SCALE[unit]
            v = base * sc
            if m.group(4):  # 2萬9 → 29000
                v += int(m.group(4)) * sc / 10
                vals.add(round(base + int(m.group(4)) / 10, 4))
            vals.add(round(v, 4))
    return vals


def transcript_values(transcript: str) -> set[float]:
    t = cn_to_digits(transcript)
    t = re.sub(r"百分之\s*", "", t)
    return _values(t)


# 摘要裡要核對的數字：百分比、金額／價位單位、含小數、或 ≥ 100 的數
_CHECK_RE = re.compile(
    r"(?<![0-9A-Za-z_.:/\[])(\d{1,3}(?:,\d{3})+|\d+)(?:\.(\d+))?\s*"
    r"(個百分點|百分點|%|％|萬億|兆|億|萬|千|美元|美金|元|塊|點|倍|bp|基點|股|張)?(\d(?!\d))?")
_DATE_SPANS = [
    re.compile(r"\d{2,4}\s*[年/.-]\s*\d{1,2}\s*[月/.-]\s*\d{1,2}\s*[日號]?"),
    re.compile(r"\d{1,2}\s*月\s*\d{1,2}\s*[日號]?"),
    re.compile(r"(?<!\d)\d{1,2}/\d{1,2}(?!\d)"),
    re.compile(r"\d{4}\s*年(?:\s*\d{1,2}\s*月)?"),
    re.compile(r"\d{1,2}\s*月(?:份)?"),
    re.compile(r"\[?\d{1,2}:\d{2}(?::\d{2})?\]?"),
    re.compile(r"(?:Q|第\s*)\d\s*(?:季)?|\d\s*Q|H\d|\d\s*[季週周]"),
]


def _masked(text: str) -> str:
    for r in _DATE_SPANS:
        text = r.sub(lambda m: " " * len(m.group(0)), text)
    return text


def unverified_numbers(summary: str, transcript: str, codes: set[str] = frozenset()) -> list[str]:
    tv = transcript_values(transcript)
    bad, seen = [], set()
    for m in _CHECK_RE.finditer(_masked(summary)):
        token = m.group(0).strip()
        num, dec, unit, tail = m.group(1), m.group(2), m.group(3), m.group(4)
        raw = num.replace(",", "")
        if raw in codes and not dec and not unit:  # 股票代號另外處理
            continue
        base = float(raw + ("." + dec if dec else ""))
        if not unit and not dec and base < 100:  # 小的整數（第幾、幾檔、幾家）不核對
            continue
        cand = {round(base, 4)}
        if unit in _SCALE or unit == "萬億":
            sc = 1e12 if unit == "萬億" else _SCALE[unit]
            cand.add(round(base * sc + (int(tail) * sc / 10 if tail else 0), 4))
            if tail:
                cand.add(round(base + int(tail) / 10, 4))
        if cand & tv:
            continue
        if token not in seen:
            seen.add(token)
            bad.append(token)
    return bad


# ---------------------------------------------------------------- 英文摘要（輸出語言選英文時）
_EN_SCALE = {"trillion": 1e12, "tn": 1e12, "billion": 1e9, "bn": 1e9, "million": 1e6, "mn": 1e6, "thousand": 1e3, "k": 1e3}
_EN_NUM = re.compile(r"(?<![0-9A-Za-z_.:/\[])(\d{1,3}(?:,\d{3})+|\d+)(\.\d+)?\s*(trillion|tn|billion|bn|million|mn|thousand|k|percentage points?|percent|%)?(?![0-9A-Za-z:])", re.I)
_MONTHS = ("January", "February", "March", "April", "May", "June", "July", "August", "September", "October", "November", "December")
_EN_DATE = re.compile(r"\b(" + "|".join(f"{m[:3]}(?:{m[3:]})?" if len(m) > 3 else m for m in _MONTHS)
                      + r")\.?\s+(?:(\d{1,2})(?:st|nd|rd|th)?(?!\d)(?:,?\s*(20\d{2}))?|(20\d{2}))")   # 月份要大寫開頭，避免把 may 20 當日期


def _en_values(text: str) -> set[float]:
    vals = set()
    for m in _EN_NUM.finditer(text):
        base = float(m.group(1).replace(",", "") + (m.group(2) or ""))
        vals |= {round(base, 4), round(base * _EN_SCALE.get((m.group(3) or "").lower(), 1), 4)}
    return vals


def unverified_numbers_en(summary: str, transcript: str, codes: set[str] = frozenset()) -> list[str]:
    """英文摘要裡對不回逐字稿的數字：35 億 ＝ 3.5 billion、3 兆 5200 億 ＝ 3.52 trillion 都算對得上（四捨五入容許 0.5%）"""
    tv = transcript_values(transcript) | _en_values(transcript)
    t = cn_to_digits(transcript)
    for m in re.finditer(r"(\d+)\s*(兆|億)\s*(\d+)\s*(億|萬)", t):   # 兩個單位連著講的合計
        tv.add(float(m.group(1)) * _SCALE[m.group(2)] + float(m.group(3)) * _SCALE[m.group(4)])
    text = _masked(_EN_DATE.sub(lambda m: " " * len(m.group(0)), summary))
    bad = []
    for m in _EN_NUM.finditer(text):
        raw, unit, token = m.group(1).replace(",", ""), (m.group(3) or "").lower(), m.group(0).strip()
        base = float(raw + (m.group(2) or ""))
        if not unit and not m.group(2) and (base < 100 or raw in codes or 1900 <= base <= 2100):
            continue
        cand = {base, base * _EN_SCALE.get(unit, 1)}
        if any(abs(c - v) <= (abs(v) * 0.005 if unit in _EN_SCALE else 1e-4) for c in cand for v in tv):
            continue
        if token not in bad:
            bad.append(token)
    return bad


def later_dates_en(summary: str, ep_date: str, transcript: str) -> list[str]:
    """英文寫法的日期（March 5, 2027、Mar 2027）裡，晚於本集日期、且逐字稿沒講過的"""
    y0, m0, d0 = (int(x) for x in ep_date.split("-"))
    said = {(m.group(1)[:3].lower(), m.group(2)) for m in _EN_DATE.finditer(transcript)}
    out = []
    for mo in _EN_DATE.finditer(summary):
        m = next(i for i, n in enumerate(_MONTHS, 1) if n.startswith(mo.group(1)[:3]))
        d, y = int(mo.group(2) or 0), int(mo.group(3) or mo.group(4) or y0)
        if (y, m, d) <= (y0, m0, d0 if d else 0) or (mo.group(1)[:3].lower(), mo.group(2)) in said:
            continue
        if not _said(transcript, y if not d or y != y0 else None, m, d or None) and mo.group(0) not in out:
            out.append(mo.group(0))
    return out


# ---------------------------------------------------------------- 日期
def _cn_variants(n: int) -> list[str]:
    digits = "零一二三四五六七八九"
    if n < 10:
        cn = digits[n]
    elif n < 20:
        cn = "十" + (digits[n % 10] if n % 10 else "")
    else:
        cn = digits[n // 10] + "十" + (digits[n % 10] if n % 10 else "")
    return [str(n), cn]


def _said(transcript: str, y: int | None, m: int | None, d: int | None) -> bool:
    t = re.sub(r"\s+", "", transcript)
    if m and d:
        for ms in _cn_variants(m):
            for ds in _cn_variants(d):
                if f"{ms}月{ds}" in t or f"{ms}/{ds}" in t or f"{ms}月的{ds}" in t:
                    return True
        return False
    if y and m:
        return any(f"{ms}月" in t for ms in _cn_variants(m)) and (str(y) in t or str(y)[2:] + "年" in t)
    if y:
        return str(y) in t or (str(y)[2:] + "年") in t
    return False


def later_dates(summary: str, ep_date: str, transcript: str) -> list[str]:
    """摘要裡晚於本集日期、且逐字稿沒講過的日期／年份"""
    y0, m0, d0 = (int(x) for x in ep_date.split("-"))
    out = []

    def add(tok, y, m, d):
        key = (y, m or 0, d or 0)
        if key > (y0, m0 if m else 0, d0 if d else 0) and not _said(transcript, y if (not m or not d) or y != y0 else None, m, d):
            if tok not in out:
                out.append(tok)

    for mo in re.finditer(r"(20\d{2})\s*[年/.-]\s*(\d{1,2})\s*[月/.-]\s*(\d{1,2})\s*[日號]?", summary):
        add(mo.group(0), int(mo.group(1)), int(mo.group(2)), int(mo.group(3)))
    rest = re.sub(r"(20\d{2})\s*[年/.-]\s*(\d{1,2})\s*[月/.-]\s*(\d{1,2})\s*[日號]?", " ", summary)
    for mo in re.finditer(r"(20\d{2})\s*年\s*(\d{1,2})\s*月", rest):
        add(mo.group(0), int(mo.group(1)), int(mo.group(2)), None)
    rest2 = re.sub(r"(20\d{2})\s*年\s*(\d{1,2})\s*月", " ", rest)
    for mo in re.finditer(r"(20\d{2})\s*年", rest2):
        add(mo.group(0), int(mo.group(1)), None, None)
    for mo in re.finditer(r"(?<![\d/年])(\d{1,2})\s*月\s*(\d{1,2})\s*[日號]", rest):
        add(mo.group(0), y0, int(mo.group(1)), int(mo.group(2)))
    for mo in re.finditer(r"(?<![\d/:.\[])(\d{1,2})/(\d{1,2})(?![\d/])", rest):
        mm, dd = int(mo.group(1)), int(mo.group(2))
        if 1 <= mm <= 12 and 1 <= dd <= 31:
            add(mo.group(0), y0, mm, dd)
    return out


# ---------------------------------------------------------------- 股票代號
_TW = None


def tw_stocks() -> dict:
    global _TW
    if _TW is None:
        try:
            _TW = json.loads((DATA / "tw_stocks.json").read_text(encoding="utf-8"))["stocks"]
        except Exception:
            _TW = {}
    return _TW


def codes_to_names(text: str) -> str:
    """單獨出現的台股代號（前後沒有公司名稱）→「公司名稱（代號）」"""
    tw = tw_stocks()

    def rep(m):
        code = m.group(1)
        info = tw.get(code)
        if not info:
            return m.group(0)
        name = info["name"]
        around = text[max(0, m.start() - len(name) - 3): m.end() + len(name) + 3]
        before, after = text[max(0, m.start() - 3):m.start()], text[m.end():m.end() + 3].lstrip()
        if name in around or re.fullmatch(r"(19|20)\d{2}", code) and text[m.end():m.end() + 1] in "年/-.":
            return m.group(0)
        if re.match(r"[點元億萬千張股倍個家%％塊年月日季週天名位人次美檔]|bp|ppt|萬", after) or \
                re.search(r"[跌漲達約在至到收為是共逾近破上下少多跳降升增減第前後於（(]$", before):
            return m.group(0)  # 前後是數量單位或動詞：這是數字，不是股票代號
        return f"{name}（{code}）"
    return re.sub(r"(?<![0-9A-Za-z_.:/,])(\d{4,6})(?![0-9A-Za-z_.:/,%％年月日號])", rep, text)


def drop_lines(md: str, tokens: list[str]) -> tuple[str, list[str]]:
    """刪掉含有這些字串的條列行（- 開頭）；非條列的段落行也刪"""
    if not tokens:
        return md, []
    kept, removed = [], []
    for ln in md.splitlines():
        if not ln.lstrip().startswith("#") and any(t in ln for t in tokens):
            removed.append(ln.strip())
            continue
        kept.append(ln)
    return "\n".join(kept), removed
