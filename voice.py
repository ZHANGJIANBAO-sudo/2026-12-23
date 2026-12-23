"""语音输入：本地录音 + 本地 Whisper 识别，音频不上传云端。

首次识别时会自动下载一个小型语音模型（约 75MB），需联网一次；
之后完全离线运行。国内默认走 hf-mirror 镜像提高下载成功率。
"""
import os
import zh

SAMPLE_RATE = 16000
MODEL_SIZE = "tiny"   # 可改 base/small：更准但下载更大、识别更慢

# 国内镜像，提升首次模型下载成功率；若已设过则尊重用户设置
os.environ.setdefault("HF_ENDPOINT", "https://hf-mirror.com")

_model = None


def is_ready():
    """语音依赖是否已安装可用。"""
    try:
        import sounddevice    # noqa: F401
        import faster_whisper  # noqa: F401
        return True
    except Exception:
        return False


def start_recording():
    """开始录音，返回 (stream, frames)。frames 为音频块列表。"""
    import sounddevice as sd
    frames = []

    def callback(indata, frame_count, time_info, status):
        frames.append(indata.copy())

    stream = sd.InputStream(samplerate=SAMPLE_RATE, channels=1,
                            dtype="float32", callback=callback)
    stream.start()
    return stream, frames


def _get_model():
    """懒加载模型：首次识别时才下载/加载，避免启动卡顿。"""
    global _model
    if _model is None:
        from faster_whisper import WhisperModel
        _model = WhisperModel(MODEL_SIZE, device="cpu", compute_type="int8")
    return _model


def stop_and_transcribe(stream, frames):
    """停止录音并把音频识别为中文文字。"""
    import numpy as np
    if stream is not None:
        stream.stop()
        stream.close()
    if not frames:
        return ""
    audio = np.concatenate(frames, axis=0).reshape(-1)
    model = _get_model()
    # initial_prompt 引导模型直接输出简体中文普通话，减少繁体输出
    segments, _info = model.transcribe(
        audio, language="zh", vad_filter=False,
        initial_prompt="以下是一段简体中文普通话的对话内容，请用简体中文转写。")
    text = "".join(seg.text for seg in segments).strip()
    # Whisper 常把简体中文字幕写成繁体，统一转换，保证识别/对话/播报一致
    return zh.to_simplified(text)
