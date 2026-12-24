"""用本專案的 Python 執行 crv，並把「詞彙表」的專有名詞當成 faster-whisper 的 hotwords。

crv 本身沒有提供辨識提示的參數，這裡在不修改 crv 套件的前提下，
包一層把 WhisperModel.transcribe 的 hotwords 補上（環境變數 TVA_HOTWORDS）。
實測：繁體 hotwords 讓「黃仁勳／輝達」的辨識正確率大幅提高，斷句長度不受影響。
"""
import os
import sys

HOTWORDS = os.environ.get("TVA_HOTWORDS", "").strip()
if HOTWORDS:
    try:
        import faster_whisper

        _orig = faster_whisper.WhisperModel.transcribe

        def _transcribe(self, audio, *args, **kwargs):
            if not kwargs.get("hotwords"):
                kwargs["hotwords"] = HOTWORDS
            return _orig(self, audio, *args, **kwargs)

        faster_whisper.WhisperModel.transcribe = _transcribe
    except Exception as e:  # faster-whisper 不在時，crv 會改用別的辨識方式，提示就略過
        print(f"  ! 詞彙提示未套用：{e}")

from claude_real_video.cli import main  # noqa: E402

if __name__ == "__main__":
    sys.argv[0] = "crv"
    main()
