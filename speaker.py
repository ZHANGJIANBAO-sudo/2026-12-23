"""语音播报：把聊天窗口里的 AI 回复 / 好友消息 / 告警分析读出来。

离线本地合成，不上传任何聊天内容。两种后端自动择一：
1. pyttsx3（Windows 上走系统 SAPI，离线）
2. Windows 自带的 .NET System.Speech（无需安装任何依赖，兜底）

关键设计（修复"只播一次就不动"）：
- pyttsx3 复用同一个 engine 实例时，第一次 runAndWait() 正常发声，之后
  runAndWait() 会立即返回、不再出声。因此**每句话都新建一个 engine**，
  并放在独立的一次性线程里执行（COM 也在新线程初始化）。
- worker 只做调度：为每句启动一次性线程并 join(timeout)，某句卡死也能
  继续读下一句；worker 若意外退出，speak() 会自动把它拉起来。
"""
import base64
import os
import queue
import re
import subprocess
import sys
import tempfile
import threading
import zh

MAX_CHARS = 600
POWERSHELL_TIMEOUT = 120
SPEAK_TIMEOUT = 90          # 单句最长朗读时间，超时强制跳过，避免后续都不播
_CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def clean_text(text):
    """去掉 markdown / 代码块 / 链接等不适合朗读的符号，并限制长度。"""
    s = str(text or "")
    s = re.sub(r"```[\s\S]*?```", " ", s)          # 代码块
    s = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", s)  # markdown 链接只留文字
    s = re.sub(r"https?://\S+", " ", s)             # 网址
    s = re.sub(r"[#*`>~_|]+", " ", s)               # markdown 标记
    s = re.sub(r"^\s*[-+•]\s+", "", s, flags=re.M)  # 列表符号
    s = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", " ", s)
    s = re.sub(r"\s+", " ", s).strip()
    # 朗读文本也统一简体，和识别结果、界面显示保持一致
    return zh.to_simplified(s[:MAX_CHARS])


class Speaker:
    def __init__(self, on_status=None):
        self.enabled = False
        self.on_status = on_status or (lambda msg: None)
        self.backend = self._detect_backend()
        self._q = queue.Queue()
        self._thread = None
        self._lock = threading.Lock()
        self._stop_flag = threading.Event()   # 打断当前朗读（由 stop 置位，开启时清除）
        self._current_proc = None             # sapi 后端当前 powershell 进程
        self._active_engine = None            # pyttsx3 后端当前 engine
        self._spoken = 0                      # 已朗读句数，用于状态显示

    @staticmethod
    def _detect_backend():
        try:
            import pyttsx3  # noqa: F401
            return "pyttsx3"
        except Exception:
            pass
        if sys.platform == "win32":
            return "sapi"
        return None

    def is_ready(self):
        return self.backend is not None

    def _ensure_worker(self):
        """看门狗：worker 没起来或意外退出时重建，保证后续消息仍能播报。"""
        with self._lock:
            if self._thread is None or not self._thread.is_alive():
                self._thread = threading.Thread(target=self._worker, daemon=True,
                                                name="speaker")
                self._thread.start()
                return True
        return False

    def set_enabled(self, on, note=""):
        self.enabled = bool(on)
        if self.enabled:
            self._stop_flag.clear()
            self._ensure_worker()
        else:
            self.stop()
        self.on_status(note or (f"播报已开启（{self.backend}）"
                                if self.enabled else "播报已关闭"))

    def speak(self, text):
        """把文本放入朗读队列；未开启或文本为空时什么都不做。"""
        if not self.enabled or not self.is_ready():
            return
        clean = clean_text(text)
        if not clean:
            return
        self._ensure_worker()
        self._q.put(clean)
        self.on_status(f"已加入播报队列（待读 {self._q.qsize()} 句）")

    def stop(self):
        """清空待读队列并打断当前这句。"""
        while True:
            try:
                self._q.get_nowait()
            except queue.Empty:
                break
        self._stop_flag.set()
        with self._lock:
            proc = self._current_proc
            engine = self._active_engine
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
            except Exception:
                pass
        if engine is not None:
            try:
                engine.stop()
            except Exception:
                pass

    def close(self):
        self.enabled = False
        self.stop()
        self._q.put(None)

    def _worker(self):
        """调度线程：只从队列取文本，交给一次性朗读线程，绝不在本线程碰 COM。"""
        while True:
            text = self._q.get()
            if text is None:
                return
            if not self.enabled or self._stop_flag.is_set():
                continue
            self._spoken += 1
            n = self._spoken
            self.on_status(f"正在朗读第 {n} 句…")
            t = threading.Thread(target=self._speak_once, args=(text,),
                                 daemon=True, name="speaker-once")
            t.start()
            # 带超时等待：某句卡死也不会堵住后面所有播报
            t.join(timeout=SPEAK_TIMEOUT)
            if t.is_alive():
                self.on_status(f"第 {n} 句朗读超时，已跳过")
            if self.enabled:
                self.on_status(f"播报已开启（{self.backend}）· 待读 {self._q.qsize()} 句")

    def _speak_once(self, text):
        try:
            if self._stop_flag.is_set():
                return
            if self.backend == "pyttsx3":
                self._speak_pyttsx3(text)
            else:
                self._speak_sapi(text)
        except Exception as e:
            self.on_status(f"朗读失败：{e}")
        finally:
            with self._lock:
                self._active_engine = None
                self._current_proc = None

    def _speak_pyttsx3(self, text):
        """每句新建 engine：复用实例会导致第二次 runAndWait 直接返回、不出声。"""
        try:
            import pythoncom
            pythoncom.CoInitialize()
        except Exception:
            pass
        import pyttsx3
        try:
            engine = pyttsx3.init()
            with self._lock:
                self._active_engine = engine
            try:
                # 尽量选中文语音，选不到就用系统默认
                for v in engine.getProperty("voices"):
                    if any(k in (v.name or "").lower()
                           for k in ("chinese", "huihui", "yaoyao", "zh-cn", "kangkang")):
                        engine.setProperty("voice", v.id)
                        break
                engine.setProperty("rate", 165)
            except Exception:
                pass
            if self._stop_flag.is_set():
                return
            engine.say(text)
            engine.runAndWait()
            try:
                engine.stop()
            except Exception:
                pass
        finally:
            # 与开头 CoInitialize 配对，长时间连续播报不累积 COM 引用
            try:
                import pythoncom
                pythoncom.CoUninitialize()
            except Exception:
                pass

    def _speak_sapi(self, text):
        """用 PowerShell 调 .NET System.Speech，文本经 UTF-8 临时文件传入避免中文乱码。
        每句一个新进程，天然无状态复用问题。"""
        fd, path = tempfile.mkstemp(prefix="vc_speak_", suffix=".txt")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(text)
            script = (
                "Add-Type -AssemblyName System.Speech; "
                "$s = New-Object System.Speech.Synthesis.SpeechSynthesizer; "
                f"$t = Get-Content -LiteralPath '{path}' -Raw -Encoding UTF8; "
                "$s.Speak($t); $s.Dispose()"
            )
            encoded = base64.b64encode(script.encode("utf-16le")).decode("ascii")
            proc = subprocess.Popen(
                ["powershell.exe", "-NoProfile", "-NonInteractive",
                 "-EncodedCommand", encoded],
                creationflags=_CREATE_NO_WINDOW,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            with self._lock:
                self._current_proc = proc
            try:
                proc.wait(timeout=POWERSHELL_TIMEOUT)
            except subprocess.TimeoutExpired:
                proc.terminate()
        finally:
            with self._lock:
                self._current_proc = None
            try:
                os.remove(path)
            except OSError:
                pass
