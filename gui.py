"""视频聊天 - 图形界面版
双击"启动视频聊天.vbs"或桌面图标运行。点左上角「设置」填 API Key、选好选项，再启动即可。
"""
import os
import sys
import time
import queue
import base64
import threading
import importlib
from datetime import datetime

import tkinter as tk
from tkinter import ttk, messagebox, scrolledtext, filedialog, simpledialog

import cv2
import numpy as np
from PIL import Image, ImageTk, ImageGrab

import config
import analyzer
import notifier
import chat
import peer
import im
import polish
import speaker
import zh
import framestore
from detector import TriggerDetector

# 语音模块为可选：依赖缺失或出错时不影响主程序运行
try:
    import voice
    VOICE_AVAILABLE = voice.is_ready()
except Exception:
    voice = None
    VOICE_AVAILABLE = False

HERE = os.path.dirname(os.path.abspath(__file__))
ENV_PATH = os.path.join(HERE, ".env")

# 模型服务预设：(base_url, model)
PRESETS = {
    "通义千问 VL（推荐·国内直连）": (
        "https://dashscope.aliyuncs.com/compatible-mode/v1", "qwen-vl-max"),
    "DeepSeek（推荐·国内直连·便宜）": (
        "https://api.deepseek.com", "deepseek-flash"),
    "智谱 GLM-4V": (
        "https://open.bigmodel.cn/api/paas/v4", "glm-4v-plus"),
    "字节豆包（火山方舟）": (
        "https://ark.cn-beijing.volces.com/api/v3", "请填接入点ID"),
    "OpenAI GPT-4o": (
        "https://api.openai.com/v1", "gpt-4o-mini"),
}
PUSH_MODES = {
    "窗口内显示": (False, False),
    "窗口 + 微信(Server酱)": (True, False),
    "窗口 + 邮件": (False, True),
}


def read_env():
    """读取 .env 为字典。"""
    data = {}
    if not os.path.exists(ENV_PATH):
        return data
    with open(ENV_PATH, "r", encoding="utf-8") as f:
        for line in f:
            line = line.rstrip("\n")
            s = line.strip()
            if not s or s.startswith("#") or "=" not in s:
                continue
            k, v = s.split("=", 1)
            data[k.strip()] = v.strip()
    return data


def write_env(updates):
    """把 updates 写回 .env，保留其它行和注释。"""
    lines = []
    if os.path.exists(ENV_PATH):
        with open(ENV_PATH, "r", encoding="utf-8") as f:
            lines = f.readlines()
    keys = set(updates.keys())
    seen = set()
    out = []
    for line in lines:
        s = line.strip()
        matched = None
        if s and not s.startswith("#") and "=" in s:
            k = s.split("=", 1)[0].strip()
            if k in keys:
                matched = k
        if matched:
            out.append(f"{matched}={updates[matched]}\n")
            seen.add(matched)
        else:
            out.append(line)
    for k, v in updates.items():
        if k not in seen:
            out.append(f"{k}={v}\n")
    with open(ENV_PATH, "w", encoding="utf-8") as f:
        f.writelines(out)


class App:
    def __init__(self, root):
        self.root = root
        self.root.title("视频聊天")
        self.root.geometry("1220x800")
        self.root.minsize(1020, 700)

        self.running = False
        self.cap = None
        self.detector = None
        self.frame_q = queue.Queue(maxsize=2)
        self.result_q = queue.Queue()
        self.current_frame = None
        self.view_mode = "video"        # video=实时视频 | frame=截取帧 | photo=拍照 | screen=截屏 | friend=好友视频
        self.chat_attach = None         # 供对话附带的画面（截取帧/拍照/截屏保留的帧）
        self.chat_attach_label = ""     # 附带画面的来源说明
        # 后台线程要回到主线程做的事，统一放这里；有上限、轮询限流，绝不堆积
        self.ui_task_q = queue.Queue(maxsize=64)
        self.closing = False
        # 录屏已拆成独立程序 recorder.py，主程序不再有任何录屏线程/状态
        self.chat_session = chat.ChatSession()
        self.chat_busy = False
        self.recording = False          # 是否正在录音
        self.voice_stream = None        # 录音流
        self.voice_frames = []          # 录音数据

        # 好友连线：账号 IM（推荐）+ 房间直连（高级）
        self.im_server = None
        self.im = None
        self.im_friends = []
        self.friend_display = ""
        self.speaker = None      # 语音播报（控件建好后初始化）
        self.speak_status_q = queue.Queue()   # 播报状态由后台线程回报、主线程刷新
        self.relay_server = None
        self.peer = None
        self.peer_video_thread = None
        self.friend_frame_q = queue.Queue(maxsize=2)
        self.chat_target = "ai"         # ai | friend
        self.chat_buffers = {"ai": [], "friend": []}
        self.friend_video_on = True
        self.send_video_on = True

        # 告警截图：只在画面有变化时留一张，且总数有上限，避免塞满磁盘
        self.alert_saver = framestore.ChangeSaver(
            config.SAVE_DIR, threshold=config.SAVE_CHANGE_THRESHOLD,
            keep=config.SAVE_KEEP_MAX, min_gap=1.0, prefix="alert")

        self._build_ui()
        self._load_config_to_ui()
        self.speaker = speaker.Speaker(on_status=self._speak_status)
        self.root.after(60, self._poll_queues)
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)

    # ---------------- UI ----------------
    def _build_ui(self):
        main = ttk.Frame(self.root, padding=8)
        main.pack(fill=tk.BOTH, expand=True)

        # 主窗口只有监控区；配置项收进「设置」弹窗
        mon = ttk.Frame(main)
        mon.pack(fill=tk.BOTH, expand=True)

        bar = ttk.Frame(mon); bar.pack(fill=tk.X, pady=(0, 8))
        ttk.Button(bar, text="⚙ 设置", command=self._open_settings,
                   width=10).pack(side=tk.LEFT)
        self.start_btn = ttk.Button(bar, text="启动摄像头",
                                    command=self._toggle_camera, width=16)
        self.start_btn.pack(side=tk.LEFT, padx=(8, 0))
        ttk.Button(bar, text="好友连线", command=self._open_friend,
                   width=11).pack(side=tk.LEFT, padx=(8, 0))
        ttk.Button(bar, text="录屏程序", command=self._open_recorder,
                   width=11).pack(side=tk.LEFT, padx=(8, 0))
        ttk.Button(bar, text="手动截帧分析", command=self._manual,
                   width=16).pack(side=tk.LEFT, padx=8)
        self.status_var = tk.StringVar(value="未启动")
        ttk.Label(bar, textvariable=self.status_var, foreground="#888").pack(
            side=tk.LEFT, padx=10)
        ttk.Button(bar, text="重置布局", command=self._reset_layout,
                   width=10).pack(side=tk.RIGHT)

        # 监控区内部：左右可拖拽 —— 左=AI对话整列，右=摄像头+分析整列
        hpaned = tk.PanedWindow(mon, orient=tk.HORIZONTAL, sashwidth=8,
                                sashrelief=tk.RAISED, sashpad=0, borderwidth=0,
                                background="#c8c8c8")
        hpaned.pack(fill=tk.BOTH, expand=True)
        self.h_pw = hpaned

        # ===== 左整列：对话（AI / 好友 可切换，占满整个高度）=====
        self.chat_panel = ttk.LabelFrame(hpaned, text=" AI 对话 ", padding=8)
        chat_panel = self.chat_panel
        hpaned.add(chat_panel, minsize=300, stretch="always")
        chat_panel.columnconfigure(0, weight=1)
        chat_panel.rowconfigure(1, weight=1)

        # 聊天对象切换：AI 助手 <-> 好友，各保留自己的对话记录
        target_bar = ttk.Frame(chat_panel)
        target_bar.grid(row=0, column=0, sticky="ew", pady=(0, 4))
        ttk.Label(target_bar, text="聊天对象：").pack(side=tk.LEFT)
        self.target_var = tk.StringVar(value="AI 助手")
        self.target_cb = ttk.Combobox(target_bar, textvariable=self.target_var,
                                      values=["AI 助手", "好友"],
                                      state="readonly", width=10)
        self.target_cb.pack(side=tk.LEFT)
        self.target_cb.bind("<<ComboboxSelected>>", self._on_target_change)
        self.peer_state_var = tk.StringVar(value="")
        ttk.Label(target_bar, textvariable=self.peer_state_var,
                  foreground="#888").pack(side=tk.LEFT, padx=8)

        self.chat_view = scrolledtext.ScrolledText(chat_panel, wrap=tk.WORD, height=8,
                                                   font=("Microsoft YaHei", 10))
        self.chat_view.grid(row=1, column=0, sticky="nsew")
        self.chat_view.tag_config("u", foreground="#1a73e8")
        self.chat_view.tag_config("a", foreground="#188038")
        self.chat_view.tag_config("f", foreground="#7b1fa2")
        self.chat_view.tag_config("s", foreground="#888")
        self.chat_view.configure(state=tk.DISABLED)

        chat_ctrl = ttk.Frame(chat_panel)
        chat_ctrl.grid(row=2, column=0, sticky="ew", pady=(6, 0))
        self.attach_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(chat_ctrl, text="带上当前画面", variable=self.attach_var).pack(side=tk.LEFT)
        ttk.Button(chat_ctrl, text="清空对话", command=self._clear_chat, width=9).pack(side=tk.RIGHT)

        # 输入行：输入框 + 语音按钮 + 发送按钮，固定最底部、永远可见
        chat_input = ttk.Frame(chat_panel)
        chat_input.grid(row=3, column=0, sticky="ew", pady=(6, 0))
        chat_input.columnconfigure(0, weight=1)
        self.chat_entry = tk.Text(chat_input, height=2, wrap=tk.WORD,
                                  font=("Microsoft YaHei", 10))
        self.chat_entry.grid(row=0, column=0, sticky="ew")
        self.chat_entry.bind("<Return>", self._on_chat_return)  # 回车发送，Shift+回车换行
        self.mic_btn = ttk.Button(chat_input, text="语音", command=self._toggle_voice, width=8)
        self.mic_btn.grid(row=0, column=1, padx=(6, 0))
        self.send_btn = ttk.Button(chat_input, text="发送", command=self._send_chat, width=7)
        self.send_btn.grid(row=0, column=2, padx=(6, 0))
        if not VOICE_AVAILABLE:
            self.mic_btn.configure(state=tk.DISABLED)

        # AI 整理话语：口语化内容先改写成清楚的表达，用户确认后再发送
        polish_bar = ttk.Frame(chat_panel)
        polish_bar.grid(row=4, column=0, sticky="ew", pady=(4, 0))
        self.polish_btn = ttk.Button(polish_bar, text="AI 整理话语",
                                     command=self._polish_text, width=16)
        self.polish_btn.pack(side=tk.LEFT)
        self.polish_status_var = tk.StringVar(value="")
        ttk.Label(polish_bar, textvariable=self.polish_status_var,
                  foreground="#888", font=("", 9)).pack(side=tk.LEFT, padx=8)

        # 语音播报：把 AI 回复和好友消息读出来
        speak_bar = ttk.Frame(chat_panel)
        speak_bar.grid(row=5, column=0, sticky="ew", pady=(4, 0))
        self.speak_btn = ttk.Button(speak_bar, text="语音播报：关",
                                    command=self._toggle_speak, width=16)
        self.speak_btn.pack(side=tk.LEFT)
        self.speak_status_var = tk.StringVar(value="")
        ttk.Label(speak_bar, textvariable=self.speak_status_var,
                  foreground="#888", font=("", 9)).pack(side=tk.LEFT, padx=8)

        # ===== 右整列：上下可拖拽 —— 上=实时画面，下=分析结果 =====
        vpaned = tk.PanedWindow(hpaned, orient=tk.VERTICAL, sashwidth=8,
                                sashrelief=tk.RAISED, sashpad=0, borderwidth=0,
                                background="#c8c8c8")
        hpaned.add(vpaned, minsize=300, stretch="always")
        self.v_pw = vpaned

        # 右列上：画面区（两行工具条 + 画面）
        video_box = ttk.Frame(vpaned)
        video_box.rowconfigure(2, weight=1)
        video_box.columnconfigure(0, weight=1)

        mode_bar = ttk.Frame(video_box); mode_bar.grid(row=0, column=0, sticky="ew", pady=(0, 3))
        ttk.Label(mode_bar, text="画面模式：").pack(side=tk.LEFT)
        self.mode_var = tk.StringVar(value="视频模式")
        self.mode_combo = ttk.Combobox(
            mode_bar, textvariable=self.mode_var,
            values=["视频模式", "截取帧", "拍照模式", "截屏聊天", "好友视频"],
            state="readonly", width=12)
        self.mode_combo.pack(side=tk.LEFT, padx=(0, 6))
        self.mode_combo.bind("<<ComboboxSelected>>", self._on_mode_change)
        ttk.Button(mode_bar, text="截取当前帧", command=self._capture_frame,
                   width=12).pack(side=tk.LEFT, padx=(0, 5))
        ttk.Button(mode_bar, text="拍照保存", command=self._take_photo,
                   width=10).pack(side=tk.LEFT, padx=(0, 5))
        ttk.Button(mode_bar, text="截屏到对话", command=self._screen_to_chat,
                   width=11).pack(side=tk.LEFT, padx=(0, 5))
        ttk.Button(mode_bar, text="清空画面", command=self._clear_view,
                   width=9).pack(side=tk.LEFT)

        # 第二行工具条：上传图片；录屏已拆成独立程序，不在这里
        tool_bar2 = ttk.Frame(video_box)
        tool_bar2.grid(row=1, column=0, sticky="ew", pady=(0, 4))
        ttk.Button(tool_bar2, text="上传图片", command=self._upload_image,
                   width=10).pack(side=tk.LEFT)
        ttk.Label(tool_bar2,
                  text="录屏请用独立的「录屏程序」（顶栏按钮或 启动录屏.bat）",
                  foreground="#888", font=("", 9)).pack(side=tk.LEFT, padx=10)

        self.video_label = tk.Label(video_box, text="启动摄像头后显示实时画面",
                                    background="#1a1a1a", foreground="#888")
        self.video_label.grid(row=2, column=0, sticky="nsew")
        self.view_status = tk.StringVar(value="")
        ttk.Label(video_box, textvariable=self.view_status, foreground="#888",
                  font=("", 9)).grid(row=3, column=0, sticky="w", pady=(3, 0))
        vpaned.add(video_box, minsize=130, height=210, stretch="always")

        # 右列下：分析结果
        log_panel = ttk.LabelFrame(vpaned, text=" 分析结果（大模型告警） ", padding=8)
        vpaned.add(log_panel, minsize=120, stretch="always")
        log_panel.columnconfigure(0, weight=1)
        log_panel.rowconfigure(0, weight=1)
        self.log = scrolledtext.ScrolledText(log_panel, wrap=tk.WORD, height=8,
                                             font=("Microsoft YaHei", 10))
        self.log.grid(row=0, column=0, sticky="nsew")
        self.log.configure(state=tk.DISABLED)
        ttk.Button(log_panel, text="清空记录", command=self._clear_log,
                   width=10).grid(row=1, column=0, sticky="e", pady=(6, 0))

        # 隐藏的设置窗口（所有配置控件都在这里，点「设置」按钮才显示）
        self._build_settings_window()
        # 好友连线窗口（点顶栏「好友连线」才显示）
        self._build_friend_window()

        tip = "你好！可以问我画面里发生了什么。勾选“带上当前画面”后我能边看边答。"
        tip += "\n画面模式：视频模式(实时) / 截取帧(定格一帧) / 拍照(存照片) / 截屏聊天(截整个屏幕提问) / 好友视频。"
        tip += "\n想让大模型看懂一张已有图片：点“上传图片”选本地图片，或先拍照；然后直接在左边问它图里是什么。图片会存到 uploads/、photos/ 目录。"
        tip += "\n录屏是独立的一套程序：点顶栏「录屏程序」或双击「启动录屏.bat」打开，与摄像头/本窗口完全分开，互不干扰。"
        tip += "\n好友视频：点顶栏「好友连线」→「账号」页，一方启动账号服务，双方注册登录、添加好友后即可视频呼叫；也可切到「房间直连」页用房间号连接。接通后画面自动切到“好友视频”、左侧切到“好友”。"
        tip += "\n输入框下方「AI 整理话语」：把口语化的话交给大模型整理成条理清楚的表达，回填输入框后由你确认再发送。"
        tip += "\n「语音播报：关」点一下变「开」，之后 AI 回复、好友消息、告警分析结果都会自动逐句朗读；按钮旁会显示待读句数，再点一下关闭并打断当前朗读。语音识别、模型回复与播报统一使用简体中文。"
        tip += "\n录屏程序里也有自己的「录屏设置」：可写一条自然语言条件，画面满足条件时自动问 AI 并在那个窗口显示答案。"
        tip += "\n“清空画面”可清掉定格的画面和对话附图。"
        if VOICE_AVAILABLE:
            tip += "\n点“语音”说话，再点“停止录音”转成文字（首次需联网下载语音模型，之后离线可用）。"
        tip += "\n需要改模型、触发条件或 Key，点左上角「⚙ 设置」。"
        self._append_chat("助手", tip)

    # ---------------- 设置弹窗 ----------------
    def _build_settings_window(self):
        """创建配置弹窗（初始隐藏），主窗口点「设置」才显示。"""
        win = tk.Toplevel(self.root)
        win.title("设置 - 视频聊天")
        win.geometry("800x690")
        win.resizable(False, False)
        win.withdraw()
        win.protocol("WM_DELETE_WINDOW", self._close_settings)
        self.settings_win = win

        cfg = ttk.Frame(win, padding=16)
        cfg.pack(fill=tk.BOTH, expand=True)

        # --- 模型与密钥 ---
        ttk.Label(cfg, text="模型与密钥",
                  font=("Microsoft YaHei", 10, "bold")).pack(anchor=tk.W, pady=(0, 6))
        row1 = ttk.Frame(cfg); row1.pack(fill=tk.X, pady=4)
        ttk.Label(row1, text="模型服务：", width=12).pack(side=tk.LEFT)
        self.preset_var = tk.StringVar()
        self.preset_cb = ttk.Combobox(row1, textvariable=self.preset_var,
                                      values=list(PRESETS.keys()), state="readonly", width=34)
        self.preset_cb.pack(side=tk.LEFT, padx=(0, 16))
        self.preset_cb.bind("<<ComboboxSelected>>", self._on_preset)
        ttk.Label(row1, text="API Key：", width=10).pack(side=tk.LEFT)
        self.key_var = tk.StringVar()
        self.key_entry = ttk.Entry(row1, textvariable=self.key_var, show="*", width=42)
        self.key_entry.pack(side=tk.LEFT)
        self.show_key_var = tk.BooleanVar()
        ttk.Checkbutton(row1, text="显示", variable=self.show_key_var,
                        command=self._toggle_key).pack(side=tk.LEFT, padx=6)

        # --- 监控与告警 ---
        ttk.Label(cfg, text="监控与告警",
                  font=("Microsoft YaHei", 10, "bold")).pack(anchor=tk.W, pady=(14, 6))
        row2 = ttk.Frame(cfg); row2.pack(fill=tk.X, pady=4)
        ttk.Label(row2, text="触发方式：", width=12).pack(side=tk.LEFT)
        self.trigger_var = tk.StringVar()
        self.trigger_cb = ttk.Combobox(row2, textvariable=self.trigger_var,
                     values=["画面突变（省流量）", "AI 定时巡检（按条件判断）", "手动（空格键）"],
                     state="readonly", width=24)
        self.trigger_cb.pack(side=tk.LEFT, padx=(0, 16))
        self.trigger_cb.bind("<<ComboboxSelected>>", self._on_trigger_change)
        ttk.Label(row2, text="告警推送：", width=10).pack(side=tk.LEFT)
        self.push_var = tk.StringVar()
        ttk.Combobox(row2, textvariable=self.push_var,
                     values=list(PUSH_MODES.keys()), state="readonly", width=24).pack(side=tk.LEFT)

        # 触发条件输入框（用户用自然语言自己填）
        cond_row = ttk.Frame(cfg); cond_row.pack(fill=tk.X, pady=(6, 2))
        ttk.Label(cond_row, text="触发条件：", width=12, anchor="nw").pack(side=tk.LEFT, pady=3)
        self.cond_text = tk.Text(cond_row, height=2, width=70, wrap=tk.WORD)
        self.cond_text.pack(side=tk.LEFT, fill=tk.X, expand=True)
        ttk.Label(cfg, text="  用一句话描述什么情况才告警，例如：画面中出现有人大声争吵、哭泣或情绪激动。留空则任何触发都告警。",
                  foreground="#888", font=("", 9)).pack(anchor=tk.W)

        row3 = ttk.Frame(cfg); row3.pack(fill=tk.X, pady=4)
        ttk.Label(row3, text="灵敏度：", width=12).pack(side=tk.LEFT)
        self.sens_var = tk.IntVar(value=5000)
        self.sens_scale = tk.Scale(row3, from_=1000, to=30000, resolution=1000,
                 orient=tk.HORIZONTAL, variable=self.sens_var, length=180, showvalue=True)
        self.sens_scale.pack(side=tk.LEFT)
        ttk.Label(row3, text="← 更敏感   更保守 →", foreground="#888").pack(side=tk.LEFT, padx=8)
        ttk.Label(row3, text="巡检间隔(秒)：", width=13).pack(side=tk.LEFT, padx=(16, 0))
        self.poll_var = tk.IntVar(value=15)
        tk.Spinbox(row3, from_=3, to=300, textvariable=self.poll_var, width=6).pack(side=tk.LEFT)

        # 留图设置：只在画面发生变化时保存截图，且限制总数
        save_row = ttk.Frame(cfg); save_row.pack(fill=tk.X, pady=(10, 2))
        self.save_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(save_row, text="画面有变化时留截图",
                        variable=self.save_var).pack(side=tk.LEFT)
        ttk.Label(save_row, text="变化阈值：", width=10).pack(side=tk.LEFT, padx=(12, 0))
        self.save_th_var = tk.IntVar(value=10)
        tk.Spinbox(save_row, from_=2, to=100, textvariable=self.save_th_var,
                   width=5).pack(side=tk.LEFT)
        ttk.Label(save_row, text="最多保留：", width=10).pack(side=tk.LEFT, padx=(12, 0))
        self.save_keep_var = tk.IntVar(value=30)
        tk.Spinbox(save_row, from_=1, to=500, textvariable=self.save_keep_var,
                   width=5).pack(side=tk.LEFT)
        ttk.Label(save_row, text="张（超出自动删最旧）", foreground="#888",
                  font=("", 9)).pack(side=tk.LEFT, padx=(3, 0))
        ttk.Label(cfg, text="  阈值越小越容易判定为“有变化”；静止不动的画面只留第一张，不会反复存图。",
                  foreground="#888", font=("", 9)).pack(anchor=tk.W)

        ttk.Label(cfg, text="录屏设置已移到独立的「录屏程序」窗口（顶栏「录屏程序」按钮或 启动录屏.bat）。",
                  foreground="#888", font=("", 9)).pack(anchor=tk.W, pady=(14, 0))

        row4 = ttk.Frame(cfg); row4.pack(fill=tk.X, pady=(16, 0))
        self.cfg_status = ttk.Label(row4, text="", foreground="#2a7")
        self.cfg_status.pack(side=tk.LEFT, padx=(6, 12))
        ttk.Button(row4, text="关闭", command=self._close_settings,
                   width=10).pack(side=tk.RIGHT)
        ttk.Button(row4, text="保存并关闭", command=self._save_config,
                   width=14).pack(side=tk.RIGHT, padx=(0, 8))

    def _open_recorder(self):
        """启动独立的录屏程序：另一个进程、另一个窗口，与本程序互不干扰。"""
        import subprocess
        try:
            subprocess.Popen([sys.executable, os.path.join(HERE, "recorder.py")],
                             cwd=HERE, close_fds=True)
            self._append_log(f"[{self._ts()}] 已打开独立的录屏程序。\n")
        except Exception as e:
            messagebox.showerror(
                "启动失败",
                f"无法打开录屏程序：{e}\n也可以双击目录里的「启动录屏.bat」。")

    def _open_settings(self):
        """显示设置弹窗，并刷新为当前已保存的配置。"""
        self._load_config_to_ui()
        self.settings_win.deiconify()
        self.settings_win.lift()
        self.settings_win.transient(self.root)
        self.settings_win.grab_set()
        self.settings_win.focus_set()

    def _close_settings(self):
        """隐藏设置弹窗（不销毁，保留控件引用供程序读写）。"""
        try:
            self.settings_win.grab_release()
        except Exception:
            pass
        self.settings_win.withdraw()

    # ---------------- 好友连线窗口 ----------------
    def _build_friend_window(self):
        """好友弹窗：账号模式（推荐）+ 房间直连模式（高级）。"""
        win = tk.Toplevel(self.root)
        win.title("好友与连线 - 视频聊天")
        win.geometry("700x620")
        win.resizable(False, False)
        win.withdraw()
        win.protocol("WM_DELETE_WINDOW", self._close_friend)
        self.friend_win = win
        outer = ttk.Frame(win, padding=12)
        outer.pack(fill=tk.BOTH, expand=True)
        nb = ttk.Notebook(outer)
        nb.pack(fill=tk.BOTH, expand=True)
        self.friend_nb = nb

        # ===== 账号页（微信式）=====
        acc = ttk.Frame(nb, padding=12)
        nb.add(acc, text="账号（推荐）")
        ttk.Label(acc, text="注册账号后添加好友，好友之间可以直接视频连线",
                  font=("Microsoft YaHei", 11, "bold")).pack(anchor=tk.W, pady=(0, 10))
        svr = ttk.Frame(acc); svr.pack(fill=tk.X, pady=3)
        ttk.Label(svr, text="账号服务：", width=13).pack(side=tk.LEFT)
        self.im_host_var = tk.StringVar(value="127.0.0.1")
        self.im_port_var = tk.StringVar(value="9001")
        ttk.Entry(svr, textvariable=self.im_host_var, width=18).pack(side=tk.LEFT)
        ttk.Label(svr, text=":").pack(side=tk.LEFT)
        ttk.Entry(svr, textvariable=self.im_port_var, width=7).pack(side=tk.LEFT)
        ttk.Button(svr, text="启动本机账号服务", command=self._start_im_server,
                   width=17).pack(side=tk.LEFT, padx=8)

        auth = ttk.Frame(acc); auth.pack(fill=tk.X, pady=6)
        ttk.Label(auth, text="账号：", width=13).pack(side=tk.LEFT)
        self.im_user_var = tk.StringVar(value="")
        ttk.Entry(auth, textvariable=self.im_user_var, width=22).pack(side=tk.LEFT)
        ttk.Label(auth, text="密码：").pack(side=tk.LEFT, padx=(8, 0))
        self.im_pass_var = tk.StringVar(value="")
        ttk.Entry(auth, textvariable=self.im_pass_var, show="*",
                  width=18).pack(side=tk.LEFT)

        bar = ttk.Frame(acc); bar.pack(fill=tk.X, pady=4)
        ttk.Label(bar, text="", width=13).pack(side=tk.LEFT)
        self.im_login_btn = ttk.Button(bar, text="登录", command=self._im_login,
                                       width=10)
        self.im_login_btn.pack(side=tk.LEFT)
        ttk.Button(bar, text="注册", command=self._im_register,
                   width=10).pack(side=tk.LEFT, padx=8)
        self.im_logout_btn = ttk.Button(bar, text="退出登录",
                                        command=self._im_logout, width=11,
                                        state=tk.DISABLED)
        self.im_logout_btn.pack(side=tk.LEFT)
        self.im_status_var = tk.StringVar(value="尚未登录")
        ttk.Label(acc, textvariable=self.im_status_var, foreground="#2a7",
                  wraplength=640, justify=tk.LEFT).pack(anchor=tk.W, pady=(8, 4))

        ttk.Separator(acc).pack(fill=tk.X, pady=8)
        fl = ttk.Frame(acc); fl.pack(fill=tk.BOTH, expand=True)
        ttk.Label(fl, text="我的好友：").pack(anchor=tk.W)
        list_wrap = ttk.Frame(fl); list_wrap.pack(fill=tk.BOTH, expand=True, pady=4)
        self.friend_listbox = tk.Listbox(list_wrap, height=8,
                                         font=("Microsoft YaHei", 10))
        sb = ttk.Scrollbar(list_wrap, orient=tk.VERTICAL,
                           command=self.friend_listbox.yview)
        self.friend_listbox.configure(yscrollcommand=sb.set)
        self.friend_listbox.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        sb.pack(side=tk.RIGHT, fill=tk.Y)
        fb = ttk.Frame(fl); fb.pack(fill=tk.X, pady=4)
        ttk.Button(fb, text="刷新好友", command=self._im_refresh,
                   width=11).pack(side=tk.LEFT)
        ttk.Button(fb, text="添加好友", command=self._im_add_friend,
                   width=11).pack(side=tk.LEFT, padx=6)
        self.im_call_btn = ttk.Button(fb, text="视频呼叫",
                                      command=self._im_call, width=11,
                                      state=tk.DISABLED)
        self.im_call_btn.pack(side=tk.LEFT, padx=6)
        self.im_hangup_btn = ttk.Button(fb, text="挂断",
                                        command=self._im_hangup, width=9,
                                        state=tk.DISABLED)
        self.im_hangup_btn.pack(side=tk.LEFT)
        ttk.Label(acc, text="注册步骤：① 一方先点上方「启动本机账号服务」（只需一次）；"
                           "② 填账号和密码点「注册」，注册成功会自动登录；"
                           "③ 到「通讯录」搜索对方账号并添加好友，对方同意后即可互相呼叫。",
                  foreground="#1a73e8", font=("", 9), wraplength=640,
                  justify=tk.LEFT).pack(anchor=tk.W, pady=(6, 0))
        ttk.Label(acc, text="提示：添加好友时填对方的账号名，对方收到申请并同意后即可互相呼叫。"
                           "接听来电后画面自动切到「好友视频」，左侧对话自动切到「好友」。",
                  foreground="#888", font=("", 9), wraplength=640,
                  justify=tk.LEFT).pack(anchor=tk.W, pady=(6, 0))

        # ===== 通讯录页 =====
        book = ttk.Frame(nb, padding=12)
        nb.add(book, text="通讯录")
        ttk.Label(book, text="通讯录（注册用户一览）",
                  font=("Microsoft YaHei", 11, "bold")).pack(anchor=tk.W, pady=(0, 8))
        sr = ttk.Frame(book); sr.pack(fill=tk.X, pady=4)
        ttk.Label(sr, text="搜索账号：").pack(side=tk.LEFT)
        self.book_search_var = tk.StringVar(value="")
        ttk.Entry(sr, textvariable=self.book_search_var, width=26).pack(side=tk.LEFT)
        ttk.Button(sr, text="搜索", command=self._book_search,
                   width=8).pack(side=tk.LEFT, padx=6)
        ttk.Button(sr, text="刷新", command=self._book_refresh,
                   width=8).pack(side=tk.LEFT)
        self.book_tree = ttk.Treeview(
            book, columns=("name", "state", "rel"), show="headings", height=11)
        self.book_tree.heading("name", text="账号")
        self.book_tree.heading("state", text="状态")
        self.book_tree.heading("rel", text="关系")
        self.book_tree.column("name", width=180, anchor=tk.W)
        self.book_tree.column("state", width=80, anchor=tk.CENTER)
        self.book_tree.column("rel", width=80, anchor=tk.CENTER)
        self.book_tree.pack(fill=tk.BOTH, expand=True, pady=4)
        bb = ttk.Frame(book); bb.pack(fill=tk.X, pady=4)
        ttk.Button(bb, text="添加好友", command=self._book_add,
                   width=11).pack(side=tk.LEFT)
        self.book_call_btn = ttk.Button(bb, text="视频呼叫",
                                        command=self._book_call, width=11)
        self.book_call_btn.pack(side=tk.LEFT, padx=6)
        self.book_chat_btn = ttk.Button(bb, text="发消息",
                                        command=self._book_chat, width=10)
        self.book_chat_btn.pack(side=tk.LEFT)
        self.book_status_var = tk.StringVar(value="登录后自动加载通讯录")
        ttk.Label(book, textvariable=self.book_status_var, foreground="#888",
                  font=("", 9), wraplength=640,
                  justify=tk.LEFT).pack(anchor=tk.W, pady=(6, 0))

        # ===== 房间直连页（保留原方式）=====
        direct = ttk.Frame(nb, padding=12)
        nb.add(direct, text="房间直连（高级）")
        self.peer_host_var = tk.StringVar(value="127.0.0.1")
        self.peer_port_var = tk.StringVar(value="9000")
        self.peer_room_var = tk.StringVar(value="default")
        self.peer_name_var = tk.StringVar(value="我")
        for label, var, width in (
                ("中继服务器：", self.peer_host_var, 34),
                ("端口：", self.peer_port_var, 34),
                ("房间号：", self.peer_room_var, 34),
                ("我的昵称：", self.peer_name_var, 34)):
            r = ttk.Frame(direct); r.pack(fill=tk.X, pady=3)
            ttk.Label(r, text=label, width=13).pack(side=tk.LEFT)
            ttk.Entry(r, textvariable=var, width=width).pack(side=tk.LEFT)
        relay_bar = ttk.Frame(direct); relay_bar.pack(fill=tk.X, pady=(12, 4))
        ttk.Label(relay_bar, text="中继服务：", width=13).pack(side=tk.LEFT)
        ttk.Button(relay_bar, text="启动本机中继", command=self._start_relay,
                   width=14).pack(side=tk.LEFT)
        ttk.Button(relay_bar, text="停止本机中继", command=self._stop_relay,
                   width=14).pack(side=tk.LEFT, padx=8)
        conn_bar = ttk.Frame(direct); conn_bar.pack(fill=tk.X, pady=6)
        ttk.Label(conn_bar, text="连接：", width=13).pack(side=tk.LEFT)
        self.peer_connect_btn = ttk.Button(conn_bar, text="连接好友",
                                           command=self._connect_peer, width=12)
        self.peer_connect_btn.pack(side=tk.LEFT)
        self.peer_disconnect_btn = ttk.Button(conn_bar, text="断开",
                                              command=self._disconnect_peer,
                                              width=10, state=tk.DISABLED)
        self.peer_disconnect_btn.pack(side=tk.LEFT, padx=8)
        opt = ttk.Frame(direct); opt.pack(fill=tk.X, pady=(6, 2))
        self.friend_video_var = tk.BooleanVar(value=True)
        self.send_video_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(opt, text="连接后切到好友视频",
                        variable=self.friend_video_var).pack(side=tk.LEFT)
        ttk.Checkbutton(opt, text="向好友发送我的摄像头画面",
                        variable=self.send_video_var).pack(side=tk.LEFT, padx=12)
        self.friend_status_var = tk.StringVar(value="尚未连接")
        ttk.Label(direct, textvariable=self.friend_status_var, foreground="#2a7",
                  wraplength=640, justify=tk.LEFT).pack(anchor=tk.W, pady=(8, 4))
        ttk.Label(direct, text="一方点「启动本机中继」，双方填同一服务器 IP、端口和房间号后点「连接好友」。"
                              "不在同一局域网时需公网 IP 与端口映射。",
                  foreground="#888", font=("", 9), wraplength=640,
                  justify=tk.LEFT).pack(anchor=tk.W)

    def _open_friend(self):
        self.friend_win.deiconify()
        self.friend_win.lift()
        self.friend_win.transient(self.root)
        self.friend_win.grab_set()
        self.friend_win.focus_set()

    def _close_friend(self):
        try:
            self.friend_win.grab_release()
        except Exception:
            pass
        self.friend_win.withdraw()

    # ---------------- 账号 IM（微信式）----------------
    def _im_endpoint(self):
        host = self.im_host_var.get().strip() or "127.0.0.1"
        port = int(self.im_port_var.get().strip())
        if not (1 < port < 65536):
            raise ValueError("端口范围 2-65535")
        return host, port

    def _start_im_server(self):
        if self.im_server is not None:
            self.im_status_var.set("本机账号服务已在运行")
            return
        try:
            _, port = self._im_endpoint()
            self.im_server = im.IMServer("0.0.0.0", port).start()
            self.im_status_var.set(
                f"账号服务已启动，监听 0.0.0.0:{port}（数据存 im_server.db）")
        except Exception as e:
            messagebox.showerror("启动失败", f"无法启动账号服务：{e}",
                                 parent=self.friend_win)

    def _im_run(self, fn, busy="处理中…"):
        """账号操作放后台线程，结果回主线程处理。"""
        self.im_status_var.set(busy)

        def work():
            try:
                result = fn()
            except Exception as e:
                result = {"ok": False, "detail": str(e)}
            self.root.after(0, lambda: self._im_dispatch(result))

        threading.Thread(target=work, daemon=True).start()

    def _im_dispatch(self, result):
        """子类重写式分发：按钮操作把 action 带在结果里。"""
        action = result.get("action")
        ok = result.get("ok", False)
        if action == "login":
            if ok:
                user = result.get("user", "")
                self.im_status_var.set(f"已登录：{user}")
                self.im_login_btn.configure(state=tk.DISABLED)
                self.im_logout_btn.configure(state=tk.NORMAL)
                self._im_render_friends(result.get("friends", []))
                self._book_refresh()
            else:
                messagebox.showerror("登录失败", result.get("detail", "未知错误"),
                                     parent=self.friend_win)
        elif action == "register":
            if ok:
                messagebox.showinfo("注册成功", "账号已创建，已自动为你登录。",
                                    parent=self.friend_win)
                self._im_login()
            else:
                messagebox.showerror("注册失败", result.get("detail", "未知错误"),
                                     parent=self.friend_win)
        elif action in ("add", "refresh", "accept"):
            if ok:
                self.im_status_var.set(result.get("detail", "已完成"))
                self._im_render_friends(result.get("friends", []))
            else:
                messagebox.showerror("操作失败", result.get("detail", "未知错误"),
                                     parent=self.friend_win)
        elif action == "call":
            if ok:
                self.im_status_var.set(result.get("detail", "已呼叫，等待接听…"))
                self.im_hangup_btn.configure(state=tk.NORMAL)
            else:
                messagebox.showerror("呼叫失败", result.get("detail", "未知错误"),
                                     parent=self.friend_win)
        elif action == "reject":
            if ok:
                self.im_status_var.set("已拒绝来电")
        elif action == "hangup":
            self.im_status_var.set("已挂断")
            self._reset_call_ui()
        elif action == "book":
            users = result.get("users", [])
            self.book_users = users
            for row in self.book_tree.get_children():
                self.book_tree.delete(row)
            for u in users:
                name = u.get("name", "")
                state = "在线" if u.get("online") else "离线"
                rel = "自己" if u.get("friend") and name == getattr(self.im, "user", "") else (
                    "好友" if u.get("friend") else "—")
                self.book_tree.insert("", tk.END, values=(name, state, rel))
            kw = result.get("keyword", "")
            self.book_status_var.set(
                f"共 {len(users)} 个账号" + (f"（搜索：{kw}）" if kw else ""))

    def _im_ensure_client(self):
        if self.im is not None and self.im.connected:
            return self.im
        host, port = self._im_endpoint()
        client = im.IMClient(host, port, on_event=self._on_im_event)
        try:
            client.connect()
        except Exception as e:
            raise ConnectionError(
                f"连不上账号服务 {host}:{port}。请先点「启动本机账号服务」"
                f"（或双击 启动账号服务.bat）。原始错误：{e}")
        self.im = client
        return client

    def _im_login(self):
        user = self.im_user_var.get().strip()
        pwd = self.im_pass_var.get()
        if not user or not pwd:
            messagebox.showwarning("提示", "请填写账号和密码。", parent=self.friend_win)
            return

        def work():
            client = self._im_ensure_client()
            r = client.login(user, pwd)
            r["action"] = "login"
            r["user"] = user
            return r

        self._im_run(work, "登录中…")

    def _im_register(self):
        user = self.im_user_var.get().strip()
        pwd = self.im_pass_var.get()
        if not user or not pwd:
            messagebox.showwarning("提示", "请填写账号和密码。", parent=self.friend_win)
            return

        def work():
            client = self._im_ensure_client()
            r = client.register(user, pwd)
            r["action"] = "register"
            return r

        self._im_run(work, "注册中…")

    def _im_logout(self):
        if self.im is not None:
            client = self.im
            self.im = None
            self.im_friends = []
            try:
                client.close()
            except Exception:
                pass
        self.friend_listbox.delete(0, tk.END)
        self.im_login_btn.configure(state=tk.NORMAL)
        self.im_logout_btn.configure(state=tk.DISABLED)
        self.im_call_btn.configure(state=tk.DISABLED)
        self._reset_call_ui()
        self.im_status_var.set("已退出登录")

    def _im_refresh(self):
        if self.im is None or not self.im.connected:
            messagebox.showinfo("提示", "请先登录账号。", parent=self.friend_win)
            return

        def work():
            r = self.im.list_friends()
            r["action"] = "refresh"
            return r

        self._im_run(work, "正在刷新好友…")

    def _im_render_friends(self, friends):
        self.im_friends = list(friends or [])
        self.friend_listbox.delete(0, tk.END)
        for item in self.im_friends:
            state = "在线" if item.get("online") else "离线"
            self.friend_listbox.insert(tk.END, f"{item.get('name', '')}  [{state}]")
        self.im_call_btn.configure(state=tk.NORMAL if self.im_friends else tk.DISABLED)

    def _im_selected(self):
        sel = self.friend_listbox.curselection()
        if not sel or not self.im_friends:
            return None
        return self.im_friends[sel[0]].get("name", "")

    def _im_add_friend(self):
        if self.im is None or not self.im.connected:
            messagebox.showinfo("提示", "请先登录账号。", parent=self.friend_win)
            return
        target = simpledialog.askstring("添加好友", "输入对方账号名：",
                                        parent=self.friend_win)
        if not target or not target.strip():
            return
        target = target.strip()

        def work():
            r = self.im.add_friend(target)
            r["action"] = "add"
            r["friends"] = self.im.list_friends().get("friends", [])
            return r

        self._im_run(work, "正在发送好友申请…")

    def _im_call(self):
        if self.im is None or not self.im.connected:
            messagebox.showinfo("提示", "请先登录账号。", parent=self.friend_win)
            return
        target = self._im_selected()
        if not target:
            messagebox.showinfo("提示", "先在好友列表里选中一个人。",
                                parent=self.friend_win)
            return

        def work():
            r = self.im.call(target)
            r["action"] = "call"
            return r

        self._im_run(work, f"正在呼叫 {target}…")

    def _im_hangup(self):
        if self.im is None or not self.im.connected:
            return

        def work():
            try:
                r = self.im.hangup()
            except Exception as e:
                r = {"ok": False, "detail": str(e)}
            r["action"] = "hangup"
            return r

        self._im_run(work, "正在挂断…")

    # ---------------- 通讯录 ----------------
    def _book_refresh(self, keyword=None):
        if self.im is None or not self.im.connected:
            self.book_status_var.set("请先登录账号后再查看通讯录")
            return
        kw = self.book_search_var.get().strip() if keyword is None else keyword

        def work():
            r = self.im.list_users(kw)
            r["action"] = "book"
            r["keyword"] = kw
            return r

        self._im_run(work, "正在加载通讯录…")

    def _book_search(self):
        self._book_refresh()

    def _book_selected(self):
        sel = self.book_tree.selection()
        if not sel:
            return None
        name = self.book_tree.item(sel[0], "values")[0]
        for u in getattr(self, "book_users", []):
            if u.get("name") == name:
                return u
        return None

    def _book_add(self):
        u = self._book_selected()
        if not u:
            messagebox.showinfo("提示", "先在通讯录里选中一个账号。",
                                parent=self.friend_win)
            return
        if u.get("friend"):
            messagebox.showinfo("提示", "对方已经是你的好友。",
                                parent=self.friend_win)
            return
        target = u.get("name", "")

        def work():
            r = self.im.add_friend(target)
            r["action"] = "add"
            r["friends"] = self.im.list_friends().get("friends", [])
            return r

        self._im_run(work, f"正在添加 {target}…")

    def _book_call(self):
        u = self._book_selected()
        if not u:
            messagebox.showinfo("提示", "先在通讯录里选中一个账号。",
                                parent=self.friend_win)
            return
        if not u.get("friend"):
            messagebox.showinfo("提示", "先把对方添加为好友再呼叫。",
                                parent=self.friend_win)
            return
        if not u.get("online"):
            messagebox.showinfo("提示", "对方当前不在线。",
                                parent=self.friend_win)
            return
        target = u.get("name", "")

        def work():
            r = self.im.call(target)
            r["action"] = "call"
            return r

        self._im_run(work, f"正在呼叫 {target}…")

    def _book_chat(self):
        u = self._book_selected()
        if not u:
            messagebox.showinfo("提示", "先在通讯录里选中一个账号。",
                                parent=self.friend_win)
            return
        if not u.get("friend"):
            messagebox.showinfo("提示", "先把对方添加为好友再发消息。",
                                parent=self.friend_win)
            return
        self.friend_display = u.get("name", "")
        self.target_var.set("好友")
        self._on_target_change()
        self._append_chat(
            "提示", f"现在与 {self.friend_display} 对话，输入后点「发送」即可。",
            target="friend", tag="s")
        self._close_friend()
        self.chat_entry.focus_set()

    def _reset_call_ui(self):
        self.im_hangup_btn.configure(state=tk.DISABLED)
        self.peer_state_var.set("")
        if self.view_mode == "friend":
            self.mode_var.set("视频模式")
            self._on_mode_change()

    def _switch_to_friend_call(self, who):
        self.friend_display = who
        self.target_var.set("好友")
        self._on_target_change()
        self.mode_var.set("好友视频")
        self._on_mode_change()
        self.peer_state_var.set(f"与 {who} 通话中")
        self.im_hangup_btn.configure(state=tk.NORMAL)
        self.im_status_var.set(f"正在与 {who} 视频通话")
        if not self.chat_buffers.get("friend"):
            self._append_chat(
                "提示", f"已与 {who} 接通，输入消息即可发送。",
                target="friend", tag="s")
        self._ensure_video_sender()

    def _on_im_event(self, msg):
        # 服务端推送在接收线程，所有 UI 操作转回主线程
        self.root.after(0, lambda: self._on_im_event_ui(msg))

    def _on_im_event_ui(self, msg):
        t = msg.get("type")
        who = msg.get("from", "")
        if t == "FRIEND_REQUEST":
            yes = messagebox.askyesno(
                "好友申请", f"{who} 想加你为好友，是否同意？",
                parent=self.friend_win)
            if yes:
                def work():
                    r = self.im.accept_friend(who)
                    r["action"] = "accept"
                    r["friends"] = self.im.list_friends().get("friends", [])
                    return r
                self._im_run(work, f"正在添加 {who}…")
        elif t == "FRIEND_ACCEPTED":
            messagebox.showinfo("好友", f"{who} 同意了你的好友申请。",
                                parent=self.friend_win)
            self._im_refresh()
        elif t == "CALL":
            if self.im and self.im.peer_name:
                self.im.call_reject(who)
                return
            yes = messagebox.askyesno(
                "视频来电", f"{who} 邀请你视频通话，是否接听？",
                parent=self.friend_win)
            if yes:
                def work():
                    r = self.im.call_accept(who)
                    self.root.after(0, lambda: (
                        self._switch_to_friend_call(who),
                        self.im_status_var.set(f"正在与 {who} 视频通话")))
                    return r
                threading.Thread(target=work, daemon=True).start()
            else:
                def reject():
                    self.im.call_reject(who)
                threading.Thread(target=reject, daemon=True).start()
        elif t == "CALL_ACCEPTED":
            self._switch_to_friend_call(who)
        elif t == "CALL_REJECTED":
            self.im_status_var.set(f"{who} 拒绝了通话")
            self._reset_call_ui()
        elif t == "HANGUP":
            self.im_status_var.set(f"{who} 已挂断")
            self._reset_call_ui()
        elif t == "CHAT":
            self.friend_display = who
            self._append_chat(
                "好友", f"[{who}] {msg.get('text', '')}", target="friend")
            if self.speaker is not None:
                self.speaker.speak(msg.get("text", ""))
            if self.chat_target != "friend":
                self.peer_state_var.set(f"收到 {who} 的消息，切到“好友”查看")
        elif t == "VIDEO":
            self.friend_display = who
            try:
                raw = base64.b64decode(msg.get("jpeg", ""))
                frame = cv2.imdecode(np.frombuffer(raw, dtype=np.uint8),
                                     cv2.IMREAD_COLOR)
                if frame is not None:
                    if self.friend_frame_q.full():
                        try:
                            self.friend_frame_q.get_nowait()
                        except queue.Empty:
                            pass
                    self.friend_frame_q.put(frame)
            except Exception:
                pass
        elif t in ("KICKED", "DISCONNECTED"):
            self._im_logout()
            self.im_status_var.set("连接已断开，请重新登录")

    def _start_relay(self):
        if self.relay_server is not None:
            self.friend_status_var.set("本机中继已在运行")
            return
        try:
            port = int(self.peer_port_var.get().strip())
            if not (1 < port < 65536):
                raise ValueError("端口范围 2-65535")
            self.relay_server = peer.RelayServer("0.0.0.0", port).start()
            self.friend_status_var.set(f"本机中继已启动，监听 0.0.0.0:{port}")
        except Exception as e:
            messagebox.showerror("启动失败", f"无法启动中继服务：{e}",
                                 parent=self.friend_win)

    def _stop_relay(self):
        if self.relay_server is None:
            self.friend_status_var.set("本机中继未运行")
            return
        self._disconnect_peer()
        self.relay_server.stop()
        self.relay_server = None
        self.friend_status_var.set("本机中继已停止")

    def _connect_peer(self):
        if self.peer is not None and self.peer.connected:
            self.friend_status_var.set("已经连接，请先断开")
            return
        host = self.peer_host_var.get().strip() or "127.0.0.1"
        port_s = self.peer_port_var.get().strip()
        room = self.peer_room_var.get().strip() or "default"
        name = self.peer_name_var.get().strip() or "我"
        try:
            port = int(port_s)
            if not (1 < port < 65536):
                raise ValueError("端口范围 2-65535")
        except Exception as e:
            messagebox.showerror("连接失败", f"端口不正确：{e}",
                                 parent=self.friend_win)
            return
        write_env({"PEER_HOST": host, "PEER_PORT": str(port),
                   "PEER_ROOM": room, "PEER_NAME": name})
        importlib.reload(config)
        self.friend_video_on = self.friend_video_var.get()
        self.send_video_on = self.send_video_var.get()
        client = peer.PeerClient(
            host, port, room, name,
            on_text=self._on_peer_text,
            on_frame=self._on_peer_frame,
            on_status=self._on_peer_status)
        try:
            client.connect()
        except Exception as e:
            messagebox.showerror("连接失败",
                                 f"连不上 {host}:{port}\n请确认对方中继服务已启动：{e}",
                                 parent=self.friend_win)
            return
        self.peer = client
        self.peer_connect_btn.configure(state=tk.DISABLED)
        self.peer_disconnect_btn.configure(state=tk.NORMAL)
        self._on_peer_status(f"已连接 {host}:{port} 房间「{room}」")
        self._append_chat("提示", f"已连接好友房间「{room}」，在左侧切到“好友”即可聊天。",
                          target="friend", tag="s")
        if self.friend_video_on:
            self.mode_var.set("好友视频")
            self._on_mode_change()
        self._ensure_video_sender()

    def _disconnect_peer(self):
        if self.peer is None:
            return
        self.peer.close()
        self.peer = None
        self.root.after(0, lambda: (
            self.peer_connect_btn.configure(state=tk.NORMAL),
            self.peer_disconnect_btn.configure(state=tk.DISABLED),
            self.peer_state_var.set("未连接"),
            self.friend_status_var.set("已断开好友连接")))

    def _on_peer_status(self, msg):
        def ui():
            self.friend_status_var.set(msg)
            self.peer_state_var.set(msg)
            conn = bool(self.peer is not None and self.peer.connected)
            self.peer_connect_btn.configure(state=tk.DISABLED if conn else tk.NORMAL)
            self.peer_disconnect_btn.configure(state=tk.NORMAL if conn else tk.DISABLED)
        self.root.after(0, ui)

    def _on_peer_text(self, who, text):
        self.root.after(0, lambda: self._append_chat(
            "好友", f"[{who}] {text}", target="friend"))
        if self.speaker is not None:
            self.speaker.speak(text)

    def _on_peer_frame(self, who, jpeg):
        try:
            arr = np.frombuffer(jpeg, dtype=np.uint8)
            frame = cv2.imdecode(arr, cv2.IMREAD_COLOR)
        except Exception:
            return
        if frame is None:
            return
        if self.friend_frame_q.full():
            try:
                self.friend_frame_q.get_nowait()
            except queue.Empty:
                pass
        self.friend_frame_q.put(frame)

    def _friend_video_loop(self):
        """按约 10fps 发送本地摄像头画面；账号 IM 优先，房间直连兜底。"""
        while True:
            use_im = bool(self.im is not None and self.im.connected
                          and self.im.peer_name)
            use_peer = bool(self.peer is not None and self.peer.connected)
            if not use_im and not use_peer:
                break
            if self.send_video_on and self.running and self.current_frame is not None:
                try:
                    frame = self.current_frame.copy()
                    h, w = frame.shape[:2]
                    if w > 640:
                        s = 640.0 / w
                        frame = cv2.resize(frame, (640, int(h * s)))
                    ok, enc = cv2.imencode(
                        ".jpg", frame, [int(cv2.IMWRITE_JPEG_QUALITY), 72])
                    if ok:
                        payload = enc.tobytes()
                        if use_im:
                            self.im.send_video(payload)
                        else:
                            self.peer.send_frame(payload)
                except Exception:
                    pass
            time.sleep(0.1)

    def _ensure_video_sender(self):
        """确保只有一条发送画面线程在跑。"""
        t = getattr(self, "friend_video_thread", None)
        if t is None or not t.is_alive():
            self.friend_video_thread = threading.Thread(
                target=self._friend_video_loop, daemon=True, name="friend-video")
            self.friend_video_thread.start()

    # ---------------- 配置读写 ----------------
    def _load_config_to_ui(self):
        env = read_env()
        preset = env.get("LLM_PRESET", "")
        if preset in PRESETS:
            self.preset_var.set(preset)
        else:
            self.preset_var.set(next(iter(PRESETS.keys())))
        self.key_var.set(env.get("LLM_API_KEY", ""))
        mode = env.get("TRIGGER_MODE", "motion")
        self.trigger_var.set({"motion": "画面突变（省流量）",
                              "ai_poll": "AI 定时巡检（按条件判断）",
                              "interval": "AI 定时巡检（按条件判断）",
                              "manual": "手动（空格键）"}.get(mode, "画面突变（省流量）"))
        # 触发条件（先清空，避免重复打开设置时内容叠加）
        self.cond_text.delete("1.0", tk.END)
        cond = env.get("TRIGGER_CONDITION", "")
        if cond:
            self.cond_text.insert("1.0", cond)
        try:
            self.sens_var.set(int(env.get("MOTION_SENSITIVITY", 5000)))
        except ValueError:
            self.sens_var.set(5000)
        try:
            self.poll_var.set(int(float(env.get("AI_POLL_SECONDS", 15))))
        except ValueError:
            self.poll_var.set(15)
        self.save_var.set(env.get("ENABLE_SAVE", "true").strip().lower()
                          in ("1", "true", "yes", "on"))
        try:
            self.save_th_var.set(int(env.get("SAVE_CHANGE_THRESHOLD", 10)))
        except (ValueError, TypeError):
            self.save_th_var.set(10)
        try:
            self.save_keep_var.set(int(env.get("SAVE_KEEP_MAX", 30)))
        except (ValueError, TypeError):
            self.save_keep_var.set(30)
        self._sync_saver()
        self._on_trigger_change()
        sc = env.get("ENABLE_SERVERCHAN", "false").lower() in ("1", "true", "yes")
        em = env.get("ENABLE_EMAIL", "false").lower() in ("1", "true", "yes")
        self.push_var.set({(True, True): "窗口 + 微信(Server酱)",
                           (True, False): "窗口 + 微信(Server酱)",
                           (False, True): "窗口 + 邮件"}.get((sc, em), "窗口内显示"))

        # 好友连线默认参数回显
        if hasattr(self, "peer_host_var"):
            self.peer_host_var.set(env.get("PEER_HOST", "127.0.0.1"))
            self.peer_port_var.set(env.get("PEER_PORT", "9000"))
            self.peer_room_var.set(env.get("PEER_ROOM", "default"))
            self.peer_name_var.set(env.get("PEER_NAME", "我"))
        if hasattr(self, "im_host_var"):
            self.im_host_var.set(env.get("IM_HOST", "127.0.0.1"))
            self.im_port_var.set(env.get("IM_PORT", "9001"))
        self.cfg_status.config(text="")

    def _sync_saver(self):
        """把留图设置同步给截图记录器。"""
        if not hasattr(self, "alert_saver") or not hasattr(self, "save_th_var"):
            return
        try:
            self.alert_saver.directory = config.SAVE_DIR
            self.alert_saver.threshold = max(2, min(100, self.save_th_var.get()))
            self.alert_saver.keep = max(1, min(500, self.save_keep_var.get()))
        except Exception:
            pass

    def _on_preset(self, event=None):
        pass  # 预设在保存时写入，无需即时动作

    def _on_trigger_change(self, event=None):
        """根据触发方式切换灵敏度/巡检间隔控件的可用状态。"""
        mode = self.trigger_var.get()
        if mode == "画面突变（省流量）":
            self.sens_scale.configure(state=tk.NORMAL)
        else:
            self.sens_scale.configure(state=tk.DISABLED)

    def _toggle_key(self):
        self.key_entry.configure(show="" if self.show_key_var.get() else "*")

    def _reset_layout(self):
        """把可拖拽分隔条恢复到默认位置。"""
        try:
            # 左右分栏：对话区约占 42%，右侧列约占 58%
            hw = self.h_pw.winfo_width()
            self.h_pw.sash_place(0, int(hw * 0.42) if hw > 40 else 400, 1)
            self.v_pw.sash_place(0, 1, 190)       # 右列里画面高度
        except Exception:
            pass
        self._append_log("布局已重置为默认。\n")

    def _apply_config(self, silent=False):
        """把窗口当前配置写入 .env 并刷新 config。silent=True 时不弹提示、不写日志。"""
        preset = self.preset_var.get()
        base, model = PRESETS.get(preset, PRESETS[next(iter(PRESETS))])
        trigger_map = {"画面突变（省流量）": "motion",
                       "AI 定时巡检（按条件判断）": "ai_poll",
                       "手动（空格键）": "manual"}
        sc, em = PUSH_MODES.get(self.push_var.get(), (False, False))
        condition = zh.to_simplified(self.cond_text.get("1.0", tk.END).strip())
        updates = {
            "LLM_PRESET": preset,
            "LLM_BASE_URL": base,
            "LLM_MODEL": model,
            "LLM_API_KEY": self.key_var.get().strip(),
            "TRIGGER_MODE": trigger_map.get(self.trigger_var.get(), "motion"),
            "MOTION_SENSITIVITY": str(self.sens_var.get()),
            "AI_POLL_SECONDS": str(self.poll_var.get()),
            "TRIGGER_CONDITION": condition,
            # 好友连线参数（在「好友连线」窗口里也可改，这里保存当前值）
            "PEER_HOST": self.peer_host_var.get().strip() if hasattr(self, "peer_host_var") else "127.0.0.1",
            "PEER_PORT": self.peer_port_var.get().strip() if hasattr(self, "peer_port_var") else "9000",
            "PEER_ROOM": self.peer_room_var.get().strip() if hasattr(self, "peer_room_var") else "default",
            "PEER_NAME": self.peer_name_var.get().strip() if hasattr(self, "peer_name_var") else "我",
            "IM_HOST": self.im_host_var.get().strip() if hasattr(self, "im_host_var") else "127.0.0.1",
            "IM_PORT": self.im_port_var.get().strip() if hasattr(self, "im_port_var") else "9001",
            "ENABLE_CONSOLE": "false",   # pythonw 无控制台，记录直接显示在窗口
            "ENABLE_SAVE": "true" if self.save_var.get() else "false",
            "SAVE_CHANGE_THRESHOLD": str(max(2, min(100, self.save_th_var.get()))),
            "SAVE_KEEP_MAX": str(max(1, min(500, self.save_keep_var.get()))),
            "ENABLE_SERVERCHAN": "true" if sc else "false",
            "ENABLE_EMAIL": "true" if em else "false",
            "SHOW_WINDOW": "false",      # 画面显示在 GUI 内，不另弹 cv2 窗口
        }
        write_env(updates)
        importlib.reload(config)
        self._sync_saver()
        if not silent:
            self.cfg_status.config(text="✓ 已保存")
            cond_tip = f"，触发条件：{condition}" if condition else ""
            self._append_log(f"[{self._ts()}] 配置已保存：{preset}{cond_tip}\n")

    def _save_config(self):
        if not self.key_var.get().strip():
            messagebox.showwarning("提示", "请先填写 API Key 再保存。", parent=self.settings_win)
            return
        self._apply_config(silent=False)
        self._append_log(f"[{self._ts()}] 设置已保存。\n")
        self._close_settings()

    # ---------------- 画面模式：视频 / 截取帧 / 拍照 / 截屏 ----------------
    def _show_frame(self, frame, label=None):
        """把一帧 BGR 画面显示到画面框（按当前框大小自适应）。"""
        rgb = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
        img = Image.fromarray(rgb)
        w = self.video_label.winfo_width()
        h = self.video_label.winfo_height()
        if w < 40 or h < 40:
            w, h = 1080, 210
        img.thumbnail((w, h))
        im = ImageTk.PhotoImage(img)
        self.video_label.configure(image=im, text="")
        self.video_label.image = im
        if label:
            self.view_status.set(label)

    def _on_mode_change(self, event=None):
        mode = self.mode_var.get()
        self.view_mode = {"视频模式": "video", "截取帧": "frame",
                          "拍照模式": "photo", "截屏聊天": "screen",
                          "好友视频": "friend"}.get(mode, "video")
        if self.view_mode == "friend":
            if self.peer is None or not self.peer.connected:
                self.view_status.set("好友视频：点顶栏「好友连线」连接后显示对方画面")
                self.video_label.configure(image="", text="等待好友画面…")
                self.video_label.image = None
            else:
                self.view_status.set("好友视频：等待对方画面…（需对方启动摄像头）")
        elif self.view_mode == "video":
            self.chat_attach, self.chat_attach_label = None, ""
            self.view_status.set("实时视频模式——画面持续更新")
        elif self.view_mode == "screen":
            # 选到截屏聊天时立刻截一次屏幕
            self._screen_to_chat()
        else:
            self.view_status.set(
                "点右侧「截取当前帧」或「拍照保存」来抓取画面")

    def _need_frame(self):
        if self.current_frame is None:
            messagebox.showinfo("提示", "请先启动摄像头，再使用此功能。")
            return False
        return True

    def _capture_frame(self):
        """截取当前摄像头一帧：定格显示 + 保留为对话附图 + 可选分析。"""
        if not self._need_frame():
            return
        self.chat_attach = self.current_frame.copy()
        self.chat_attach_label = "摄像头截取帧"
        self.view_mode = "frame"
        self.mode_var.set("截取帧")
        self._show_frame(self.chat_attach, "已截取一帧（定格显示），可在左侧对话中带上它提问")
        self._append_log(f"[{self._ts()}] 已截取当前帧，已设为对话附图。\n")

    def _take_photo(self):
        """拍照：把当前帧高质量保存到本地 photos/ 目录。"""
        if not self._need_frame():
            return
        photo_dir = os.path.join(HERE, "photos")
        os.makedirs(photo_dir, exist_ok=True)
        path = os.path.join(photo_dir,
                            datetime.now().strftime("photo_%Y%m%d_%H%M%S.jpg"))
        # 尽量用摄像头原始分辨率重拍一张，失败则用当前帧
        frame = self.current_frame
        if self.cap is not None and self.cap.isOpened():
            ok, full = self.cap.read()
            if ok and full is not None:
                frame = full
        cv2.imwrite(path, frame, [int(cv2.IMWRITE_JPEG_QUALITY), 95])
        self.chat_attach = frame.copy()
        self.chat_attach_label = "拍照"
        self.view_mode = "photo"
        self.mode_var.set("拍照模式")
        self._show_frame(frame, f"已拍照保存：{os.path.basename(path)}")
        self._append_log(f"[{self._ts()}] 照片已保存：{path}\n")

    def _upload_image(self):
        """从本地选择一张图片：缩放后显示、存一份到 uploads/、并设为对话附图。"""
        path = filedialog.askopenfilename(
            title="选择一张图片",
            filetypes=[("图片文件", "*.jpg *.jpeg *.png *.bmp *.webp *.gif"),
                       ("所有文件", "*.*")])
        if not path:
            return
        try:
            img = Image.open(path).convert("RGB")
        except Exception as e:
            messagebox.showerror("读取失败", f"无法读取该图片：{e}")
            return

        # 大图缩放到长边最大 1600，避免 base64 过大导致模型 API 报错
        max_side = 1600
        w, h = img.size
        if max(w, h) > max_side:
            scale = max_side / float(max(w, h))
            img = img.resize((int(w * scale), int(h * scale)), Image.LANCZOS)

        frame = cv2.cvtColor(np.array(img), cv2.COLOR_RGB2BGR)

        upload_dir = os.path.join(HERE, "uploads")
        os.makedirs(upload_dir, exist_ok=True)
        save_path = os.path.join(upload_dir,
                                 "upload_" + datetime.now().strftime("%Y%m%d_%H%M%S") + ".jpg")
        cv2.imwrite(save_path, frame, [int(cv2.IMWRITE_JPEG_QUALITY), 92])

        self.chat_attach = frame.copy()
        self.chat_attach_label = f"本地上传的图片：{os.path.basename(path)}"
        self.view_mode = "frame"
        self.mode_var.set("截取帧")
        self._show_frame(frame, f"已上传：{os.path.basename(path)}（{img.size[0]}×{img.size[1]}），可在左侧对话中提问")
        self._append_log(f"[{self._ts()}] 已上传图片并设为对话附图：{os.path.basename(path)}\n"
                         f"   已存副本：{save_path}\n")

    def _screen_to_chat(self):
        """截取整个电脑屏幕，显示为画面并设为对话附图。"""
        try:
            shot = ImageGrab.grab()   # PIL Image (RGB)
            frame = cv2.cvtColor(np.array(shot), cv2.COLOR_RGB2BGR)
        except Exception as e:
            messagebox.showerror("截屏失败", f"无法截取屏幕：{e}")
            return
        self.chat_attach = frame
        self.chat_attach_label = "电脑屏幕截图"
        self.view_mode = "screen"
        self.mode_var.set("截屏聊天")
        self._show_frame(frame, "已截取整个屏幕，可在左侧对话中问“屏幕上这是什么”")
        self._append_log(f"[{self._ts()}] 已截取电脑屏幕，已设为对话附图。\n")

    def _clear_view(self):
        """清空画面框：清掉保留的附图，恢复默认提示。"""
        self.video_label.configure(image="", text="启动摄像头后显示实时画面")
        self.video_label.image = None
        self.chat_attach = None
        self.chat_attach_label = ""
        # 回到视频模式：视频模式下画面会被实时帧持续刷新
        self.view_mode = "video"
        self.mode_var.set("视频模式")
        self.view_status.set("画面已清空")
        self._append_log(f"[{self._ts()}] 画面已清空。\n")

    # ---------------- 摄像头 ----------------
    def _toggle_camera(self):
        if self.running:
            self._stop_camera()
        else:
            self._start_camera()

    def _start_camera(self):
        if not self.key_var.get().strip():
            messagebox.showwarning("提示", "请先点「设置」填写 API Key。")
            return
        # 启动时先把窗口里当前填的配置存盘，避免“填了没点保存”导致读到旧值/空值
        self._apply_config(silent=True)
        self.cap = cv2.VideoCapture(config.CAMERA_INDEX)
        if not self.cap.isOpened():
            messagebox.showerror("摄像头不可用",
                                 "无法打开摄像头。\n请确认摄像头已连接、未被其它程序占用，"
                                 "或修改 .env 里的 CAMERA_INDEX。")
            return
        self.detector = TriggerDetector()
        self.running = True
        self.start_btn.config(text="停止摄像头")
        self.status_var.set("● 运行中")
        self._append_log(f"[{self._ts()}] 摄像头已启动，触发方式：{self.detector.mode}\n")
        threading.Thread(target=self._camera_loop, daemon=True).start()

    def _stop_camera(self):
        self.running = False
        if self.cap:
            self.cap.release()
            self.cap = None
        self.start_btn.config(text="启动摄像头")
        self.status_var.set("未启动")
        self._append_log(f"[{self._ts()}] 摄像头已停止。\n")

    def _camera_loop(self):
        """后台线程：读帧、检测触发、推帧给 UI。"""
        while self.running and self.cap and self.cap.isOpened():
            ok, frame = self.cap.read()
            if not ok:
                break
            triggered, reason = self.detector.check(frame)
            if triggered:
                self.result_q.put(("trigger", frame.copy(), reason))
            if self.frame_q.full():
                try:
                    self.frame_q.get_nowait()
                except queue.Empty:
                    pass
            self.frame_q.put(frame.copy())
            time.sleep(0.02)

    def _manual(self):
        if self.current_frame is None:
            messagebox.showinfo("提示", "请先启动摄像头，或改用测试模式。")
            return
        self.result_q.put(("trigger", self.current_frame.copy(), "手动截帧分析"))

    # ---------------- 分析 ----------------
    def _handle_trigger(self, frame, reason):
        self._append_log(f"[{self._ts()}] 触发：{reason}\n   正在分析…\n")
        path = None
        if config.ENABLE_SAVE and getattr(self, "alert_saver", None) is not None:
            path = self.alert_saver.save(frame)
            if path:
                self._post(lambda p=path: self._append_log(
                    f"[{self._ts()}] 画面有变化，留下一张截图：{os.path.basename(p)}"
                    f"（最多保留 {self.alert_saver.keep} 张）\n"))
        condition = config.TRIGGER_CONDITION or None
        try:
            satisfied, result = analyzer.analyze(path or frame, reason, condition)
        except Exception as e:
            satisfied, result = True, f"（分析失败）{e}\n请检查 API Key、模型名和网络。"

        if condition and not satisfied:
            self._post(lambda: self._append_log(
                f"   不满足自定义条件，跳过告警。（条件：{condition}）\n\n"))
            return

        self._post(lambda: self._append_log(f"{result}\n\n"))
        # 播报开启时，告警分析结果也自动朗读（和 AI 回复、好友消息共用同一队列）
        if self.speaker is not None:
            self.speaker.speak(result)
        # 通知（截图 + 微信/邮件）
        def do_notify():
            try:
                notifier.notify(reason, result, path)
            except Exception as e:
                self.root.after(0, lambda: self._append_log(f"[通知出错] {e}\n"))
        threading.Thread(target=do_notify, daemon=True).start()

    def _post(self, fn):
        """后台线程把任务放回主线程；队列满就丢弃，绝不阻塞或堆积。"""
        if self.closing:
            return
        try:
            self.ui_task_q.put_nowait(fn)
        except queue.Full:
            pass

    # ---------------- UI 轮询 ----------------
    def _poll_queues(self):
        if self.closing:
            return
        # 后台任务严格限流：每轮最多 8 个，绝不因队列堆积把主线程卡死
        for _ in range(8):
            try:
                fn = self.ui_task_q.get_nowait()
            except queue.Empty:
                break
            try:
                fn()
            except Exception:
                pass
        # 语音播报状态：后台线程回报，统一在主线程刷新
        for _ in range(8):
            try:
                self.speak_status_var.set(self.speak_status_q.get_nowait())
            except queue.Empty:
                break
        # 摄像头帧只在“视频模式”刷新；好友帧由连接线程送
        try:
            frame = self.frame_q.get_nowait()
            self.current_frame = frame
            if self.view_mode == "video":
                self._show_frame(frame)
        except queue.Empty:
            pass
        if self.view_mode == "friend":
            try:
                f = self.friend_frame_q.get_nowait()
                self._show_frame(f, "好友视频画面")
            except queue.Empty:
                pass
        # 处理触发
        try:
            item = self.result_q.get_nowait()
            if item[0] == "trigger":
                threading.Thread(target=self._handle_trigger,
                                 args=(item[1], item[2]), daemon=True).start()
        except queue.Empty:
            pass
        self.root.after(60, self._poll_queues)

    def _append_log(self, text):
        self.log.configure(state=tk.NORMAL)
        self.log.insert(tk.END, text)
        self.log.see(tk.END)
        self.log.configure(state=tk.DISABLED)

    def _clear_log(self):
        self.log.configure(state=tk.NORMAL)
        self.log.delete("1.0", tk.END)
        self.log.configure(state=tk.DISABLED)

    # ---------------- 对话（AI / 好友 双缓冲）----------------
    def _insert_chat_line(self, who, text, ts, tag):
        self.chat_view.configure(state=tk.NORMAL)
        self.chat_view.insert(tk.END, f"\n【{who} {ts}】\n", tag)
        self.chat_view.insert(tk.END, text + "\n")
        self.chat_view.see(tk.END)
        self.chat_view.configure(state=tk.DISABLED)

    def _append_chat(self, who, text, target=None, tag=None):
        """写入指定会话缓冲；只有当前显示的会话才会即时刷新到界面。"""
        target = target or self.chat_target
        if tag is None:
            tag = ("u" if who in ("你", "我")
                   else "f" if who == "好友" else "a")
        entry = (who, text, self._ts(), tag)
        self.chat_buffers.setdefault(target, []).append(entry)
        if target == self.chat_target:
            self._insert_chat_line(*entry)

    def _render_chat(self):
        self.chat_view.configure(state=tk.NORMAL)
        self.chat_view.delete("1.0", tk.END)
        self.chat_view.configure(state=tk.DISABLED)
        for entry in self.chat_buffers.get(self.chat_target, []):
            self._insert_chat_line(*entry)

    def _on_target_change(self, event=None):
        self.chat_target = "friend" if self.target_var.get() == "好友" else "ai"
        self.chat_panel.configure(
            text=" 好友对话 " if self.chat_target == "friend" else " AI 对话 ")
        self._render_chat()
        self.chat_entry.delete("1.0", tk.END)
        if self.chat_target == "friend" and not self.chat_buffers["friend"]:
            self._append_chat(
                "提示", "已切换到好友对话。先在顶栏「好友连线」登录账号并接通好友，再发送消息。",
                tag="s")

    def _clear_chat(self):
        self.chat_buffers[self.chat_target] = []
        if self.chat_target == "ai":
            self.chat_session.reset()
        self.chat_view.configure(state=tk.NORMAL)
        self.chat_view.delete("1.0", tk.END)
        self.chat_view.configure(state=tk.DISABLED)
        self._append_chat("提示", "对话已清空。", tag="s")

    # ---------------- 语音输入 ----------------
    def _toggle_voice(self):
        """点一次开始录音，再点一次停止并识别填入输入框。"""
        if not VOICE_AVAILABLE or voice is None:
            messagebox.showinfo("提示", "语音功能未就绪，请安装语音依赖后重启本程序。")
            return
        if not self.recording:
            try:
                self.voice_stream, self.voice_frames = voice.start_recording()
            except Exception as e:
                messagebox.showerror("录音失败", f"无法打开麦克风：{e}")
                return
            self.recording = True
            self.mic_btn.configure(text="停止录音")
            self.status_var.set("● 录音中……说完点“停止录音”")
        else:
            self.recording = False
            self.mic_btn.configure(text="识别中…", state=tk.DISABLED)
            self.status_var.set("识别中……")
            stream, frames = self.voice_stream, self.voice_frames
            self.voice_stream = None

            def work():
                text = ""
                err = None
                try:
                    text = voice.stop_and_transcribe(stream, frames)
                except Exception as e:
                    err = e
                self.root.after(0, lambda: self._voice_done(text, err))

            threading.Thread(target=work, daemon=True).start()

    def _voice_done(self, text, err):
        self.mic_btn.configure(state=tk.NORMAL, text="语音")
        if err is not None:
            self.status_var.set("未启动")
            messagebox.showerror("语音识别失败", f"{err}\n请检查麦克风或语音模型。")
            return
        if not text:
            self.status_var.set("未启动")
            messagebox.showinfo("提示", "没听清或没有说话，请再试一次。")
            return
        # 追加进输入框（已有文字则换行接续）
        existing = self.chat_entry.get("1.0", tk.END).strip()
        self.chat_entry.delete("1.0", tk.END)
        self.chat_entry.insert("1.0", (existing + "\n" + text) if existing else text)
        self.status_var.set("未启动")
        self.chat_entry.focus_set()

    def _on_chat_return(self, event):
        # 回车发送；Shift+回车换行
        if event.state & 0x1:  # Shift 按住
            return None
        self._send_chat()
        return "break"  # 阻止默认换行

    def _polish_text(self):
        """把输入框里的口语化内容交给大模型整理，回填后由用户确认发送。"""
        text = self.chat_entry.get("1.0", tk.END).strip()
        if not text:
            messagebox.showinfo("提示", "先在输入框写点内容，再让 AI 整理。")
            return
        # 用窗口里当前填的 Key / 模型，避免“填了没保存”
        self._apply_config(silent=True)
        self.polish_btn.configure(state=tk.DISABLED, text="整理中…")
        self.polish_status_var.set("正在整理，请稍候…")

        def work():
            out, err = "", None
            try:
                out = polish.polish(
                    text, config.LLM_BASE_URL, config.LLM_API_KEY,
                    config.LLM_MODEL, config.LLM_TIMEOUT)
            except Exception as e:
                err = str(e)
            self.root.after(0, lambda: self._polish_done(out, err))

        threading.Thread(target=work, daemon=True).start()

    def _speak_status(self, msg):
        """朗读状态由后台线程回报，放进队列由主线程轮询刷新（不在后台线程碰 tkinter）。"""
        self.speak_status_q.put(str(msg))

    def _toggle_speak(self):
        """开/关语音播报；关闭时会打断当前这句并清空待读队列。"""
        if self.speaker is None or not self.speaker.is_ready():
            messagebox.showwarning(
                "提示", "本机没有可用的语音合成组件。\n"
                        "Windows 默认可用；也可安装 pyttsx3 后重启本程序。")
            return
        on = not self.speaker.enabled
        self.speaker.set_enabled(on)
        self.speak_btn.configure(text="语音播报：开" if on else "语音播报：关")

    def _polish_done(self, out, err):
        self.polish_btn.configure(state=tk.NORMAL, text="AI 整理话语")
        if err:
            self.polish_status_var.set("")
            messagebox.showerror(
                "整理失败", f"{err}\n请检查「设置」里的 API Key、模型和网络。")
            return
        self.chat_entry.delete("1.0", tk.END)
        self.chat_entry.insert("1.0", out)
        self.polish_status_var.set("已整理好，确认后可点击发送")
        self.chat_entry.focus_set()

    def _send_friend_chat(self, text):
        """好友消息走账号 IM（优先）或房间直连，不经过大模型、不消耗 API Key。"""
        to = (self.im.peer_name if (self.im is not None and self.im.peer_name)
              else self.friend_display)
        use_im = bool(self.im is not None and self.im.connected and to)
        use_peer = bool(self.peer is not None and self.peer.connected)
        if not use_im and not use_peer:
            messagebox.showwarning(
                "提示", "请先在「通讯录」选中好友（或发起视频呼叫），"
                        "或在「房间直连」页连接。")
            return
        self.chat_entry.delete("1.0", tk.END)
        self._append_chat("我", text, target="friend")

        def send_text():
            ok = False
            try:
                if use_im:
                    ok = bool(self.im.send_chat(text, to=to).get("ok"))
                else:
                    ok = self.peer.send_text(text)
            except Exception:
                ok = False
            if not ok:
                self.root.after(0, lambda: self._append_chat(
                    "提示", "发送失败：连接可能已断开。", target="friend", tag="s"))

        threading.Thread(target=send_text, daemon=True).start()

        # 勾选“带上当前画面”时，顺手发一帧静态图给好友
        if self.attach_var.get() and (self.chat_attach is not None or
                                      self.current_frame is not None):
            frame = (self.chat_attach if self.chat_attach is not None
                     else self.current_frame)
            try:
                h, w = frame.shape[:2]
                if w > 640:
                    s = 640.0 / w
                    frame = cv2.resize(frame, (640, int(h * s)))
                ok, enc = cv2.imencode(
                    ".jpg", frame, [int(cv2.IMWRITE_JPEG_QUALITY), 72])
                if ok:
                    payload = enc.tobytes()
                    def send_pic():
                        try:
                            if use_im:
                                self.im.send_video(payload)
                            else:
                                self.peer.send_frame(payload)
                        except Exception:
                            pass
                    threading.Thread(target=send_pic, daemon=True).start()
            except Exception:
                pass

    def _send_chat(self):
        if self.chat_busy:
            return
        text = zh.to_simplified(self.chat_entry.get("1.0", tk.END).strip())
        if not text:
            return
        if self.chat_target == "friend":
            self._send_friend_chat(text)
            return
        if not self.key_var.get().strip():
            messagebox.showwarning("提示", "请先点「设置」填写 API Key。")
            return
        # 先把窗口配置落盘，保证对话用的是最新 Key/模型
        self._apply_config(silent=True)
        self.chat_entry.delete("1.0", tk.END)
        self._append_chat("你", text)
        self.chat_busy = True
        self.send_btn.configure(state=tk.DISABLED, text="思考中")

        # 附图优先级：截取帧/拍照/截屏保留的图 > 实时摄像头帧
        frame, src_label = None, ""
        if self.attach_var.get():
            if self.chat_attach is not None:
                frame, src_label = self.chat_attach.copy(), self.chat_attach_label
            elif self.current_frame is not None:
                frame, src_label = self.current_frame.copy(), "实时摄像头画面"
            else:
                self._append_chat("助手", "（还没有画面，这次用纯文字回答。）")

        def work():
            try:
                reply = self.chat_session.send(text, frame, attach_label=src_label)
            except Exception as e:
                reply = f"（对话失败）{e}\n请检查 API Key、模型和网络。"
            self.root.after(0, lambda: self._finish_chat(reply))

        threading.Thread(target=work, daemon=True).start()

    def _finish_chat(self, reply):
        self.chat_busy = False
        self.send_btn.configure(state=tk.NORMAL, text="发送")
        # 发送期间用户可能切到好友对话，AI 回复必须写回 AI 缓冲
        self._append_chat("助手", reply, target="ai")
        if self.speaker is not None:
            self.speaker.speak(reply)

    def _ts(self):
        return datetime.now().strftime("%H:%M:%S")

    def _on_close(self):
        # 先置关闭标志，让所有轮询/后台任务停止排队，保证一定能退出
        self.closing = True
        try:
            if self.speaker is not None:
                self.speaker.close()
        except Exception:
            pass
        try:
            self._stop_camera()
        except Exception:
            pass
        if self.im is not None:
            self.im.close()
        if self.im_server is not None:
            self.im_server.stop()
        if self.peer is not None:
            self.peer.close()
        if self.relay_server is not None:
            self.relay_server.stop()
        self.root.destroy()


if __name__ == "__main__":
    root = tk.Tk()
    App(root)
    root.mainloop()
