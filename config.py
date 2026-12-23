"""配置管理：从 .env 读取所有参数，集中在这里管理。
复制 .env.example 为 .env 后按需填写即可。"""
import os
from dotenv import load_dotenv

# override=True：程序运行时在“设置”里改了配置并写回 .env 后，
# reload 本模块能读到最新值（否则 dotenv 默认不覆盖已有环境变量，会一直用启动时的旧值）。
load_dotenv(override=True)


def _int(key, default):
    try:
        return int(os.getenv(key, default))
    except (TypeError, ValueError):
        return default


def _float(key, default):
    try:
        return float(os.getenv(key, default))
    except (TypeError, ValueError):
        return default


def _bool(key, default=False):
    v = os.getenv(key)
    if v is None:
        return default
    return v.strip().lower() in ("1", "true", "yes", "on")


# ---- 摄像头 ----
CAMERA_INDEX = _int("CAMERA_INDEX", 0)          # 0 = 默认摄像头
FRAME_WIDTH = _int("FRAME_WIDTH", 640)
FRAME_HEIGHT = _int("FRAME_HEIGHT", 480)
FPS = _int("FPS", 15)

# ---- 触发检测 ----
# 模式: motion(画面变化) | ai_poll(定时截帧让AI按条件判断) | interval(固定间隔) | manual(空格键)
TRIGGER_MODE = os.getenv("TRIGGER_MODE", "motion").strip().lower()
MOTION_SENSITIVITY = _float("MOTION_SENSITIVITY", 5000)  # 帧差面积阈值，越小越敏感
MOTION_COOLDOWN = _float("MOTION_COOLDOWN", 8)            # 两次触发的最小间隔(秒)，避免刷屏
INTERVAL_SECONDS = _float("INTERVAL_SECONDS", 30)         # interval 模式下的截帧间隔
AI_POLL_SECONDS = _float("AI_POLL_SECONDS", 15)           # ai_poll 模式下每隔多少秒让 AI 判断一次
STABLE_FRAMES = _int("STABLE_FRAMES", 2)                  # 连续多少帧超过阈值才算触发

# 用户自定义的触发条件（自然语言）。截帧后交给 AI 判断是否满足，满足才告警。
# 留空则任何触发都直接分析、不做条件过滤。
TRIGGER_CONDITION = os.getenv("TRIGGER_CONDITION", "").strip()

# ---- 录屏：独立程序 recorder.py 使用（本模块只提供首次启动的默认值）----
# 视频聊天主程序已完全剥离录屏；录屏程序读自己的 recorder.env。
# 下列项只在 recorder.env 不存在时作为初始值被继承，之后不再由本模块驱动。
# 模式: manual(手动点按钮) | continuous(程序启动即持续录) | ai_trigger(触发条件满足时自动录一段)
RECORD_MODE = os.getenv("RECORD_MODE", "manual").strip().lower()
RECORD_SEGMENT_SECONDS = _int("RECORD_SEGMENT_SECONDS", 10)   # 每段视频文件时长（秒）
RECORD_CAPTURE_SECONDS = _int("RECORD_CAPTURE_SECONDS", 3)   # 每隔多少秒采一帧（间隔录屏）
RECORD_TRIGGER_SECONDS = _int("RECORD_TRIGGER_SECONDS", 30)  # ai_trigger 模式下每次自动录制的时长（秒）
RECORD_DIR = os.getenv("RECORD_DIR", "videos")               # 视频保存目录
RECORD_SOURCE = os.getenv("RECORD_SOURCE", "screen").strip().lower()  # screen | camera
# 录屏内容自动问 AI：用户在设置里写自然语言条件，录屏中画面满足条件时
# 自动把该画面送进左侧 AI 对话框，让模型给出答案。留空则不启用。
RECORD_AI_CONDITION = os.getenv("RECORD_AI_CONDITION", "").strip()
RECORD_AI_CHECK_SECONDS = _int("RECORD_AI_CHECK_SECONDS", 15)  # 每隔多少秒抽一帧判断条件
RECORD_AI_COOLDOWN = _int("RECORD_AI_COOLDOWN", 60)           # 命中后冷却(秒)，防刷屏

# ---- 好友连线 ----
PEER_HOST = os.getenv("PEER_HOST", "127.0.0.1")   # 中继服务器地址
PEER_PORT = _int("PEER_PORT", 9000)               # 中继端口
PEER_ROOM = os.getenv("PEER_ROOM", "default")     # 房间号
PEER_NAME = os.getenv("PEER_NAME", "我")          # 昵称

# ---- 账号服务（微信式注册/登录/好友）----
IM_HOST = os.getenv("IM_HOST", "127.0.0.1")       # 账号服务器地址
IM_PORT = _int("IM_PORT", 9001)                   # 账号服务端口

# ---- 视觉大模型（OpenAI 兼容的 chat/completions 接口）----
# 填 base_url、api_key、model 即可。示例见 .env.example
LLM_BASE_URL = os.getenv("LLM_BASE_URL", "https://api.openai.com/v1").rstrip("/")
LLM_API_KEY = os.getenv("LLM_API_KEY", "")
LLM_MODEL = os.getenv("LLM_MODEL", "gpt-4o-mini")
LLM_TIMEOUT = _int("LLM_TIMEOUT", 60)
# 给模型的角色设定：告诉它你关心什么场景，它就会围绕这个给分析和建议
ANALYSIS_CONTEXT = os.getenv(
    "ANALYSIS_CONTEXT",
    "这是一个日常环境的监控画面。请描述画面中发生了什么，判断人物可能的情绪状态"
    "（并标注不确定度），如发现异常或需要关注的情况，给出具体、可操作的建议。",
)

# ---- 通知渠道 ----
ENABLE_CONSOLE = _bool("ENABLE_CONSOLE", True)      # 控制台打印
ENABLE_SAVE = _bool("ENABLE_SAVE", True)            # 保存触发截图到本地
SAVE_DIR = os.getenv("SAVE_DIR", "captures")
# 只在画面发生变化时才留截图，并限制总数，避免长时间运行塞满磁盘
SAVE_CHANGE_THRESHOLD = _int("SAVE_CHANGE_THRESHOLD", 10)  # 平均像素差阈值(0~255)
SAVE_KEEP_MAX = _int("SAVE_KEEP_MAX", 30)                  # 同类截图最多保留张数
ENABLE_SERVERCHAN = _bool("ENABLE_SERVERCHAN", False)  # Server酱微信推送
SERVERCHAN_KEY = os.getenv("SERVERCHAN_KEY", "")
ENABLE_EMAIL = _bool("ENABLE_EMAIL", False)         # 邮件通知
SMTP_HOST = os.getenv("SMTP_HOST", "")
SMTP_PORT = _int("SMTP_PORT", 465)
SMTP_USER = os.getenv("SMTP_USER", "")
SMTP_PASS = os.getenv("SMTP_PASS", "")
EMAIL_TO = os.getenv("EMAIL_TO", "")

# ---- 调试 ----
SHOW_WINDOW = _bool("SHOW_WINDOW", True)   # 是否显示实时画面窗口(按空格手动触发/ESC退出)
DEBUG = _bool("DEBUG", False)
