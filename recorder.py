"""独立录屏程序 —— 与「视频聊天」完全分开的第二套系统。

独立进程、独立窗口、独立录屏线程；不 import gui.py，不打开摄像头，
只录电脑屏幕，分段存到 videos/。

设置里可写一条自然语言条件：录屏中画面满足条件时，自动把画面送进
大模型，在本窗口显示答案并语音播报。

录屏自己的设置存在 recorder.env；模型 Key / 服务复用 .env（只读），
在「视频聊天」的设置里配置即可，这里不用重复填。
"""
import os
import queue
import threading
import time
from datetime import datetime

import tkinter as tk
from tkinter import ttk, messagebox, scrolledtext

import cv2
import numpy as np
from PIL import Image, ImageTk, ImageGrab

import config
import analyzer
import chat
import speaker
import zh
import framestore

def _enable_dpi_awareness():
    """让 tkinter 的坐标与屏幕截图的物理像素一致（遮罩定位才准）。"""
    try:
        import ctypes
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(1)
        except Exception:
            ctypes.windll.user32.SetProcessDPIAware()
    except Exception:
        pass


_enable_dpi_awareness()

HERE = os.path.dirname(os.path.abspath(__file__))
REC_ENV = os.path.join(HERE, "recorder.env")
VIDEO_DIR = os.path.join(HERE, "videos")
MAX_TASKS = 8          # 主线程每轮最多处理的后台任务数，防止被压垮


# ---------------- 独立配置（不写 .env，避免和主程序互相覆盖）----------------
def read_rec_env():
    d = {}
    if os.path.exists(REC_ENV):
        with open(REC_ENV, "r", encoding="utf-8") as f:
            for line in f:
                s = line.strip()
                if s and not s.startswith("#") and "=" in s:
                    k, v = s.split("=", 1)
                    d[k.strip()] = v.strip()
    return d


def write_rec_env(updates):
    lines = []
    if os.path.exists(REC_ENV):
        with open(REC_ENV, "r", encoding="utf-8") as f:
            lines = f.readlines()
    keys, seen, out = set(updates), set(), []
    for line in lines:
        s = line.strip()
        k = s.split("=", 1)[0].strip() if (s and not s.startswith("#") and "=" in s) else None
        if k in keys:
            out.append(f"{k}={updates[k]}\n")
            seen.add(k)
        else:
            out.append(line)
    for k, v in updates.items():
        if k not in seen:
            out.append(f"{k}={v}\n")
    with open(REC_ENV, "w", encoding="utf-8") as f:
        f.writelines(out)


def _int(d, key, default, lo, hi):
    try:
        return max(lo, min(hi, int(d.get(key, default))))
    except (ValueError, TypeError):
        return default


class RecorderApp:
    def __init__(self, root):
        self.root = root
        self.root.title("录屏程序（独立）")
        self.root.geometry("1000x720")
        self.closing = False

        # 录屏线程状态（只有录屏线程碰 writer）
        self.recording = False
        self.thread = None
        self.writer = None
        self.writer_size = None
        self.segment_start = 0.0
        self.segment_no = 0
        self.err_shown = False
        self.current_frame = None       # 最近一次采集的画面（供 AI 互动附图）
        self.prev_checked = None        # 上一次巡检的画面，用于让 AI 对比前后变化
        # 留图策略：变化才存几帧（默认）/ 连续录像；两类文件都限制总数
        self.save_mode = "changes"
        self.change_threshold = 10
        self.keep_max = 30
        self.frame_saver = framestore.ChangeSaver(
            VIDEO_DIR, threshold=10, keep=30, min_gap=1.0, prefix="chg")
        self.hit_saver = framestore.ChangeSaver(
            VIDEO_DIR, threshold=10, keep=30, min_gap=0.0, prefix="ai_hit")

        # 有界队列：画面只保留最新一帧，后台任务有上限，绝不无限堆积
        self.frame_q = queue.Queue(maxsize=1)
        self.ui_q = queue.Queue(maxsize=64)

        # 条件自动问 AI
        self.ai_condition = ""
        self.ai_check_seconds = 15
        self.ai_cooldown = 60
        self.ai_next_allowed = 0.0
        self.ai_checking = False
        self.ai_busy = False
        self.chat_session = chat.ChatSession()
        self.speaker = speaker.Speaker(on_status=self._status)

        self.save_mode_var = tk.StringVar(value="只在变化时留几帧")
        self.th_var = tk.IntVar(value=10)
        self.keep_var = tk.IntVar(value=30)
        self.seg_var = tk.IntVar(value=10)
        self.capture_var = tk.IntVar(value=3)      # 每隔多少秒录一次
        self.check_var = tk.IntVar(value=15)
        self.cooldown_var = tk.IntVar(value=60)
        self.mask_var = tk.BooleanVar(value=True)  # 排除本窗口，避免画面套娃
        self.cond_text = None
        self.status_var = tk.StringVar(value="未录制")
        self.rec_status = tk.StringVar(value="")

        self._build_ui()
        self._load_settings()
        self.root.after(100, self._poll)
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)

    # ---------------- UI ----------------
    def _build_ui(self):
        main = ttk.Frame(self.root, padding=8)
        main.pack(fill=tk.BOTH, expand=True)
        bar = ttk.Frame(main); bar.pack(fill=tk.X, pady=(0, 8))
        ttk.Button(bar, text="⚙ 录屏设置", command=self._open_settings,
                   width=14).pack(side=tk.LEFT)
        self.rec_btn = ttk.Button(bar, text="● 开始录屏",
                                  command=self._toggle_record, width=14)
        self.rec_btn.pack(side=tk.LEFT, padx=8)
        ttk.Label(bar, textvariable=self.status_var, foreground="#2a7").pack(
            side=tk.LEFT, padx=6)
        ttk.Label(bar, textvariable=self.rec_status, foreground="#c62828").pack(
            side=tk.LEFT)
        ttk.Label(bar, text="独立程序：只录屏幕，与摄像头/视频聊天互不依赖",
                  foreground="#888", font=("", 9)).pack(side=tk.RIGHT)

        # 预览区：容器固定高度，图片只做等比缩放，不让 Label 随图片尺寸反复变化
        view_box = ttk.Frame(main, height=330)
        view_box.pack(fill=tk.X, pady=(0, 6))
        view_box.pack_propagate(False)
        self.video_label = tk.Label(view_box, text="点「开始录屏」后显示正在录制的画面",
                                    background="#1a1a1a", foreground="#888")
        self.video_label.pack(fill=tk.BOTH, expand=True)
        self.video_label.image = None

        bottom = ttk.Frame(main); bottom.pack(fill=tk.BOTH, expand=True)
        ai_box = ttk.LabelFrame(bottom, text=" AI 对录屏画面的回答（可直接提问） ", padding=6)
        ai_box.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        self.ai_view = scrolledtext.ScrolledText(ai_box, height=8, wrap=tk.WORD,
                                                 font=("Microsoft YaHei", 10))
        self.ai_view.pack(fill=tk.BOTH, expand=True)
        self.ai_view.configure(state=tk.DISABLED)
        # 和「视频聊天」一样的互动输入框：可就当前录屏画面直接问 AI
        ai_input = ttk.Frame(ai_box); ai_input.pack(fill=tk.X, pady=(6, 0))
        ai_input.columnconfigure(0, weight=1)
        self.ai_entry = tk.Text(ai_input, height=2, wrap=tk.WORD,
                                font=("Microsoft YaHei", 10))
        self.ai_entry.grid(row=0, column=0, sticky="ew")
        self.ai_entry.bind("<Return>", self._on_ai_return)
        self.ai_send_btn = ttk.Button(ai_input, text="发送", command=self._send_ai_chat,
                                      width=7)
        self.ai_send_btn.grid(row=0, column=1, padx=(6, 0))
        self.attach_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(ai_box, text="带上当前录屏画面",
                        variable=self.attach_var).pack(anchor=tk.W, pady=(2, 0))
        log_box = ttk.LabelFrame(bottom, text=" 运行记录 ", padding=6)
        log_box.pack(side=tk.RIGHT, fill=tk.BOTH, expand=True)
        self.log = scrolledtext.ScrolledText(log_box, height=8, wrap=tk.WORD,
                                             font=("Microsoft YaHei", 9))
        self.log.pack(fill=tk.BOTH, expand=True)
        self.log.configure(state=tk.DISABLED)
        self.speak_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(main, text="语音播报 AI 的回答（本地离线）",
                        variable=self.speak_var,
                        command=self._toggle_speak).pack(anchor=tk.W)
        self.speak_status_var = tk.StringVar(value="")
        ttk.Label(main, textvariable=self.speak_status_var, foreground="#888",
                  font=("", 9)).pack(anchor=tk.W)

        # 设置弹窗（隐藏）
        win = tk.Toplevel(self.root)
        win.title("录屏设置")
        win.geometry("620x660")
        win.resizable(False, False)
        win.withdraw()
        win.protocol("WM_DELETE_WINDOW", self._close_settings)
        self.settings_win = win
        f = ttk.Frame(win, padding=14); f.pack(fill=tk.BOTH, expand=True)
        r_save = ttk.Frame(f); r_save.pack(fill=tk.X, pady=6)
        ttk.Label(r_save, text="保存方式：", width=16).pack(side=tk.LEFT)
        ttk.Combobox(r_save, textvariable=self.save_mode_var,
                     values=["只在变化时留几帧", "连续录像（原方式）"],
                     state="readonly", width=20).pack(side=tk.LEFT)
        ttk.Label(r_save, text="变化阈值：").pack(side=tk.LEFT, padx=(12, 0))
        tk.Spinbox(r_save, from_=2, to=100, textvariable=self.th_var,
                   width=5).pack(side=tk.LEFT)
        r_keep = ttk.Frame(f); r_keep.pack(fill=tk.X, pady=(2, 6))
        ttk.Label(r_keep, text="最多保留帧数：", width=16).pack(side=tk.LEFT)
        tk.Spinbox(r_keep, from_=1, to=500, textvariable=self.keep_var,
                   width=7).pack(side=tk.LEFT)
        ttk.Label(r_keep, text="张（超出自动删最旧；阈值越小越容易判定有变化）",
                  foreground="#888", font=("", 9)).pack(side=tk.LEFT, padx=6)
        r0 = ttk.Frame(f); r0.pack(fill=tk.X, pady=6)
        ttk.Label(r0, text="每隔多少秒录一次：", width=16).pack(side=tk.LEFT)
        tk.Spinbox(r0, from_=1, to=600, textvariable=self.capture_var,
                   width=7).pack(side=tk.LEFT)
        ttk.Label(r0, text="秒抓一帧画面（间隔越大越省资源）",
                  foreground="#888", font=("", 9)).pack(side=tk.LEFT, padx=6)
        r1 = ttk.Frame(f); r1.pack(fill=tk.X, pady=6)
        ttk.Label(r1, text="每段视频秒数：", width=16).pack(side=tk.LEFT)
        tk.Spinbox(r1, from_=2, to=600, textvariable=self.seg_var,
                   width=7).pack(side=tk.LEFT)
        ttk.Label(r1, text="秒（到点自动另存一段到 videos/）",
                  foreground="#888", font=("", 9)).pack(side=tk.LEFT, padx=6)
        r2 = ttk.Frame(f); r2.pack(fill=tk.X, pady=6)
        ttk.Label(r2, text="条件检查间隔：", width=16).pack(side=tk.LEFT)
        tk.Spinbox(r2, from_=3, to=600, textvariable=self.check_var,
                   width=7).pack(side=tk.LEFT)
        ttk.Label(r2, text="秒", foreground="#888").pack(side=tk.LEFT, padx=6)
        ttk.Label(r2, text="命中后冷却：").pack(side=tk.LEFT, padx=(12, 0))
        tk.Spinbox(r2, from_=5, to=3600, textvariable=self.cooldown_var,
                   width=7).pack(side=tk.LEFT)
        ttk.Label(r2, text="秒", foreground="#888").pack(side=tk.LEFT, padx=6)
        box = ttk.LabelFrame(f, text=" 画面达到什么条件时自动问 AI（自己写） ",
                             padding=8)
        box.pack(fill=tk.X, pady=(10, 4))
        self.cond_text = tk.Text(box, height=3, wrap=tk.WORD,
                                 font=("Microsoft YaHei", 10))
        self.cond_text.pack(fill=tk.X)
        ttk.Label(box, text="例：屏幕上出现报错弹窗 / 画面里出现人 / 有人举起了手。"
                            "留空则不启用。命中后画面与答案会显示在下方 AI 区域。",
                  foreground="#888", font=("", 9), wraplength=560,
                  justify=tk.LEFT).pack(anchor=tk.W, pady=(4, 0))
        ttk.Checkbutton(f, text="录制时排除本程序窗口（避免画面一层层套小、挤满屏幕）",
                        variable=self.mask_var).pack(anchor=tk.W, pady=(10, 0))
        ttk.Label(f, text="说明：屏幕截图会包含本程序自己的窗口，窗口里又显示屏幕，就会形成"
                          "「从大到小」的镜像套娃。勾选后会把本窗口所在区域盖成纯色，预览和"
                          "视频里都不会再出现套娃；建议把本窗口拖到屏幕一角，露出要录的内容。",
                  foreground="#888", font=("", 9), wraplength=560,
                  justify=tk.LEFT).pack(anchor=tk.W, pady=(4, 0))
        ttk.Label(f, text="模型 Key / 服务在「视频聊天」的设置里配置，本程序只读 .env，不会改动它。",
                  foreground="#888", font=("", 9), wraplength=560,
                  justify=tk.LEFT).pack(anchor=tk.W, pady=(8, 0))
        r3 = ttk.Frame(f); r3.pack(fill=tk.X, pady=(14, 0))
        self.set_status = ttk.Label(r3, text="", foreground="#2a7")
        self.set_status.pack(side=tk.LEFT)
        ttk.Button(r3, text="关闭", command=self._close_settings,
                   width=10).pack(side=tk.RIGHT)
        ttk.Button(r3, text="保存并关闭", command=self._save_settings,
                   width=14).pack(side=tk.RIGHT, padx=8)
        self._log("录屏程序已就绪。这是一个独立进程，关闭它不影响「视频聊天」，反之亦然。\n")
        self._log("默认只在画面发生变化时留几帧（最多保留设定张数，旧的自动删）；"
                  "设置里可改成连续录像。下方 AI 区可直接提问。\n")

    def _open_settings(self):
        self._load_settings()
        self.settings_win.deiconify()
        self.settings_win.lift()
        self.settings_win.transient(self.root)
        self.settings_win.grab_set()

    def _close_settings(self):
        try:
            self.settings_win.grab_release()
        except Exception:
            pass
        self.settings_win.withdraw()

    # ---------------- 配置 ----------------
    def _load_settings(self):
        d = read_rec_env()
        # 首次启动：从主程序 .env 继承旧的录屏设置，平滑过渡
        if not d:
            d = {
                "RECORD_SEGMENT_SECONDS": str(config.RECORD_SEGMENT_SECONDS),
                "RECORD_CAPTURE_SECONDS": str(config.RECORD_CAPTURE_SECONDS),
                "RECORD_AI_CHECK_SECONDS": str(config.RECORD_AI_CHECK_SECONDS),
                "RECORD_AI_COOLDOWN": str(config.RECORD_AI_COOLDOWN),
                "RECORD_AI_CONDITION": config.RECORD_AI_CONDITION,
                "RECORD_MASK_SELF": "true",
                "RECORD_SAVE_MODE": "changes",
                "RECORD_CHANGE_THRESHOLD": str(config.SAVE_CHANGE_THRESHOLD),
                "RECORD_KEEP_MAX": str(config.SAVE_KEEP_MAX),
            }
        mode = d.get("RECORD_SAVE_MODE", "changes").strip().lower()
        self.save_mode_var.set("连续录像（原方式）" if mode == "video"
                               else "只在变化时留几帧")
        self.th_var.set(_int(d, "RECORD_CHANGE_THRESHOLD",
                             config.SAVE_CHANGE_THRESHOLD, 2, 100))
        self.keep_var.set(_int(d, "RECORD_KEEP_MAX",
                               config.SAVE_KEEP_MAX, 1, 500))
        self.capture_var.set(_int(d, "RECORD_CAPTURE_SECONDS", 3, 1, 600))
        self.seg_var.set(_int(d, "RECORD_SEGMENT_SECONDS", 10, 2, 600))
        self.check_var.set(_int(d, "RECORD_AI_CHECK_SECONDS", 15, 3, 600))
        self.mask_var.set(str(d.get("RECORD_MASK_SELF", "true")).lower()
                          in ("1", "true", "yes", "on"))
        self.cooldown_var.set(_int(d, "RECORD_AI_COOLDOWN", 60, 5, 3600))
        if self.cond_text is not None:
            self.cond_text.delete("1.0", tk.END)
            cond = d.get("RECORD_AI_CONDITION", "")
            if cond:
                self.cond_text.insert("1.0", cond)
        self._sync_runtime()
        speak_on = str(d.get("SPEAK_ENABLED", "true")).lower() in ("1", "true", "yes", "on")
        self.speak_var.set(speak_on)
        if speak_on and self.speaker.is_ready():
            self.speaker.set_enabled(True)
        self.speak_status_var.set("播报已开启" if speak_on else "播报已关闭")
        self.set_status.configure(text="")

    def _sync_runtime(self):
        cond = self.cond_text.get("1.0", tk.END).strip() if self.cond_text else ""
        self.ai_condition = zh.to_simplified(" ".join(cond.split()))
        self.ai_check_seconds = _int({"RECORD_AI_CHECK_SECONDS": self.check_var.get()},
                                     "RECORD_AI_CHECK_SECONDS", 15, 3, 600)
        self.ai_cooldown = _int({"RECORD_AI_COOLDOWN": self.cooldown_var.get()},
                                "RECORD_AI_COOLDOWN", 60, 5, 3600)
        self.seg_seconds = _int({"RECORD_SEGMENT_SECONDS": self.seg_var.get()},
                                "RECORD_SEGMENT_SECONDS", 10, 2, 600)
        self.capture_seconds = _int({"RECORD_CAPTURE_SECONDS": self.capture_var.get()},
                                    "RECORD_CAPTURE_SECONDS", 3, 1, 600)
        self.mask_self = bool(self.mask_var.get())
        self.save_mode = ("video" if self.save_mode_var.get().startswith("连续")
                          else "changes")
        self.change_threshold = max(2, min(100, self.th_var.get()))
        self.keep_max = max(1, min(500, self.keep_var.get()))
        for saver in (self.frame_saver, self.hit_saver):
            saver.threshold = self.change_threshold
            saver.keep = self.keep_max

    def _save_settings(self):
        self._sync_runtime()
        write_rec_env({
            "RECORD_SAVE_MODE": self.save_mode,
            "RECORD_CHANGE_THRESHOLD": str(self.change_threshold),
            "RECORD_KEEP_MAX": str(self.keep_max),
            "RECORD_CAPTURE_SECONDS": str(self.capture_seconds),
            "RECORD_SEGMENT_SECONDS": str(self.seg_seconds),
            "RECORD_AI_CHECK_SECONDS": str(self.ai_check_seconds),
            "RECORD_AI_COOLDOWN": str(self.ai_cooldown),
            "RECORD_AI_CONDITION": self.ai_condition,
            "RECORD_MASK_SELF": "true" if self.mask_self else "false",
            "SPEAK_ENABLED": "true" if self.speak_var.get() else "false",
        })
        self.set_status.configure(text="已保存")
        mode_txt = ("连续录像" if self.save_mode == "video"
                    else f"只在变化时留几帧（阈值 {self.change_threshold}，最多 {self.keep_max} 张）")
        self._log(f"设置已保存：保存方式={mode_txt}；每 {self.capture_seconds} 秒"
                  f"抓一次画面，每段 {self.seg_seconds} 秒，每 "
                  f"{self.ai_check_seconds} 秒检查条件，冷却 {self.ai_cooldown} 秒。\n")
        self._close_settings()

    # ---------------- 小工具 ----------------
    def _log(self, text):
        self.log.configure(state=tk.NORMAL)
        self.log.insert(tk.END, text)
        self.log.see(tk.END)
        self.log.configure(state=tk.DISABLED)

    def _ai(self, text):
        self.ai_view.configure(state=tk.NORMAL)
        self.ai_view.insert(tk.END, text + "\n")
        self.ai_view.see(tk.END)
        self.ai_view.configure(state=tk.DISABLED)

    def _ts(self):
        return datetime.now().strftime("%H:%M:%S")

    def _post(self, fn):
        """后台线程把任务放回主线程；队列满就丢弃，绝不堆积。"""
        if self.closing:
            return
        try:
            self.ui_q.put_nowait(fn)
        except queue.Full:
            pass

    def _status(self, msg):
        self._post(lambda: self.speak_status_var.set(str(msg)))

    def _toggle_speak(self):
        if not self.speaker.is_ready():
            messagebox.showwarning("提示", "本机没有可用的语音合成组件。")
            self.speak_var.set(False)
            return
        self.speaker.set_enabled(bool(self.speak_var.get()))
        self.speak_status_var.set("播报已开启" if self.speak_var.get() else "播报已关闭")

    # ---------------- 主线程轮询（严格限流）----------------
    def _poll(self):
        if self.closing:
            return
        for _ in range(MAX_TASKS):
            try:
                fn = self.ui_q.get_nowait()
            except queue.Empty:
                break
            try:
                fn()
            except Exception:
                pass
        try:
            frame = self.frame_q.get_nowait()
            self._show(frame)
        except queue.Empty:
            pass
        self.root.after(100, self._poll)

    def _show(self, frame):
        img = Image.fromarray(cv2.cvtColor(frame, cv2.COLOR_BGR2RGB))
        w = self.video_label.winfo_width()
        h = self.video_label.winfo_height()
        if w < 40 or h < 40:
            w, h = 960, 320
        img.thumbnail((w, h))
        im = ImageTk.PhotoImage(img)
        self.video_label.configure(image=im, text="")
        self.video_label.image = im

    def _put_frame(self, frame):
        try:
            self.frame_q.put_nowait(frame)
        except queue.Full:
            try:
                self.frame_q.get_nowait()
            except queue.Empty:
                pass
            try:
                self.frame_q.put_nowait(frame)
            except queue.Full:
                pass

    def _mask_self_frame(self, frame):
        """把录屏程序自己窗口所在的屏幕区域盖成纯色。

        截图包含本窗口，而窗口里又显示截图，会形成一层层缩小的镜像套娃；
        盖掉这块区域后画面不再「从大到小排满」。
        """
        try:
            x, y = self.root.winfo_rootx(), self.root.winfo_rooty()
            w, h = self.root.winfo_width(), self.root.winfo_height()
            fh, fw = frame.shape[:2]
            x0, y0 = max(0, x - 8), max(0, y - 8)
            x1, y1 = min(fw, x + w + 8), min(fh, y + h + 8)
            if x1 <= x0 or y1 <= y0:
                return frame
            out = frame.copy()
            cv2.rectangle(out, (x0, y0), (x1, y1), (38, 38, 38), -1)
            cv2.rectangle(out, (x0, y0), (x1, y1), (90, 90, 90), 1)
            cv2.putText(out, "RECORDER WINDOW EXCLUDED", (x0 + 14, y0 + 32),
                        cv2.FONT_HERSHEY_SIMPLEX, 0.7, (170, 170, 170), 1,
                        cv2.LINE_AA)
            return out
        except Exception:
            return frame

    # ---------------- 录屏（独立线程）----------------
    def _toggle_record(self):
        if self.recording:
            self._stop_record()
        else:
            self._start_record()

    def _start_record(self):
        if self.recording:
            return
        self._sync_runtime()
        os.makedirs(VIDEO_DIR, exist_ok=True)
        self.err_shown = False
        self.segment_no = 0
        self.segment_start = 0.0
        self.ai_next_allowed = 0.0
        self.recording = True
        self.rec_btn.configure(text="■ 停止录屏")
        mode_txt = ("连续录像" if self.save_mode == "video"
                    else "只在画面变化时留几帧")
        self.status_var.set(f"● 录制中：{mode_txt}，每 {self.capture_seconds} 秒抓一次")
        self._log(f"[{self._ts()}] 开始录屏：{mode_txt}，每 {self.capture_seconds} 秒"
                  f"抓一次画面，文件保存在 videos/。\n")
        if self.ai_condition:
            self._log(f"[{self._ts()}] 自动问 AI 条件：{self.ai_condition}\n")
        self.thread = threading.Thread(target=self._loop, daemon=True, name="recorder")
        self.thread.start()

    def _stop_record(self):
        if not self.recording:
            return
        self.recording = False
        self.rec_btn.configure(text="● 开始录屏")
        self.status_var.set("未录制")
        self._log(f"[{self._ts()}] 录屏已停止，最后一段已保存。\n")

    def _loop(self):
        """按「每隔多少秒录一次」抓一帧：写视频、刷新预览、判断条件。"""
        last_capture, last_check = 0.0, 0.0
        try:
            while self.recording and not self.closing:
                now = time.time()
                if now - last_capture < self.capture_seconds:
                    time.sleep(0.05)   # 只做退出/间隔检查，不抓屏
                    continue
                last_capture = now
                try:
                    shot = ImageGrab.grab()
                    frame = cv2.cvtColor(np.array(shot), cv2.COLOR_RGB2BGR)
                except Exception as e:
                    if not self.err_shown:
                        self.err_shown = True
                        self._post(lambda msg=str(e): self._log(
                            f"[{self._ts()}] 屏幕采集失败：{msg}\n"))
                    time.sleep(0.3)
                    continue
                if self.mask_self:
                    frame = self._mask_self_frame(frame)
                self.current_frame = frame.copy()
                if self.save_mode == "changes":
                    saved = self.frame_saver.save(frame)
                    if saved:
                        self._post(lambda n=os.path.basename(saved): self._log(
                            f"[{self._ts()}] 画面有变化，留下一帧：{n}"
                            f"（最多保留 {self.keep_max} 张）\n"))
                else:
                    try:
                        self._write(frame)
                    except Exception as e:
                        self._post(lambda msg=str(e): self._log(
                            f"[{self._ts()}] 写视频出错：{msg}\n"))
                self._put_frame(frame.copy())
                if (self.ai_condition and not self.ai_checking
                        and now >= self.ai_next_allowed
                        and now - last_check >= self.ai_check_seconds):
                    last_check = now
                    self._launch_check(frame.copy())
                time.sleep(0.02)
        finally:
            if self.writer is not None:
                try:
                    self.writer.release()
                except Exception:
                    pass
                self.writer = None
                self.writer_size = None

    def _write(self, frame):
        now = time.time()
        h, w = frame.shape[:2]
        size = (w, h)
        need_new = (self.writer is None or self.writer_size != size or
                    (now - self.segment_start) >= self.seg_seconds)
        if need_new:
            if self.writer is not None:
                self.writer.release()
                self.writer = None
            self.segment_no += 1
            name = (datetime.now().strftime("rec_%Y%m%d_%H%M%S") +
                    f"_seg{self.segment_no:03d}.avi")
            path = os.path.join(VIDEO_DIR, name)
            # 间隔录屏：播放帧率与采集间隔一致，播放时每帧停留 capture_seconds 秒
            fps = 1.0 / max(1, self.capture_seconds)
            writer = cv2.VideoWriter(path, cv2.VideoWriter_fourcc(*"MJPG"),
                                     fps, size)
            if writer.isOpened():
                self.writer = writer
                self.writer_size = size
                self.segment_start = now
                self._post(lambda n=name: self._log(
                    f"[{self._ts()}] 开始录制片段：{n}\n"))
            else:
                self._post(lambda: self._log("视频文件创建失败，请检查磁盘权限。\n"))
                return
        if self.writer is not None:
            self.writer.write(frame)

    # ---------------- 条件命中自动问 AI ----------------
    def _comparison_frame(self, frame):
        """把上一次巡检画面放在左边、当前画面放在右边，方便模型对比变化。"""
        prev = self.prev_checked
        self.prev_checked = frame.copy()
        if prev is None:
            return frame
        try:
            h = max(prev.shape[0], frame.shape[0])
            canvas = np.full((h, prev.shape[1] + frame.shape[1], 3), 32, np.uint8)
            canvas[:prev.shape[0], :prev.shape[1]] = prev
            canvas[:frame.shape[0], prev.shape[1]:] = frame
            return canvas
        except Exception:
            return frame

    def _launch_check(self, frame):
        self.ai_checking = True
        cond = self.ai_condition
        pair = self._comparison_frame(frame)   # 左=上一帧，右=当前帧

        def work():
            ok = False
            try:
                ok, _ = analyzer.analyze(pair, "录屏画面条件巡检（左为上一帧，右为当前帧）", cond)
            except Exception as e:
                self._post(lambda msg=str(e): self._log(
                    f"[{self._ts()}] 条件判断失败：{msg}\n"))
            finally:
                self.ai_checking = False
            if ok and self.recording and not self.closing:
                self._post(lambda f=pair: self._ask_ai(f))

        threading.Thread(target=work, daemon=True, name="rec-ai-check").start()

    def _ask_ai(self, frame):
        now = time.time()
        if now < self.ai_next_allowed or self.ai_busy or not self.ai_condition:
            return
        self.ai_next_allowed = now + self.ai_cooldown
        cond = self.ai_condition
        question = (f"录屏中检测到满足设置的条件：{cond}。"
                    f"附图左边是上一帧、右边是当前帧，请对比说明发生了什么变化，"
                    f"并给出简短判断和建议。")
        try:
            self.hit_saver.force_save(frame)   # 命中画面也纳入数量上限，自动删最旧
        except Exception:
            pass
        self._ai(f"\n【条件命中 {self._ts()}】{question}\n")
        self._log(f"[{self._ts()}] 条件满足，已自动把画面送进 AI。\n")
        self.ai_busy = True

        def work():
            try:
                reply = self.chat_session.send(
                    question, frame, attach_label="录屏画面（左上一帧，右当前帧）")
            except Exception as e:
                reply = f"（对话失败）{e}\n请检查「视频聊天」设置里的 API Key、模型和网络。"
            self._post(lambda r=reply: self._show_answer(r))

        threading.Thread(target=work, daemon=True, name="rec-ai-ask").start()

    def _show_answer(self, reply):
        self.ai_busy = False
        self.ai_send_btn.configure(state=tk.NORMAL, text="发送")
        self._ai(f"【AI 回答】{reply}\n")
        if self.speak_var.get() and self.speaker is not None:
            self.speaker.speak(reply)

    # ---------------- AI 互动输入框 ----------------
    def _on_ai_return(self, event):
        """回车发送，Shift+回车换行（和「视频聊天」一致）。"""
        if event.state & 0x0001:
            return None
        self._send_ai_chat()
        return "break"

    def _send_ai_chat(self):
        if self.ai_busy:
            return
        text = zh.to_simplified(self.ai_entry.get("1.0", tk.END).strip())
        if not text:
            return
        frame = None
        if self.attach_var.get() and self.current_frame is not None:
            frame = self.current_frame.copy()
        self.ai_entry.delete("1.0", tk.END)
        self._ai(f"\n【你 {self._ts()}】{text}\n")
        self.ai_busy = True
        self.ai_send_btn.configure(state=tk.DISABLED, text="思考中")

        def work():
            try:
                reply = self.chat_session.send(
                    text, frame,
                    attach_label="录屏画面（手动提问）" if frame is not None else "")
            except Exception as e:
                reply = (f"（对话失败）{e}\n"
                         "请检查「视频聊天」设置里的 API Key、模型和网络。")
            self._post(lambda r=reply: self._show_answer(r))

        threading.Thread(target=work, daemon=True, name="rec-ai-chat").start()

    # ---------------- 退出 ----------------
    def _on_close(self):
        self.closing = True
        self.recording = False
        if self.thread is not None and self.thread.is_alive():
            self.thread.join(timeout=1.0)   # 最多等 1 秒，绝不卡住退出
        if self.writer is not None:
            try:
                self.writer.release()
            except Exception:
                pass
            self.writer = None
        try:
            self.speaker.close()
        except Exception:
            pass
        self.root.destroy()


if __name__ == "__main__":
    root = tk.Tk()
    RecorderApp(root)
    root.mainloop()
