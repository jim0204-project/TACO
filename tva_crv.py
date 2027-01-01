"""用本專案的 Python 執行 crv，並把「詞彙表」的專有名詞當成 faster-whisper 的 hotwords。

crv 本身沒有提供辨識提示的參數，這裡在不修改 crv 套件的前提下，
包一層把 WhisperModel.transcribe 的 hotwords 補上（環境變數 TVA_HOTWORDS）。
實測：繁體 hotwords 讓「黃仁勳／輝達」的辨識正確率大幅提高，斷句長度不受影響。

語言設成自動時，以中文和英文為主判斷：
- 語音：取樣全片 5 段（不只看開頭，避免片頭音樂誤判），除非別的語言很明確，否則在中文、英文裡選一個。
- 英文內容不帶中文詞彙表，避免英文語音被聽成中文。
- 平台字幕：只用影片原本語言的字幕；中文影片只附英文字幕時，不拿英文字幕當逐字稿。
"""
import os
import re
import sys

HOTWORDS = os.environ.get("TVA_HOTWORDS", "").strip()
LATIN = " ".join(w for w in HOTWORDS.split() if not re.search(r"[\u3040-\u9fff]", w))   # 非中文內容只用英文詞彙
CLEAR = 0.6            # 其他語言平均要有這麼高的機率，才不選中文或英文
NAMES = {"zh": "中文", "en": "英文", "ja": "日文", "ko": "韓文"}


def choose(probs: dict) -> str:
    """各語言的平均機率 → 選哪一個（粵語併入中文）"""
    zh, en = probs.get("zh", 0) + probs.get("yue", 0), probs.get("en", 0)
    other = max(((v, k) for k, v in probs.items() if k not in ("zh", "yue", "en")), default=(0, ""))
    if other[0] >= CLEAR and other[0] > max(zh, en):
        return other[1]
    return "en" if en > zh else "zh"


def detect(model, audio) -> str | None:
    """取樣全片 5 段各 30 秒判斷語言；完全沒有人聲就回傳 None，交給原本的流程"""
    rate = model.feature_extractor.sampling_rate
    span, total, n = 30 * rate, {}, 0
    spots = [0] if len(audio) <= span else [int((len(audio) - span) * p) for p in (0.1, 0.3, 0.5, 0.7, 0.9)]
    from faster_whisper.vad import get_speech_timestamps
    for s in spots:
        part = audio[s:s + span]
        if not get_speech_timestamps(part):
            continue
        for k, v in model.detect_language(part)[2]:
            total[k] = total.get(k, 0) + v
        n += 1
    return choose({k: v / n for k, v in total.items()}) if n else None


try:
    import faster_whisper
    from faster_whisper.audio import decode_audio

    _orig = faster_whisper.WhisperModel.transcribe

    def _transcribe(self, audio, *args, **kwargs):
        if not args and not kwargs.get("language"):
            try:
                if not hasattr(audio, "shape"):
                    audio = decode_audio(audio, sampling_rate=self.feature_extractor.sampling_rate)
                kwargs["language"] = detect(self, audio)
                if kwargs["language"]:
                    print(f"自動判斷語言：{NAMES.get(kwargs['language'], kwargs['language'])}", flush=True)
            except Exception as e:
                print(f"  ! 語言判斷失敗，改用預設方式：{e}", flush=True)
        words = HOTWORDS if kwargs.get("language") in ("zh", "yue", None) else LATIN
        if words and not kwargs.get("hotwords"):
            kwargs["hotwords"] = words
        return _orig(self, audio, *args, **kwargs)

    faster_whisper.WhisperModel.transcribe = _transcribe
except Exception as e:  # faster-whisper 不在時，crv 會改用別的辨識方式，提示就略過
    print(f"  ! 詞彙提示未套用：{e}")

import claude_real_video.core as _crv  # noqa: E402
from claude_real_video.cli import main  # noqa: E402

_sub_lang = _crv.remote_subtitle_lang


def pick_subtitle(info: dict, lang: str | None) -> str | None:
    """平台字幕選哪一軌：只選影片原本的語言，不拿翻譯字幕當逐字稿；不確定就回傳 None，改用語音辨識"""
    manual, auto = info.get("subtitles") or {}, info.get("automatic_captions") or {}
    want = (lang if lang and lang != "auto" else info.get("language") or "").lower()
    base = want.split("-")[0]
    if not base:     # 平台沒標語言：只有上傳者自己附的字幕能參考，中文優先
        return next((k for b in ("zh", "en") for k in sorted(manual) if k.lower().split("-")[0] == b), None) if len(manual) == 1 or any(
            k.lower().startswith("zh") for k in manual) else None
    for tracks in (manual, {k: v for k, v in auto.items() if k.lower() == want or k.lower() == base or k.endswith("-orig")}):
        hits = [k for k in sorted(tracks) if k.lower().split("-")[0] == base]
        if hits:
            order = [want, "zh-tw", "zh-hant", "zh-hk", "zh"] if base == "zh" else [want, base]
            return min(hits, key=lambda k: order.index(k.lower()) if k.lower() in order else 9)
    return None


def _remote_subtitle_lang(src: str, lang: str | None = None) -> str | None:
    try:
        info = _crv._remote_info(src)
    except Exception:
        return _sub_lang(src, lang)
    return pick_subtitle(info, lang) if info else None


_crv.remote_subtitle_lang = _remote_subtitle_lang

if __name__ == "__main__":
    sys.argv[0] = "crv"
    main()
