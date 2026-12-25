"""股票分類：每一集的「點名紀錄」（講者提到哪些個股、看法、期間、出處原文與時間點）。

存在 output/報告/<分類>/_點名資料/YYYY-MM-DD.json（一天一檔，內含當天每一集）；
同一天的檔案改版時，舊版保留在 _點名資料/舊版/YYYY-MM-DD_第N版.json。

做法：
1. 先找出主持人、來賓、是否業配（看開頭、結尾與含「贊助／業配／合作」的段落）
2. 用台股名稱表比對逐字稿，列出「可能提到的個股」當提示（中小型股、只講一句的也不漏）
3. 逐段請 AI 列出點名，每筆要附逐字稿原文
4. 程式核對：原文一定要在逐字稿找得到（時間點以逐字稿為準）；代號／名稱要對得上正式名單，
   對不上就標「無法辨識」，不猜
"""
from __future__ import annotations

import difflib
import json
import re
import threading
import time
from pathlib import Path

import tva_config as config
import tva_core as core
import tva_ground as ground
import tva_report as report
import tva_watch as watch

DIR = "_點名資料"
OLD = "舊版"
LOCK = threading.Lock()
DATA = core.HERE / "data"

# 已知主持人（逐字稿沒有講者辨識，預設發言者是主持人；來賓由 AI 從內容判斷）：在 config.json 的 personal.hosts

# 常見美股中文名稱 → 代號（正式對照，不是猜測）；其他美股要講者說出代號或英文名才算
US_ALIAS = {
    "輝達": "NVDA", "英偉達": "NVDA", "蘋果": "AAPL", "微軟": "MSFT", "特斯拉": "TSLA", "谷歌": "GOOGL",
    "Google": "GOOGL", "字母": "GOOGL", "亞馬遜": "AMZN", "臉書": "META", "Meta": "META", "超微": "AMD",
    "AMD": "AMD", "博通": "AVGO", "美光": "MU", "英特爾": "INTC", "高通": "QCOM", "甲骨文": "ORCL",
    "網飛": "NFLX", "Netflix": "NFLX", "安謀": "ARM", "超微電腦": "SMCI", "美超微": "SMCI", "Palantir": "PLTR",
    "帕蘭泰爾": "PLTR", "應用材料": "AMAT", "應材": "AMAT", "科林研發": "LRCX", "科磊": "KLAC",
    "艾司摩爾": "ASML", "ASML": "ASML", "德州儀器": "TXN", "思科": "CSCO", "IBM": "IBM", "Adobe": "ADBE",
    "賽富時": "CRM", "Salesforce": "CRM", "波克夏": "BRK.B", "摩根大通": "JPM", "高盛": "GS",
    "可口可樂": "KO", "麥當勞": "MCD", "星巴克": "SBUX", "沃爾瑪": "WMT", "好市多": "COST", "Costco": "COST",
    "迪士尼": "DIS", "耐吉": "NKE", "Nike": "NKE", "禮來": "LLY", "諾和諾德": "NVO", "輝瑞": "PFE",
    "埃克森美孚": "XOM", "戴爾": "DELL", "惠普": "HPQ", "美滿": "MRVL", "邁威爾": "MRVL", "Marvell": "MRVL",
    "安森美": "ON", "Coinbase": "COIN", "微策略": "MSTR", "MicroStrategy": "MSTR", "CoreWeave": "CRWV",
    "超級微": "SMCI", "台積電ADR": "TSM", "聯電ADR": "UMC", "日月光ADR": "ASX", "Uber": "UBER",
    "Snowflake": "SNOW", "ServiceNow": "NOW", "Shopify": "SHOP", "阿里巴巴": "BABA", "京東": "JD",
    "拼多多": "PDD", "百度": "BIDU", "Vertiv": "VRT", "維諦": "VRT", "Arista": "ANET", "Broadcom": "AVGO",
    "Nvidia": "NVDA", "NVIDIA": "NVDA", "Apple": "AAPL", "Microsoft": "MSFT", "Tesla": "TSLA", "Amazon": "AMZN",
    "Intel": "INTC", "Qualcomm": "QCOM", "Oracle": "ORCL", "Micron": "MU",
}

# 日股、韓股等常見公司（正式交易所代號）
OTHER_ALIAS = {
    "任天堂": ("7974.T", "日股"), "索尼": ("6758.T", "日股"), "SONY": ("6758.T", "日股"), "軟銀": ("9984.T", "日股"),
    "軟體銀行": ("9984.T", "日股"), "豐田": ("7203.T", "日股"), "東京威力": ("8035.T", "日股"), "東京威力科創": ("8035.T", "日股"),
    "愛德萬": ("6857.T", "日股"), "愛德萬測試": ("6857.T", "日股"), "迅銷": ("9983.T", "日股"), "優衣庫": ("9983.T", "日股"),
    "信越": ("4063.T", "日股"), "信越化學": ("4063.T", "日股"), "村田": ("6981.T", "日股"), "基恩斯": ("6861.T", "日股"),
    "鎧俠": ("285A.T", "日股"), "Kioxia": ("285A.T", "日股"), "三菱日聯": ("8306.T", "日股"), "日立": ("6501.T", "日股"),
    "三星": ("005930.KS", "韓股"), "三星電子": ("005930.KS", "韓股"), "SK海力士": ("000660.KS", "韓股"), "海力士": ("000660.KS", "韓股"),
    "LG": ("003550.KS", "韓股"), "現代汽車": ("005380.KS", "韓股"), "比亞迪": ("1211.HK", "港股"), "騰訊": ("0700.HK", "港股"),
    "小米": ("1810.HK", "港股"), "中芯": ("0981.HK", "港股"), "中芯國際": ("0981.HK", "港股"), "寧德時代": ("300750.SZ", "陸股"),
}

# 台股名稱比對時容易誤判成一般用語的名稱（只當提示，最後仍由 AI 判斷，所以這裡只排除最常見的）
COMMON_WORDS = {"統一", "中華", "台灣", "國產", "大同", "遠東", "華南", "全國", "中興", "正道", "國泰", "富邦",
                "新光", "第一", "合作", "亞洲", "東元", "聯合", "大成", "南亞", "台新", "永豐", "開發", "元大",
                "中信", "宏達", "光明", "長興", "東南", "三洋", "台橡", "國喬", "大亞", "華新", "新興", "大華",
                "上銀", "中鋼", "台積", "中保", "大眾", "台光", "精華", "建國", "高興", "力麗", "達新", "信義"}

VIEWS = {"看好", "看壞", "中性"}
HORIZONS = {"短線", "中期", "長期", "沒說"}

PEOPLE_SYS = """你是財經節目的資料整理員。以下是《{channel}》一集節目的資訊與逐字稿片段。
已知主持人：{hosts}
請判斷：
1. 本集主持人與來賓的姓名（只寫逐字稿或標題裡明確出現的姓名；主持人不知道姓名就寫「主持人」）
2. 本集是否為「業配或付費合作」：節目內容本身是廠商付費合作、贊助、業配（例如「本集由某某贊助」「這是一集合作」「業配」）。
   只有插播一般廣告不算業配，但要在說明裡註明。
只輸出 JSON：{{"主持人": ["…"], "來賓": ["…"], "業配或付費合作": "是" 或 "否", "依據": "逐字稿原文一句（判斷為否且沒有相關內容就留空）", "說明": "一句話"}}"""

MENTION_SYS = """你是台股／美股財經節目的資料整理員，任務是把講者「點名」的每一檔股票都記下來。
以下是《{channel}》{date} 這一集逐字稿的一段（每行開頭是時間碼）。本集主持人：{hosts}；來賓：{guests}。

請列出這一段裡被提到的每一家公司／個股／ETF：
- 不只大型權值股：中小型股、產業鏈上下游公司、只講一句帶過的公司、美股日股韓股公司（例如任天堂、三星、索尼）、
  用數字講的 ETF 或股票（例如 0050、00878、2330）都要列。舉例帶過、拿來比較的公司也要列。
- 指數、產業類別、總經數據本身不算個股（但「某某產業的某某公司」要列公司）。
- 產品、技術、晶片型號、平台名稱不是公司，不要列（例如 CoWoS、Hopper、Blackwell、Rubin、B200、H100、GB300、iPhone、ChatGPT），
  要列的是做這個產品的公司（例如講 H100 時，講者有提到輝達才列輝達）。
- 同一家公司在這一段多次出現，只列一筆，選最能代表講者看法的那一句。
每筆欄位：
- "name"：講者說的公司名稱（照逐字稿寫法）
- "code"：講者有說出代號才填；沒說就留空字串，不要自己補
- "market"："台股"、"美股" 或 "其他"
- "topic"：相關主題或產業（例如 AI 伺服器、CoWoS、記憶體、金融股）
- "view"："看好"、"看壞" 或 "中性"。只有主持人或來賓「自己對這家公司未來」的明確看法才填看好或看壞；
  描述過去或當天已經發生的漲跌、只報過去的成績數字（例如 EPS 年增、營收創高、去年跌幅）、唸聽眾來信或提問、
  引述別人（外資、投信、分析師、券商報告、新聞、網友）的說法、描述散戶或資金動向（例如「散戶都在買」）、廣告業配內容，一律填中性
- "horizon"："短線"、"中期"、"長期" 或 "沒說"（講者有明講期間才填，否則「沒說」）
- "speaker"：說這句話的人（主持人或來賓的姓名；無法判斷就填「無法判斷」）
- "quote"：從逐字稿逐字複製一句原文（不可改寫、不可摘要）
- "time"：那一句的時間碼 mm:ss
只能根據這段逐字稿：不要加入逐字稿以外的資訊，也不要加入 {date} 之後才發生的事；代號、數字都要能在逐字稿原文找到。只輸出 JSON 陣列，這段沒有提到任何公司就輸出 []。"""

_us = None


def us_tickers() -> dict:
    global _us
    if _us is None:
        try:
            _us = core.read_json(DATA / "us_tickers.json")["tickers"]
        except Exception:
            _us = {}
    return _us


_usn = None


def us_name_index() -> dict:
    """SEC 正式名稱（去掉 INC、CORP 等字尾、正規化）→ 代號；同名多檔的不收"""
    global _usn
    if _usn is None:
        idx, dup = {}, set()
        for t, title in us_tickers().items():
            core_name = re.sub(r"[,.]?\s+(INC|CORP|CORPORATION|CO|LTD|LIMITED|PLC|HOLDINGS?|GROUP|N\.?V|S\.?A|AG|SE|LP|LLC|CLASS [A-Z]|/[A-Z]+/?)\.?$", "",
                               title.upper().strip(), flags=re.I)
            for _ in range(2):
                core_name = re.sub(r"[,.]?\s+(INC|CORP|CORPORATION|CO|LTD|PLC|HOLDINGS?|GROUP)\.?$", "", core_name)
            k = norm(core_name)
            if len(k) < 3:
                continue
            if k in idx and idx[k] != t:
                dup.add(k)
            idx.setdefault(k, t)
        _usn = {k: t for k, t in idx.items() if k not in dup}
    return _usn


_cal = None


def trading_days() -> tuple[set, str, str]:
    global _cal
    if _cal is None:
        try:
            c = core.read_json(DATA / "tw_calendar.json")
            _cal = (set(c["trading_days"]), c["from"], c["to"])
        except Exception:
            _cal = (set(), "9999", "0000")
    return _cal


def session_of(ts: float) -> str:
    """發布時段（台北時間）：開盤前 < 09:00 ≤ 盤中 < 13:30 ≤ 收盤後；非交易日 = 休市日"""
    lt = time.localtime(ts)
    d = time.strftime("%Y-%m-%d", lt)
    days, a, b = trading_days()
    trading = (d in days) if a <= d <= b else lt.tm_wday < 5
    if not trading:
        return "休市日"
    hm = time.strftime("%H:%M", lt)
    return "開盤前" if hm < "09:00" else "盤中" if hm < "13:30" else "收盤後"


def norm(s: str) -> str:
    s = core.to_trad(s or "", phrases=False) if re.search(r"[\u4e00-\u9fff]", s or "") else (s or "")
    s = s.replace("臺", "台").replace("－", "-").replace("＊", "*")
    s = re.sub(r"[\s　，。、！？：；「」『』（）()\[\]【】,.!?:;\"'…—~～*\-]", "", s)
    return s.upper()


_names = None


def tw_name_index() -> dict:
    """正式名稱（正規化）→ 代號；同名多檔的不收"""
    global _names
    if _names is None:
        idx, dup = {}, set()
        for code, v in ground.tw_stocks().items():
            k = norm(v["name"])
            if k in idx and idx[k] != code:
                dup.add(k)
            idx[k] = code
        _names = {k: c for k, c in idx.items() if k not in dup}
    return _names


ALIAS_FILE = core.HERE / "data" / "mention_alias.json"
_alias = {"mtime": None, "data": {}}


def alias_table() -> dict:
    """data/mention_alias.json（可手動編輯，存檔後下一集就生效）→ 正規化後的查表"""
    try:
        mt = ALIAS_FILE.stat().st_mtime
    except OSError:
        return {"tw": {}, "us": {}, "other": {}, "not_company": set(), "people": set()}
    if _alias["mtime"] != mt:
        d = core.read_json(ALIAS_FILE)
        _alias["data"] = {
            "tw": {norm(k): v for k, v in d.get("tw", {}).items()},
            "us": {norm(k): v for k, v in d.get("us", {}).items()},
            "other": {norm(k): (k, v[0], v[1]) for k, v in d.get("other", {}).items()},
            "not_company": {norm(k) for k in d.get("not_company", [])},
            "people": {norm(k) for k in d.get("people", [])},
        }
        _alias["mtime"] = mt
    return _alias["data"]


def not_company(name: str) -> str:
    """不是公司 → 回傳原因；是公司（或不確定）→ 空字串"""
    a, n = alias_table(), norm(name)
    if n in a["people"]:
        return "人名，不是公司"
    if n in a["not_company"] or re.fullmatch(r".{1,4}(類股|股)", n or "") and n not in tw_name_index():
        return "產業、類股或產品，不是公司"
    return ""


# ---- 最長名稱優先：「華新科」不能算成提到「華新」、「中華電」不能算成提到「華電」
_longer = {"mtime": None, "data": {}}


def longer_names(code: str) -> list[tuple[str, str]]:
    """名稱裡包含這家公司名稱（或簡稱）的其他台股：[(較長的名稱, 代號)]，長的在前；不是台股就沒有"""
    tw = ground.tw_stocks()
    if code not in tw:
        return []
    a = alias_table()
    if _longer["mtime"] != _alias["mtime"]:
        _longer.update(mtime=_alias["mtime"], data={})
    if code not in _longer["data"]:
        short = code_names(code)
        every = [(norm(v["name"]).rstrip("*"), c) for c, v in tw.items()] + [(k, c) for k, c in a["tw"].items() if c in tw]
        _longer["data"][code] = sorted({(n, c) for n, c in every if c != code and n not in short and any(k in n for k in short)},
                                       key=lambda t: (-len(t[0]), t))
    return _longer["data"][code]


# 空格後面只剩一個字時，跟下一個字合起來是這些詞就不算公司名稱（「台塑 化工股」不是台塑化）
SPLIT_WORDS = set("""科技 科學 化工 化學 化妝 化纖 化肥 鋼鐵 鋼材 鋼價 鋼筋 網路 網通 網站 網友 建設 建材 建商 建築 建議 電子 電信 電機 電力 電動 電池
電腦 電視 電商 電價 電源 電廠 金融 金控 金額 金屬 金價 金管 航空 航運 航線 航海 超過 超級 超越 超強 超漲 超跌 證券 證實 證明 實際 實在 實力 實業 實現
光電 光學 光通 光是 生技 生物 生產 生意 通訊 通路 通過 通膨 通通 國際 國家 國內 國外 工業 工程 工具 特別 特殊 特色 創新 創高 創下 達到 達成""".split())


def spaced(name: str, text: str) -> tuple[list[str], bool]:
    """name 中間被空格斷開的寫法（「長榮 航太」）→（確定是這個名稱的寫法, 有沒有分不出來的）"""
    if len(name) < 3 or not re.search(r"\s", text):
        return [], False
    sure, unsure = [], False
    for m in re.finditer(r"\s*".join(map(re.escape, name)), text):
        parts = m.group().split()
        if len(parts) < 2:
            continue
        if len(parts[0]) >= 2 and (len(parts[-1]) >= 2 or parts[-1] + text[m.end():m.end() + 1] not in SPLIT_WORDS):
            sure.append(m.group())
        else:
            unsure = True
    return sure, unsure


def has_name(name: str, text: str) -> bool:
    """text 有沒有這個名稱；中間有空格的也認得"""
    return name in text or bool(spaced(name, text)[0])


def _mask(name: str, text: str) -> tuple[str, bool]:
    """→（把 name 遮成等長空字元後的 text, 有沒有出現）"""
    found = False
    for w in [name, *spaced(name, text)[0]]:
        if w in text:
            text, found = text.replace(w, "\0" * len(w)), True
    return text, found


def mask_longer(code: str, text: str) -> str:
    """把 text（繁體）裡較長的其他公司名稱遮成等長的空字元，位置不變"""
    for n, _ in longer_names(code):
        text = _mask(n, text)[0]
    return text


def plain(text: str) -> str:
    return core.to_trad(text or "", phrases=False).replace("臺", "台")


def mentions_any(code: str, keys, text: str) -> bool:
    """text 有沒有提到這家公司（keys：正規化後的各種說法）；只出現名稱更長的另一家公司不算"""
    t = norm(mask_longer(code, plain(text)))
    return any(k in t for k in keys)


def longer_company(code: str, text: str) -> str:
    """text 裡名稱更長的另一家公司 → 代號；沒有、超過一家、或只是特別股名稱（富邦特選…）→ 空字串"""
    t, hit = plain(text), set()
    for n, c in longer_names(code):
        t, found = _mask(n, t)
        if found:
            hit.add(c)
    c = hit.pop() if len(hit) == 1 else ""
    return c if c and ground.tw_stocks()[c].get("type") != "PREFERRED" else ""


def record_keys(m: dict) -> set[str]:
    """一筆點名的公司有哪些說法；講者說法本身就是另一家較長的名稱時不算"""
    code, said = m["個股代號"], m["講者說法"]
    return {k for k in code_names(code) | {norm(code)} | (set() if longer_company(code, said) else {norm(said)}) if len(k) >= 2}


_checked = {}   # 核對過的（代號、說法、原句）→ 結果；狀態檔每集都會更新，不用每次重算全部


def code_check(m: dict) -> tuple[str, str]:
    """核對一筆點名的代號 →（"改", 正確代號）、（"人工確認", 較長名稱的代號）或（"", ""）"""
    alias_table()
    k = (_alias["mtime"], m["個股代號"], m["講者說法"], m["逐字稿原句"])
    if k not in _checked:
        _checked[k] = _code_check(m)
    return _checked[k]


def _code_check(m: dict) -> tuple[str, str]:
    code, quote = m["個股代號"], m["逐字稿原句"]
    names = [n for n, _ in longer_names(code)]
    if not names or not any(has_name(n, plain(quote)) for n in names):
        # 名稱被空格斷開，而且分不出是哪一家（「台塑 化工股」）
        return ("人工確認", "") if any(n in norm(quote) for n in names) else ("", "")
    other = longer_company(code, quote)
    if other and not mentions_any(code, record_keys(m), quote):
        return "改", other
    return "人工確認", other


def merge_same(ms: list[dict]) -> list[dict]:
    """代號、原句、看法都相同的合併成一筆：留資訊較完整的，把另一筆的主題併進去；「無法辨識」要名稱也相同才算同一家"""
    groups = {}
    for m in ms:
        who = norm(m["個股名稱"]) if m["個股代號"] == "無法辨識" else ""
        groups.setdefault((m["個股代號"], who, m["逐字稿原句"], m["看法"]), []).append(m)
    out = []
    for g in groups.values():
        best = max(g, key=lambda m: ((m["期間"] != "沒說") + (m["說話者"] != "無法判斷") + bool(m["主題或產業"]), len(m["講者說法"])))
        if len(g) > 1:
            topic = best["主題或產業"]
            for m in g:
                for part in re.split(r"[、，,/；;]", m["主題或產業"]):
                    if part.strip() and part.strip() not in topic:
                        topic = f"{topic}、{part.strip()}" if topic else part.strip()
            best = best | {"主題或產業": topic}
        out.append(best)
    return out


def resolve(name: str, code: str, market: str, transcript_norm: str) -> tuple[str, str, str]:
    """→（代號, 正式名稱, 市場）；對不到就（"無法辨識", 講者說法, 市場）"""
    tw, idx = ground.tw_stocks(), tw_name_index()
    n, c = norm(name), (code or "").strip().upper()
    a = alias_table()
    fixed = norm(core.apply_fixes(name)[0])  # 詞彙表的誤聽修正（只用來查代號，講者說法與原句維持原樣）
    for k in (n, fixed):
        if k in a["tw"] and a["tw"][k] in tw:
            return a["tw"][k], tw[a["tw"][k]]["name"], "台股"
        if k in a["us"]:
            us = us_tickers()
            t = a["us"][k]
            if t in us:
                return t, f"{name}（{us[t]}）", "美股"
        if k in a["other"]:
            _, t, mk = a["other"][k]
            return t, name, mk
    if fixed != n and fixed in idx:
        return idx[fixed], tw[idx[fixed]]["name"], "台股"
    m = re.match(r"^(\d{4,6}[A-Z]?)(.*)$", n)  # 「2330台積電」
    if m and not c:
        c, n = m.group(1), m.group(2)
    if c in tw:
        if n not in idx and longer_company(c, n):  # 「統一超商」給了 1216 → 其實是 2912 統一超
            c = longer_company(c, n)
        official = norm(tw[c]["name"])
        if not n or n == norm(c) or n == official or official.startswith(n) or mask_longer(c, n).startswith(official):
            return c, tw[c]["name"], "台股"
    if n in idx:
        cc = idx[n]
        return cc, tw[cc]["name"], "台股"
    us = us_tickers()
    for alias, (t, mk) in OTHER_ALIAS.items():
        if norm(alias) == n:
            return t, alias, mk
    for alias, t in US_ALIAS.items():
        if norm(alias) == n:
            return t, f"{name}（{us.get(t.replace('.', '-'), us.get(t, t))}）", "美股"
    if c and re.fullmatch(r"[A-Z]{1,5}(\.[A-Z])?", c) and c in us and norm(c) in transcript_norm:
        return c, f"{name}（{us[c]}）" if n != norm(c) else us[c], "美股"
    if re.fullmatch(r"[A-Z]{1,5}", n) and n in us and n in transcript_norm and len(n) >= 2:  # 講者直接說美股代號（TSM、AMD）
        return n, f"{name}（{us[n]}）", "美股"
    if re.fullmatch(r"[A-Z0-9&]{3,}", n):  # 講者說英文公司名：對 SEC 正式名稱（去掉 Inc. 等字尾）
        t = us_name_index().get(n)
        if t:
            return t, f"{name}（{us[t]}）", "美股"
    return "無法辨識", name, market or "其他"


CHECK_SYS = """你是財經節目的資料整理員。以下是《{channel}》一集節目逐字稿的片段（每行開頭是時間碼），
名單比對發現裡面出現「{name}」。本集主持人：{hosts}；來賓：{guests}。
請判斷這裡的「{name}」是不是在談論這家公司／這檔股票或 ETF 本身（股價、營運、產業、投資看法、商業比較）。
以下都不算：一般用語、地名、人名；只是把它當工具或平台（例如「在網飛上可以看」「追蹤我們的臉書」「用 Google 查」）；廣告業配裡的產品介紹。
只輸出 JSON：{{"is_company": true 或 false, "view": "看好|看壞|中性", "horizon": "短線|中期|長期|沒說",
"topic": "相關主題或產業", "speaker": "說的人", "quote": "提到它的那一句逐字稿原文（逐字複製）", "time": "mm:ss"}}"""


PRODUCT_RE = re.compile(
    r"^(?:[A-Z]{1,3}\s?\d{2,4}[A-Z]?(?:\s?[A-Z])?|.*(?:系列|SERIES|晶片|架構|製程|封裝|平台|模型)|CO\s?[AW]\s?[OA]\s?S.*|KOAS.*|COEUS.*|COAS.*|"
    r"HOPPER|BLACKWELL|RUBIN|VERA|AMPERE|GRACE|IPHONE|IPAD|CHATGPT|GPT\S*|GEMINI|CLAUDE|COPILOT|HBM\d?E?|CPO|ASIC|GPU|CPU|TPU|NPU|LPU|"
    r"INTERPOSER|INTERPULSE|AI|PC|NB|DRAM|NAND|SSD)$", re.I)


def looks_like_product(name: str) -> bool:
    """對不到代號、而且長得像產品／技術／型號的名稱（B200A、CoWoS、Hopper、H Series）"""
    return bool(PRODUCT_RE.match(norm(name)) or PRODUCT_RE.match((name or "").strip().upper()))


def dict_candidates(text: str) -> list[str]:
    """逐字稿裡出現的台股正式名稱、美股常見名稱、用數字講的代號（字典比對；2 字的常用詞要有股票相關字眼）"""
    t = core.to_trad(text, phrases=False).replace("臺", "台")
    tight = re.sub(r"\s", "", t)
    found = []
    for code in re.findall(r"(?<![\d.])(00\d{2,4}[A-Z]?|[1-9]\d{3})(?![\d.%％年月日號點萬億元塊])", t):
        info = ground.tw_stocks().get(code)
        if info and (code.startswith("00") or re.search(rf"{code}.{{0,3}}{re.escape(info['name'][:2])}|{re.escape(info['name'][:2])}.{{0,3}}{code}", t)):
            lab = f"{code} {info['name']}"
            if lab not in found:
                found.append(lab)
    for code, v in ground.tw_stocks().items():
        nm = v["name"].replace("臺", "台")
        if len(nm) < 2 or nm in AMBIG or v.get("type", "").startswith("ETF_BOND"):
            continue
        if nm in found:
            continue
        if nm not in t and not (len(nm) >= 4 and nm in tight and any(len(w.split()[-1]) >= 2 for w in spaced(nm, t)[0])):
            continue  # 中間有空格的，前後都至少兩個字才列入（「長榮 航太」；「台灣 大盤」不是台灣大）
        tm = mask_longer(code, t)
        if not has_name(nm, tm):
            continue
        if len(nm) == 2 and not re.search(rf"{re.escape(nm)}.{{0,6}}(股|檔|公司|營收|股價|漲|跌|EPS|財報|法說|訂單|毛利)|(股票|個股|這檔|這家).{{0,4}}{re.escape(nm)}", tm):
            continue  # 兩個字的名稱常是一般用語（世界、全家），前後要有股票相關字眼才算
        found.append(nm)
    for alias in [*US_ALIAS, *OTHER_ALIAS]:
        if len(alias) >= 2 and alias in t and alias not in found:
            found.append(alias)
    return found


def parse_json(s: str, kind: str):
    s = core.strip_think(s)
    s = re.sub(r"^```(?:json)?|```$", "", s.strip(), flags=re.M)
    a, b = (s.find("["), s.rfind("]")) if kind == "list" else (s.find("{"), s.rfind("}"))
    if a < 0 or b < a:
        return [] if kind == "list" else {}
    frag = re.sub(r",\s*([\]}])", r"\1", s[a:b + 1])
    try:
        return json.loads(frag)
    except Exception:
        return [] if kind == "list" else {}


class Locator:
    """在逐字稿裡找原文：回傳（實際的逐字稿句子, 時間秒）；找不到回 None"""

    def __init__(self, segs: list[dict]):
        self.segs = segs
        self.normed = [norm(s.get("text", "")) for s in segs]
        self.joined, self.owner = "", []
        for i, t in enumerate(self.normed):
            self.joined += t
            self.owner += [i] * len(t)

    def find(self, quote: str, hint_sec: float | None = None):
        q = norm(quote)
        if len(q) < 4:
            return None
        pos = self.joined.find(q)
        if pos < 0 and len(q) > 12:  # 只差頭尾幾個字
            for cut in (q[2:-2], q[:len(q) * 2 // 3], q[len(q) // 3:]):
                if len(cut) >= 8:
                    pos = self.joined.find(cut)
                    if pos >= 0:
                        q = cut
                        break
        if pos >= 0:
            a, b = self.owner[pos], self.owner[min(pos + len(q) - 1, len(self.owner) - 1)]
            return "".join(s["text"].strip() for s in self.segs[a:b + 1]), self.segs[a]["start"]
        best, best_r = None, 0.0  # 模糊比對：AI 改了幾個字
        for i in range(len(self.segs)):
            if hint_sec is not None and abs(self.segs[i]["start"] - hint_sec) > 180:
                continue
            for span in (1, 2, 3):
                cand = "".join(self.normed[i:i + span])
                if not cand:
                    continue
                r = difflib.SequenceMatcher(None, q, cand).ratio()
                if r > best_r:
                    best_r, best = r, (i, span)
        if best and best_r >= 0.75:
            i, span = best
            return "".join(s["text"].strip() for s in self.segs[i:i + span]), self.segs[i]["start"]
        return None


def trim_quote(seg_text: str, name: str, ai_quote: str, code: str = "", limit: int = 120) -> str:
    """逐字稿一段太長時，只留提到這家公司的那一句（前後以空白、標點切開，原文不改字）"""
    t = seg_text.strip()
    if len(t) <= limit:
        return t
    pieces = re.split(r"(?<=[\s，。！？；,!?;])", t)
    tt = core.to_trad(t, phrases=False)
    nt = core.to_trad(name, phrases=False)
    pos = mask_longer(code, tt).find(nt) if name else -1
    if pos < 0 and ai_quote:
        q = norm(ai_quote)[:6]
        pos = next((i for i in range(len(t)) if norm(t[i:i + 12]).startswith(q)), -1) if q else -1
    if pos < 0:
        return t[:limit * 2]
    out, start = "", 0
    for p in pieces:
        end = start + len(p)
        if end > pos - 50 and start < pos + 80:
            out += p
        start = end
    out = out.strip()
    return out if len(out) <= limit * 2 else out[:limit * 2]


def chunk_lines(segs: list[dict], size: int) -> list[str]:
    chunks, cur, n = [], [], 0
    for s in segs:
        ln = f"[{core.fmt_ts(s['start'])}] {s.get('text', '').strip()}"
        if cur and n + len(ln) > size:
            chunks.append("\n".join(cur))
            cur, n = [], 0
        cur.append(ln)
        n += len(ln) + 1
    if cur:
        chunks.append("\n".join(cur))
    return chunks


def category_of(info: dict) -> dict | None:
    ch = next((c for c in watch.STATE.get("channels", []) if c["id"] == info.get("channel_id")), None)
    return watch.get_cat(ch.get("category", "")) if ch else None


def is_strict(info: dict) -> bool:
    cat = category_of(info)
    return bool(cat and cat.get("strict"))


def people(job, llm, channel: str, title: str, segs: list[dict], hosts: list[str]) -> dict:
    lines = [f"[{core.fmt_ts(s['start'])}] {s.get('text', '').strip()}" for s in segs]
    head = "\n".join(lines)[:2500]
    tail = "\n".join(lines)[-1200:]
    kw = [i for i, s in enumerate(segs) if re.search(r"贊助|業配|合作|廣告|感謝.{0,8}支持|本集由|工商|置入|優惠碼|折扣碼", s.get("text", ""))]
    ctx = []
    for i in kw[:12]:
        ctx.append("\n".join(lines[max(0, i - 1): i + 2]))
    user = (f"節目：{channel}\n集數標題：{title}\n\n【開頭】\n{head}\n\n【結尾】\n{tail}\n\n"
            f"【含贊助／合作字眼的段落】\n" + ("\n---\n".join(ctx) if ctx else "（沒有）"))
    r = parse_json(llm.chat(PEOPLE_SYS.format(channel=channel, hosts="、".join(hosts) or "不知道"), user, num_ctx=16384), "dict")
    text_all = title + "".join(s.get("text", "") for s in segs)
    hs = [h for h in (r.get("主持人") or []) if isinstance(h, str) and h.strip() and (h in text_all or h in hosts)]
    generic = {"主持人", "來賓", "聽眾", "觀眾", "大家", "我", "無", "不知道", "未知"}
    gs = [g for g in (r.get("來賓") or []) if isinstance(g, str) and g.strip() and g not in generic and g in text_all and g not in hs]
    hs = [h for h in hs if h not in generic or not hosts]
    hs = list(dict.fromkeys(hosts + hs)) or ["主持人"]
    sponsored, basis = r.get("業配或付費合作", "否"), (r.get("依據") or "").strip()
    if sponsored == "是":
        hit = Locator(segs).find(basis) if basis else None
        if hit:
            basis = f"[{core.fmt_ts(hit[1])}] {hit[0]}"
        else:
            sponsored, basis = "無法確認", "AI 判斷為業配，但依據的原文在逐字稿裡找不到"
    elif sponsored != "否":
        sponsored = "無法確認"
    return {"主持人": hs, "來賓": gs, "業配或付費合作": sponsored, "業配依據": basis,
            "說明": (r.get("說明") or "").strip(), "有廣告或贊助字眼的段落": len(kw)}


AD_WORDS = re.compile(r"贊助|業配|本集節目由|合作夥伴|優惠碼|折扣碼|專屬連結|資訊欄|下方連結|置入|合作廠商|免費試用|限時優惠|開戶禮|"
                      r"立即下載|立即註冊|首購|好禮|活動期間|點擊連結|優惠方案|專屬優惠")


def ad_windows(segs: list[dict]) -> list[tuple[float, float]]:
    """逐字稿裡的廣告業配段落（有業配關鍵字的句子前 30 秒到後 45 秒，相鄰的合併）"""
    w = []
    for s_ in segs:
        if AD_WORDS.search(core.to_trad(s_.get("text", ""), phrases=False)):
            a, b = s_["start"] - 30, s_.get("end", s_["start"]) + 45
            if w and a <= w[-1][1]:
                w[-1] = (w[-1][0], max(w[-1][1], b))
            else:
                w.append((a, b))
    return w


# 台股簡稱是一般用語、或和外國公司同名：原句要有代號或股票字眼才算（財經節目裡幾乎都指公司的簡稱不列入）
REAL_CO = {"國泰", "富邦", "新光", "台新", "永豐", "元大", "中信", "宏達", "東元", "南亞", "台橡", "國喬", "大亞", "華新", "上銀",
           "中鋼", "台積", "中保", "台光", "長榮", "可成", "王品", "創意", "達新", "力麗", "大成", "大華"}
AMBIG = (COMMON_WORDS - REAL_CO) | {
    "數字", "大量", "世界", "全家", "地球", "創意", "典範", "卓越", "傳奇", "互動", "幸福", "無敵", "必應", "樂意", "安心", "全新",
    "精確", "進階", "至上", "時報", "鳳凰", "雄獅", "欣欣", "尖點", "是方", "有益", "生合", "由田", "豆府", "辣椒", "橘子", "合一",
    "合作", "聯合", "大眾", "華夏", "太極", "太子", "大樹", "大田", "大山", "大江", "大洋", "大中", "大立", "新華", "新建", "華東",
    "東洋", "冠軍", "六角", "六福", "五福", "綠意", "綠電", "春雨", "秋雨", "霹靂", "雙喜", "遠見", "興農", "農林", "正德", "勝一",
    "百一", "加高", "明安", "安國", "恆大", "佳能", "大塚", "花王", "力士", "天仁", "鄉林", "王品", "長榮",
    "嘉實", "宏觀", "實威", "全國", "全台", "南光", "高興", "精華", "光明", "建國", "信義", "正道", "達新", "力麗", "億泰",
    "神數", "穩得", "公準", "國統", "健康", "金寶", "統領", "家登", "得力", "必應", "常廣", "海光", "萬在", "日友", "明係"}
AMBIG -= REAL_CO
STOCK_CTX = r"(股價|股票|這檔|這家|公司|漲停|跌停|營收|EPS|法說|財報|毛利|的股|\d{4})"


def has_stock_context(name: str, quote: str, code: str) -> bool:
    q = core.to_trad(quote, phrases=False).replace("臺", "台")
    if code and code in q:
        return True
    return bool(re.search(rf"{re.escape(name)}.{{0,4}}{STOCK_CTX}|{STOCK_CTX}.{{0,4}}{re.escape(name)}", q))


VIEW_SYS = """你是財經節目的資料整理員，負責核對「看法」標記。以下每一筆都是《{channel}》{date} 這一集裡被標成看好或看壞的點名，
附上原句和前後文。本集主持人：{hosts}；來賓：{guests}。
請逐筆判斷：「原句」本身是不是主持人或來賓「自己對這家公司未來」的明確看法？（只看原句裡寫出來的；要靠前後文才看得出方向的，算不是）
以下都不算：描述過去或當天已發生的漲跌；唸聽眾來信、提問或留言；引述分析師、外資、網友或其他人的說法；廣告業配。
也不算：描述近期走勢或現況（例如「某某最近非常強勢」「這陣子很弱」）；把某個事件當觀察點或待確認事項（例如「法說會是個 checkpoint」「要看下一季財報」）；
只報過去的成績數字（例如「EPS 年增三成」「營收創新高」「去年跌了兩成」）；引述外資、投信、分析師、券商報告、新聞的說法或目標價；
描述散戶、法人或資金的買賣動向（例如「散戶都在買」「外資大賣」）；原句只有半句、看不出方向。
必須是講者明確表態這家公司之後會好或會不好、值得買或該避開，才算對未來的看法。
也不算：只說「不受影響」「影響不大」（不受影響不等於看好）；介紹公司業務；描述今天或當下的盤勢、氣勢（「還是很強勢」「勢頭蓋過」）；
預測資金會買什麼（「第一支買的很可能是某某」）；引述公司自己的說法；假設情境（「如果…就會…」）；沒有方向的評論。

判斷原則：只有講者用自己的話，對這家公司「未來」的股價、獲利或訂單明確表態，才算。
算的例子：「資本支出都在上調，對台積電會有進一步的獲利貢獻」「台積電即將會吃下大部分高階製程的訂單」「不如多買幾張台積電股票」
「我們不能夠期待台積電一直賺錢」（看壞）。
不算的例子：「廣達元月份營收創歷史新高」「台積電是出口導向，所以不會直接影響」「鴻海第三季稅後淨利 576 億，公司也說 AI 伺服器最強勁」
「開始構地、做出租宅、酒店式公寓」「台積電還是很強勢，也沒有崩」「回補時第一支買的很可能是台積電」「請中華電信把 AI 當成賺錢工具」
「台積電出貨就結束了，股價當然會回跌」（假設情境）「聯發科的勢頭把博通蓋過去」。

只輸出 JSON 陣列，每筆：{{"i": 編號, "future_view": true 或 false, "view": "看好|看壞|中性",
"type": "對未來的看法|已發生的數字或走勢|不受影響|業務介紹|資金動向|引述他人|假設情境|聽眾來信|業配|其他",
"stance": "原句中表態未來的那幾個字（逐字複製；future_view 為 false 時留空）"}}"""


QUOTE_OTHERS = re.compile(r"(外資|投信|自營商|法人|分析師|券商|報告|研調|新聞|媒體|大摩|小摩|高盛|摩根|美銀|花旗|瑞銀|野村|里昂|麥格理|網友)"
                          r".{0,12}(看好|看壞|看多|看空|調升|調降|上調|下調|喊|目標價|認為|表示|指出|預估|評等|買進|賣出)")
FUTURE_MARK = re.compile(r"(會|將|即將|可望|有望|預期|未來|明年|接下來|之後|後續|應該|看好|看壞|看多|看空|值得|建議|不如|買進|多買|賣掉|避開|"
                         r"催化|吃下|期待|風險|小心|成長|衰退|受惠|受害|下修|上修|機會|壓力)")
VIEW_DENY = re.compile(r"(不會(直接)?(受到)?影響|沒有(什麼)?影響|不受影響|影響不大|創(下)?(歷史)?新高|營收\s*[\d一二三四五六七八九十兩]|稅後淨利|EPS|年增|月增|"
                       r"年月雙增|還是很強|很強勢|勢頭|第一(支|檔)買|如果|假設|萬一|很不幸|終究|一場空|優勢還|現在的優勢|"
                       r"(大家|市場|很多人|多數人|法人|外界)(還是|都|也)?(非常|很)?(看好|看壞|看多|看空)|預估|预估|估計)")
RETAIL_FLOW = re.compile(r"(散戶|韭菜|很多人|資金|外資|投信|法人).{0,8}(都在|狂|搶|一直|持續)?.{0,3}(買|賣|追|搶進|進場|出場|加碼|減碼|買超|賣超)")


def verify_views(llm, mentions: list[dict], segs: list[dict], channel: str, date: str, who: dict) -> int:
    """看好／看壞的點名逐筆回頭核對；不是主持人或來賓對未來的看法 → 改成中性。回傳改動筆數"""
    changed = 0
    for m in mentions:  # 明顯是引述他人或描述買賣動向的，不用問模型直接改中性
        q = core.to_trad(m["逐字稿原句"], phrases=False)
        if m["看法"] in ("看好", "看壞") and (QUOTE_OTHERS.search(q) or RETAIL_FLOW.search(q) or VIEW_DENY.search(q)
                                             or not FUTURE_MARK.search(q)):
            m["看法"] = "中性"
            changed += 1
    idx = [k for k, m in enumerate(mentions) if m["看法"] in ("看好", "看壞")]
    starts = [s_["start"] for s_ in segs]
    for b in range(0, len(idx), 12):
        part = idx[b:b + 12]
        lines = []
        for n, k in enumerate(part):
            m = mentions[k]
            j = max(0, min(len(segs) - 1, sum(1 for t in starts if t <= m["時間秒"]) - 1))
            ctx = "".join(segs[x].get("text", "").strip() for x in range(max(0, j - 2), min(len(segs), j + 3)))
            lines.append(f"{n}. 公司：{m['講者說法']}｜標記：{m['看法']}｜說話者：{m['說話者']}\n原句：{m['逐字稿原句']}\n前後文：{ctx}")
        r = parse_json(llm.chat(VIEW_SYS.format(channel=channel, date=date, hosts="、".join(who["主持人"]) or "無",
                                                guests="、".join(who["來賓"]) or "無"), "\n\n".join(lines), num_ctx=16384), "list")
        ok = {}
        for x in r:
            if isinstance(x, dict) and isinstance(x.get("i"), int) and 0 <= x["i"] < len(part):
                ok[x["i"]] = x
        for n, k in enumerate(part):
            x = ok.get(n)
            m = mentions[k]
            if x is None:  # 核對失敗：保守改成中性
                m["看法"] = "中性"
                changed += 1
            elif x.get("future_view") is not True or x.get("type") not in (None, "對未來的看法"):
                m["看法"] = "中性"
                changed += 1
            elif not (str(x.get("stance") or "").strip() and norm(str(x["stance"])) in norm(m["逐字稿原句"])):
                m["看法"] = "中性"  # 說不出原句裡哪幾個字在表態未來 → 不算
                changed += 1
            elif x.get("view") in ("看好", "看壞") and x["view"] != m["看法"]:
                m["看法"] = x["view"]
                changed += 1
    return changed


_pool = None


def _cand_pool() -> tuple[list, list]:
    """候選比對用的名稱表：（中文名表, 英文名表），每筆（正規化名稱, 代號, 正式名稱）"""
    global _pool
    if _pool is None:
        cjk, lat = [], []
        tw, us = ground.tw_stocks(), us_tickers()
        for c, v in tw.items():
            if not v.get("type", "").startswith("ETF_BOND"):
                cjk.append((norm(v["name"]).rstrip("*"), c, v["name"]))
        for k, t in us_name_index().items():
            lat.append((k, t, us.get(t, t)))
        a = alias_table()
        for k, c in a["tw"].items():
            if c in tw:
                (lat if re.fullmatch(r"[A-Z0-9 .&-]+", k) else cjk).append((k, c, tw[c]["name"]))
        for k, t in a["us"].items():
            (lat if re.fullmatch(r"[A-Z0-9 .&-]+", k) else cjk).append((k, t, us.get(t, t)))
        for k, (orig, t, mk) in a["other"].items():
            (lat if re.fullmatch(r"[A-Z0-9 .&-]+", k) else cjk).append((k, t, orig))
        for k, t in US_ALIAS.items():
            (lat if re.fullmatch(r"[A-Za-z0-9 .&-]+", k) else cjk).append((norm(k), t, us.get(t, t)))
        for k, (t, mk) in OTHER_ALIAS.items():
            (lat if re.fullmatch(r"[A-Za-z0-9 .&-]+", k) else cjk).append((norm(k), t, k))
        _pool = (cjk, lat)
    return _pool


def candidates(name: str, limit: int = 3) -> list[dict]:
    """對不到代號時：最多 3 個相近的正式股票（代號、名稱、相近程度 0～1），依相近程度排序；不會拿來當代號"""
    import difflib
    n = norm(name)
    if len(n) < 2:
        return []
    cjk, lat = _cand_pool()
    latin = bool(re.fullmatch(r"[A-Z0-9 .&-]+", n))
    pool = lat if latin else cjk
    cut = 0.8 if latin else 0.5
    best = {}
    sm = difflib.SequenceMatcher(None, "", n)
    for k, code, official in pool:
        if not k or (not latin and not set(k) & set(n)):
            continue
        sm.set_seq1(k)
        if sm.real_quick_ratio() < cut or sm.quick_ratio() < cut:
            continue
        r = sm.ratio()
        if not latin and (k.startswith(n) or n.startswith(k)) and min(len(k), len(n)) >= 2:
            r = max(r, 0.6 + 0.1 * min(len(k), len(n)) / max(len(k), len(n)))
        if r >= cut and r > best.get(code, (0,))[0]:
            best[code] = (r, official)
    out = sorted(best.items(), key=lambda kv: (-kv[1][0], kv[0]))[:limit]
    return [{"代號": c, "名稱": o.rstrip("*"), "相近程度": round(r, 2)} for c, (r, o) in out]


def code_names(code: str) -> set[str]:
    """同一個代號的各種說法（中文名、英文名、同義詞），正規化後，用來確認原句真的提到這家公司"""
    if not code or code == "無法辨識":
        return set()
    out = {norm(k) for k, v in US_ALIAS.items() if v == code}
    out |= {norm(k) for k, v in OTHER_ALIAS.items() if v[0] == code}
    a = alias_table()
    out |= {k for k, v in a["tw"].items() if v == code} | {k for k, v in a["us"].items() if v == code}
    out |= {k for k, v in a["other"].items() if v[1] == code}
    out |= {k for k, v in us_name_index().items() if v == code}
    tw = ground.tw_stocks().get(code)
    if tw:
        out.add(norm(tw["name"]).rstrip("*"))
    return {k for k in out if len(k) >= 2}


def extract(job, llm, info: dict, segs: list[dict], p0: float = 0.9, p1: float = 0.99) -> dict:
    channel, title = info.get("channel", ""), info.get("title", "")
    pub = float(info.get("published") or 0)
    date = core.local_date(pub)
    hosts = config.personal("hosts").get(channel, [])
    job.say("點名紀錄：判斷主持人、來賓與是否業配", "點名紀錄", p0)
    who = people(job, llm, channel, title, segs, hosts)
    loc = Locator(segs)
    tnorm = loc.joined
    size = 2000 if job.settings.backend == "ollama" else 12000
    chunks = chunk_lines(segs, size)
    raw, picked, dropped, unresolved = [], {}, [], 0
    ads = ad_windows(segs)

    def ad_flag(sec: float) -> str:
        """只有落在廣告業配段落的那一句才標業配；整集業配與否另記在集數欄位"""
        if not any(a <= sec <= b for a, b in ads):
            return "否"
        return "是" if who["業配或付費合作"] == "是" else "無法確認"
    for i, ch in enumerate(chunks):
        job.say(f"點名紀錄：第 {i + 1}/{len(chunks)} 段", f"點名紀錄 {i + 1}/{len(chunks)}",
                p0 + (p1 - p0) * (0.1 + 0.85 * i / max(len(chunks), 1)))
        cands = dict_candidates(ch)
        user = ch + ("\n\n（名單比對：這段可能提到的公司 → " + "、".join(cands) +
                     "。請逐一確認是否真的在講這家公司，是的話也要列出）" if cands else "")
        items = parse_json(llm.chat(MENTION_SYS.format(channel=channel, date=date, hosts="、".join(who["主持人"]),
                                                       guests="、".join(who["來賓"]) or "無"), user, num_ctx=16384), "list")
        raw += [x for x in items if isinstance(x, dict)]
    # 名單比對到、但 AI 沒列出的公司：逐一回頭確認（中小型股、只講一句的不漏）
    listed = {norm(str(x.get("name") or "")) for x in raw} | {norm(str(x.get("code") or "")) for x in raw}
    official = set()
    for x in raw:
        c, o, _ = resolve(str(x.get("name") or ""), str(x.get("code") or ""), "", tnorm)
        if c != "無法辨識":
            official |= {norm(c), norm(o.split("（")[0])}
    trad_segs = [core.to_trad(s_.get("text", ""), phrases=False).replace("臺", "台") for s_ in segs]
    missing = []
    for cand in dict_candidates("\n".join(s_.get("text", "") for s_ in segs)):
        parts = cand.split(" ", 1)
        keys = {norm(p_) for p_ in parts}
        if keys & (listed | official):
            continue
        missing.append(cand)
    for k, cand in enumerate(missing[:40]):
        parts = cand.split(" ", 1)
        cc = parts[0] if len(parts) > 1 else tw_name_index().get(norm(cand), "")
        hits = [i for i, t_ in enumerate(trad_segs) if any(has_name(p_, mask_longer(cc, t_)) for p_ in parts)]
        if not hits:
            continue
        job.say(f"點名紀錄：確認名單比對到的「{cand}」", f"點名確認 {k + 1}/{len(missing)}", p1 - 0.02)
        ctx = []
        for i in hits[:3]:
            ctx += [f"[{core.fmt_ts(segs[j]['start'])}] {segs[j].get('text', '').strip()}" for j in range(max(0, i - 1), min(len(segs), i + 2))]
        name_ = parts[-1] if len(parts) > 1 else parts[0]
        r = parse_json(llm.chat(CHECK_SYS.format(channel=channel, name=name_, hosts="、".join(who["主持人"]),
                                                 guests="、".join(who["來賓"]) or "無"),
                                "\n".join(dict.fromkeys(ctx)), num_ctx=8192), "dict")
        if r.get("is_company") is True:
            mk = "美股" if name_ in US_ALIAS else OTHER_ALIAS[name_][1] if name_ in OTHER_ALIAS else "台股"
            said = next((p_ for p_ in parts if any(p_ in trad_segs[i] for i in hits)), name_)  # 講者實際說的寫法
            raw.append(dict(r, name=said, code=parts[0] if len(parts) > 1 else "", market=mk))
    for x in raw:
        name = str(x.get("name") or "").strip() or str(x.get("code") or "").strip()
        if not name:
            dropped.append({"name": "", "quote": x.get("quote", ""), "原因": "AI 沒有給公司名稱"})
            continue
        hint = None
        try:
            hint = core.parse_ts(str(x.get("time") or ""))
        except Exception:
            pass
        hit = loc.find(str(x.get("quote") or ""), hint)
        if not hit:
            dropped.append({"name": name, "quote": x.get("quote", ""), "原因": "原文在逐字稿裡找不到"})
            continue
        quote, sec = hit
        code, official, market = resolve(name, str(x.get("code") or ""), str(x.get("market") or ""), tnorm)
        keys = {k for k in (norm(name), norm(official.split("（")[0]), norm(code) if code != "無法辨識" else "") if len(k) >= 2}
        keys |= code_names(code)

        def says(t: str) -> bool:
            return mentions_any(code, keys, t)

        said = name
        other = "" if says(quote) else longer_company(code, quote)
        if other:  # AI 寫「華新」，但原句講的是「華新科」：代號和名稱改成華新科
            code, official = other, ground.tw_stocks()[other]["name"]
            name = official
        elif not says(quote):
            # 原句裡沒有這家公司：改用前後兩句內真的提到它的那一句，都沒有就不記
            j = max(0, sum(1 for s_ in segs if s_["start"] <= sec) - 1)
            near = [segs[x_] for x_ in sorted(range(max(0, j - 2), min(len(segs), j + 3)), key=lambda x_: abs(x_ - j))]
            alt = next((s_ for s_ in near if says(s_.get("text", ""))), None)
            if not alt:
                dropped.append({"name": name, "quote": quote, "原因": "原句與前後兩句都沒有提到這家公司"})
                continue
            quote, sec = alt.get("text", "").strip(), alt["start"]
        quote = trim_quote(quote, name, str(x.get("quote") or ""), code)
        short = official.split("（")[0]
        if code != "無法辨識" and market == "台股" and norm(name) in AMBIG and not has_stock_context(name, quote, code):
            dropped.append({"name": name, "quote": quote, "原因": f"「{name}」是一般用語或和外國公司同名，原句沒有股票脈絡"})
            continue
        why = not_company(name)
        if why:
            dropped.append({"name": name, "quote": quote, "原因": why})
            continue
        if code == "無法辨識" and looks_like_product(name):
            dropped.append({"name": name, "quote": quote, "原因": "看起來是產品、技術或型號，不是公司"})
            continue
        if code == "無法辨識":
            unresolved += 1
        view = x.get("view") if x.get("view") in VIEWS else "中性"
        horizon = x.get("horizon") if x.get("horizon") in HORIZONS else "沒說"
        spk = str(x.get("speaker") or "").strip()
        if spk not in who["主持人"] + who["來賓"]:
            spk = who["主持人"][0] if len(who["主持人"]) == 1 and not who["來賓"] else "無法判斷"
        key = (code if code != "無法辨識" else norm(name), view)
        if key in picked:
            continue
        # 對不到代號：代號標「無法辨識」，名稱保留講者在逐字稿裡的原始說法（簡稱、英文名），不留空
        extra = {"候選名稱": candidates(name)} if code == "無法辨識" else {}
        picked[key] = {"個股代號": code, "個股名稱": official if code != "無法辨識" else name, "講者說法": said, "市場": market,
                       "主題或產業": str(x.get("topic") or "").strip(), "看法": view, "期間": horizon,
                       "說話者": spk, "是否業配": ad_flag(sec), "逐字稿原句": quote,
                       "影片時間點": core.fmt_ts(sec), "時間秒": round(sec, 1), **extra}
    mentions = sorted(picked.values(), key=lambda m: m["時間秒"])
    if mentions:
        job.say("點名紀錄：核對看好／看壞是否為對未來的看法", "核對看法", p1 - 0.01)
        view_fixed = verify_views(llm, mentions, segs, channel, date, who)
    else:
        view_fixed = 0
    mentions = merge_same(mentions)  # 看法核對後可能變成同代號、同原句、同看法
    unresolved = sum(m["個股代號"] == "無法辨識" for m in mentions)
    st = job.settings
    return {
        "id": job.video_id, "頻道": channel, "集數標題": title,
        "原始發布時間": time.strftime("%Y-%m-%d %H:%M", time.localtime(pub)) + "（台北時間）" if pub else "",
        "發布時段": session_of(pub) if pub else "",
        "主持人": who["主持人"], "來賓": who["來賓"],
        "業配或付費合作": who["業配或付費合作"], "業配依據": who["業配依據"], "業配說明": who["說明"],
        "點名清單": mentions,
        "統計": {"點名": len(mentions), "代號無法辨識": unresolved, "AI 列出但未通過出處核對": len(dropped),
               "看法核對後改為中性或修正": view_fixed},
        "未通過核對": dropped[:50],
        "紀錄產生時間": time.strftime("%Y-%m-%d %H:%M:%S"),
        "模型名稱": f"{ {'ollama': '本地 Ollama', 'claude': 'Claude', 'codex': 'Codex'}.get(st.backend, st.backend)} {st.model or ''}".strip(),
        "當時整理或事後回補": "事後回補" if (st.backfill or (pub and time.time() - pub > 2 * 86400)) else "當時整理",
    }


def day_file(cat_name: str, date: str) -> Path:
    return report.cat_dir(cat_name) / DIR / f"{date}.json"


def save_episode(cat_name: str, date: str, entry: dict) -> Path:
    """把一集的點名紀錄寫進當天的檔案；當天檔案已存在就把舊版存到 舊版/，版本 +1"""
    f = day_file(cat_name, date)
    with LOCK:
        f.parent.mkdir(parents=True, exist_ok=True)
        prev = core.read_json(f) if f.exists() else None
        version = (prev.get("版本", 1) + 1) if prev else 1
        if prev:
            od = f.parent / OLD
            od.mkdir(exist_ok=True)
            core.write_atomic(od / f"{date}_第{version - 1}版.json", json.dumps(prev, ensure_ascii=False, indent=1))
        eps = [e for e in (prev or {}).get("集數", []) if e.get("id") != entry["id"]] + [entry]
        eps.sort(key=lambda e: e.get("原始發布時間", ""))
        core.write_atomic(f, json.dumps({
            "日期": date, "分類": cat_name, "版本": version, "更新時間": time.strftime("%Y-%m-%d %H:%M:%S"),
            "集數": eps}, ensure_ascii=False, indent=1))
    return f


def remove_episode(d: Path, cat: dict) -> bool:
    """非市場內容：從當天的點名檔移除這一集（舊版存到 舊版/，版本 +1）。回傳是否有移除"""
    info = core.ensure_video_info(d)
    if not info.get("published"):
        return False
    date = core.local_date(float(info["published"]))
    f = day_file(cat["name"], date)
    vid = core.vid_of(d)
    with LOCK:
        if not f.exists():
            return False
        prev = core.read_json(f)
        eps = [e for e in prev.get("集數", []) if e.get("id") != vid]
        if len(eps) == len(prev.get("集數", [])):
            return False
        version = prev.get("版本", 1) + 1
        od = f.parent / OLD
        od.mkdir(exist_ok=True)
        core.write_atomic(od / f"{date}_第{version - 1}版.json", json.dumps(prev, ensure_ascii=False, indent=1))
        core.write_atomic(f, json.dumps({
            "日期": date, "分類": cat["name"], "版本": version, "更新時間": time.strftime("%Y-%m-%d %H:%M:%S"),
            "集數": eps, **({"移出的非市場集數": prev.get("移出的非市場集數", []) + [vid]})}, ensure_ascii=False, indent=1))
    return True


def run_for_episode(job, out: Path, info: dict, segs: list[dict], llm, result: dict) -> None:
    """core.MENTIONS_HOOK：分析完一集（股票分類）後產生點名紀錄"""
    cat = category_of(info)
    if not cat or not info.get("published"):
        return
    date = core.local_date(float(info["published"]))
    entry = extract(job, llm, info, segs)
    entry["摘要版本"] = result.get("version", 1)
    f = save_episode(cat["name"], date, entry)
    s = entry["統計"]
    job.say(f"點名紀錄：{s['點名']} 筆（代號無法辨識 {s['代號無法辨識']}、未通過出處核對而捨棄 {s['AI 列出但未通過出處核對']}）"
            f"｜{entry['發布時段']}｜業配：{entry['業配或付費合作']} → {f.relative_to(core.OUTPUT)}")


# ------------------------------------------------------------------ 只補點名（已完成的集數）
PREFIX = "mentions:"


def run_job(job) -> None:
    """佇列工作 mentions:<影片 id>：用本機保留的逐字稿補產生點名紀錄（不重新轉錄、不重寫摘要與日報）"""
    with core.job_guard(job):
        vid = job.settings.source[len(PREFIX):]
        d = core.video_dir(vid)
        if not d or not core.fp(d, "result.json").exists():
            raise RuntimeError("找不到這一集的分析結果")
        info = core.ensure_video_info(d)
        if info.get("off_topic"):
            raise RuntimeError("這一集已標成非市場內容（跟交易市場無關），不做點名")
        job.video_id = vid
        job.title = f"點名紀錄｜{info.get('channel', '')}｜{info.get('title') or d.name}"
        cat = category_of(info)
        if not cat or not info.get("published"):
            raise RuntimeError("這一集不屬於任何分類，或沒有發布時間")
        segs = []
        tf = core.fp(d, "transcript.json")
        if tf.exists():
            segs = core.read_json(tf).get("segments", [])
        result = core.read_json(core.fp(d, "result.json"))
        if not segs:
            segs = result.get("segments", [])
        if not segs:
            raise RuntimeError("本機沒有保留逐字稿")
        core.KEEP_WORDS.clear()
        core.KEEP_WORDS.update(core.keep_words_from(info.get("channel", ""), info.get("title", "")))
        job.say(f"用本機逐字稿補產生點名紀錄（{len(segs)} 句，不重新轉錄）", "讀取逐字稿", 0.02)
        llm = core.LLM(job.settings, job)
        entry = extract(job, llm, info, segs, 0.05, 0.98)
        entry["摘要版本"] = result.get("version", 1)
        entry["備註"] = "已完成集數補做：只根據本機逐字稿產生點名，摘要與日報維持原樣"
        date = core.local_date(float(info["published"]))
        f = save_episode(cat["name"], date, entry)
        st = entry["統計"]
        job.status = "done"
        job.say(f"點名 {st['點名']} 筆（代號無法辨識 {st['代號無法辨識']}、未通過出處核對而捨棄 {st['AI 列出但未通過出處核對']}）"
                f"｜業配：{entry['業配或付費合作']} → {f.relative_to(core.OUTPUT)}", "完成", 1.0)


# ------------------------------------------------------------------ 依頻道彙整、進度
PLAN_FILE = core.HERE / "data" / "mentions_plan.json"  # 補點名的集數清單（依順序），用來回報進度


def _all_episodes(cat_name: str = "股票") -> list[dict]:
    d = report.cat_dir(cat_name) / DIR
    eps = []
    for f in sorted(d.glob("????-??-??.json")):
        try:
            eps += core.read_json(f).get("集數", [])
        except Exception:
            pass
    return eps


def channel_has_records(channel: str, cat_name: str = "股票") -> bool:
    return any(e.get("頻道") == channel for e in _all_episodes(cat_name))


def export_channel(channel: str, cat_name: str = "股票") -> Path | None:
    """寫出某頻道全部集數的點名紀錄：_點名資料/依頻道/<頻道>.json 與 .csv（CSV 一列一筆點名，可用 Excel 開）"""
    import csv
    import io
    eps = sorted((e for e in _all_episodes(cat_name) if e.get("頻道") == channel), key=lambda e: e.get("原始發布時間", ""))
    if not eps:
        return None
    out = report.cat_dir(cat_name) / DIR / "依頻道"
    out.mkdir(parents=True, exist_ok=True)
    name = core.safe_name(channel, 40)
    n = sum(len(e.get("點名清單", [])) for e in eps)
    core.write_atomic(out / f"{name}.json", json.dumps({
        "頻道": channel, "分類": cat_name, "集數": len(eps), "點名筆數": n,
        "期間": f"{eps[0].get('原始發布時間', '')[:10]}～{eps[-1].get('原始發布時間', '')[:10]}",
        "紀錄產生時間": time.strftime("%Y-%m-%d %H:%M:%S"), "集數清單": eps}, ensure_ascii=False, indent=1))
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["原始發布時間", "發布時段", "頻道", "集數標題", "業配或付費合作", "個股代號", "個股名稱", "講者說法", "市場",
                "主題或產業", "看法", "期間", "說話者", "是否業配", "影片時間點", "逐字稿原句", "當時整理或事後回補", "模型名稱"])
    for e in eps:
        for m in e.get("點名清單", []):
            w.writerow([e.get("原始發布時間", ""), e.get("發布時段", ""), channel, e.get("集數標題", ""),
                        e.get("業配或付費合作", ""), m["個股代號"], m["個股名稱"], m["講者說法"], m["市場"],
                        m["主題或產業"], m["看法"], m["期間"], m["說話者"], m["是否業配"], m["影片時間點"], m["逐字稿原句"],
                        e.get("當時整理或事後回補", ""), e.get("模型名稱", "")])
    core.write_atomic(out / f"{name}.csv", "\ufeff" + buf.getvalue())
    return out / f"{name}.json"


def progress_text(last: dict | None = None) -> str:
    """補點名進度：第幾集／總集數、各頻道完成數、最後完成的一集"""
    try:
        plan = core.read_json(PLAN_FILE)
    except Exception:
        return ""
    have = {e.get("id") for e in _all_episodes(plan.get("category", "股票"))}
    total = sum(len(v) for v in plan["channels"].values())
    done = sum(1 for v in plan["channels"].values() for vid in v if vid in have)
    lines = [f"點名紀錄補做進度：第 {done}／{total} 集"]
    for ch, vids in plan["channels"].items():
        k = sum(1 for v in vids if v in have)
        lines.append(f"・{ch}：{k}／{len(vids)}" + ("（完成）" if k == len(vids) else ""))
    if last and last.get("title"):
        lines.append(f"最後完成：{last['title'].removeprefix('點名紀錄｜')}（{time.strftime('%m/%d %H:%M', time.localtime(last['t']))}）")
    return "\n".join(lines)


# ------------------------------------------------------------------ 狀態.json ＋ 給其他程式的通知
STATUS_NAME = "狀態.json"
OUTBOX_NAME = "通知待送.json"   # 待送出的通知（config.json 的 personal.outbox 開啟才會寫；讀取的程式送出後標記 sent）
BATCH = 100                      # 每完成 100 集算一批
FIELDS = {
    "每日檔": ["日期", "分類", "版本", "更新時間", "集數"],
    "每一集": ["id", "頻道", "集數標題", "原始發布時間", "發布時段", "主持人", "來賓", "業配或付費合作", "業配依據", "業配說明",
            "點名清單", "統計", "未通過核對", "紀錄產生時間", "模型名稱", "當時整理或事後回補"],
    "每一筆點名": ["個股代號", "個股名稱", "講者說法", "市場", "主題或產業", "看法", "期間", "說話者", "是否業配", "逐字稿原句",
               "影片時間點", "時間秒", "候選名稱（只在個股代號為「無法辨識」時出現：最多 3 筆 {代號, 名稱, 相近程度}，依相近程度排序，沒有就是 []）"],
}


def _status_dir(cat_name: str = "股票") -> Path:
    return report.cat_dir(cat_name) / DIR


def is_trading_day(day: str) -> bool:
    """台股這天有沒有開市；交易日資料沒涵蓋的日期只看是不是平日"""
    days, a, b = trading_days()
    return day in days if a <= day <= b else time.strptime(day, "%Y-%m-%d").tm_wday < 5


def quiet_text() -> str:
    q = config.personal("quiet")
    if not q["enabled"]:
        return "無"
    days = "" if len(set(q["days"])) == 7 else "每週" + "、".join("一二三四五六日"[d] for d in sorted(set(q["days"]))) + " "
    return f"{days}{q['from']}–{q['to']}" + ("，台股休市日不暫停" if q["skip_holidays"] else "") + (f"（{q['reason']}）" if q["reason"] else "")


def status_snapshot(cat_name: str = "股票") -> dict:
    eps = _all_episodes(cat_name)
    have = {e.get("id") for e in eps}
    try:
        plan = core.read_json(PLAN_FILE)
    except Exception:
        plan = {"channels": {}}
    chans = {}
    for ch, vids in plan["channels"].items():
        k = sum(1 for v in vids if v in have)
        chans[ch] = {"回補已完成": k, "回補總數": len(vids), "狀態": "完成" if k == len(vids) else "進行中" if k else "未開始"}
    per = {}
    for e in eps:
        c = per.setdefault(e.get("頻道", ""), {"集數": 0, "點名": 0, "無法辨識": 0, "最早": "9999", "最晚": ""})
        c["集數"] += 1
        c["點名"] += len(e.get("點名清單", []))
        c["無法辨識"] += sum(m.get("個股代號") == "無法辨識" for m in e.get("點名清單", []))
        d = e.get("原始發布時間", "")[:10]
        c["最早"], c["最晚"] = min(c["最早"], d), max(c["最晚"], d)
    done = sum(v["回補已完成"] for v in chans.values())
    total = sum(v["回補總數"] for v in chans.values())
    files = sorted(f.name for f in _status_dir(cat_name).glob("????-??-??.json"))
    return {"更新時間": time.strftime("%Y-%m-%d %H:%M:%S"), "分類": cat_name,
            "回補進度": {"已完成": done, "總數": total, "各頻道": chans},
            "已有紀錄": {"集數": len(eps), "每日檔": len(files), "最早日期": files[0][:10] if files else "",
                     "最晚日期": files[-1][:10] if files else "", "各頻道": per},
            "每日暫停時段": quiet_text(),
            "欄位": FIELDS}


EXTRA_STATUS = None  # app 設定：回傳要另外寫進狀態.json 的欄位（例如回補進度）


REVIEW_NAME = "代號待人工確認.csv"


def write_review(cat_name: str = "股票") -> int:
    """原句同時有短名稱和較長名稱（南亞、南亞科）而標成短的那家：不自動改，列進 代號待人工確認.csv"""
    import csv
    import io
    tw, buf, n = ground.tw_stocks(), io.StringIO(), 0
    w = csv.writer(buf)
    w.writerow(["原始發布時間", "頻道", "集數標題", "影片時間點", "目前代號", "目前名稱", "原句裡較長的名稱", "看法", "逐字稿原句"])
    for e in _all_episodes(cat_name):
        for m in e.get("點名清單", []):
            if code_check(m)[0] == "人工確認":
                t = plain(m["逐字稿原句"])
                longer = "、".join(dict.fromkeys(f"{c} {tw[c]['name']}" for k, c in longer_names(m["個股代號"]) if k in t or k in norm(t)))
                w.writerow([e.get("原始發布時間", ""), e.get("頻道", ""), e.get("集數標題", ""), m["影片時間點"],
                            m["個股代號"], m["個股名稱"], longer, m["看法"], m["逐字稿原句"]])
                n += 1
    core.write_atomic(_status_dir(cat_name) / REVIEW_NAME, "\ufeff" + buf.getvalue())
    return n


def write_status(event: str = "", cat_name: str = "股票") -> dict:
    """更新 _點名資料/狀態.json；有 event（頻道完成、一批完成）就加進通知待送"""
    with LOCK:
        d = _status_dir(cat_name)
        d.mkdir(parents=True, exist_ok=True)
        f = d / STATUS_NAME
        old = {}
        try:
            old = core.read_json(f)
        except Exception:
            pass
        st = status_snapshot(cat_name)
        if EXTRA_STATUS:
            try:
                st.update(EXTRA_STATUS())
            except Exception:
                pass
        st["最近事件"] = (([{"時間": st["更新時間"], "事件": event}] if event else []) + old.get("最近事件", []))[:30]
        core.write_atomic(f, json.dumps(st, ensure_ascii=False, indent=1))
        try:
            write_review(cat_name)
        except Exception:
            pass  # 例如檔案正用 Excel 開著：下一集做完再寫
        if event and config.personal("outbox"):
            ob = d / OUTBOX_NAME
            try:
                box = core.read_json(ob)
            except Exception:
                box = []
            box.append({"時間": st["更新時間"], "事件": event, "進度": f"{st['回補進度']['已完成']}/{st['回補進度']['總數']}",
                        "sent": False})
            core.write_atomic(ob, json.dumps(box[-200:], ensure_ascii=False, indent=1))
        return st
