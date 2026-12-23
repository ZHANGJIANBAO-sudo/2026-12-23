"""与大模型的多轮对话：支持把当前摄像头画面一起发过去，实现“看着画面聊天”。"""
import requests
import config
import zh
from analyzer import encode_image


class ChatSession:
    """维护一段对话上下文。同一个实例内多轮问答会带上历史。"""

    def __init__(self):
        self.history = []  # [{"role": "user"/"assistant", "content": ...}, ...]

    def reset(self):
        self.history.clear()

    def send(self, text, frame=None, attach_label=""):
        """发送一句话，可选附带画面帧(BGR)及来源说明。返回模型回复文本。"""
        if not config.LLM_API_KEY:
            raise RuntimeError("未配置 LLM_API_KEY，请在窗口里填写并保存")

        system = (
            "你是一个视觉对话助手，正在和用户一起看一张画面（可能来自摄像头、截取帧、照片或电脑屏幕截图）。"
            "用户会和你对话，可能问画面里发生了什么、某个人是谁、情绪如何、屏幕上显示什么、该怎么做等。"
            "回答要简洁、具体、口语化。当画面涉及人物情绪时，标注不确定度。"
            "如果用户附带了画面，请结合画面回答；没附带就正常文字对话。"
            + zh.PROMPT_RULE
        )

        user_content = []
        if frame is not None:
            source = attach_label or "当前画面"
            user_content.append({
                "type": "text",
                "text": f"（附上了画面：{source}）\n用户：{text}",
            })
            user_content.append({
                "type": "image_url",
                "image_url": {"url": encode_image(frame)},
            })
        else:
            user_content = text

        # 把历史拼进来。历史里的图片只在当时那轮有效，这里只保留文本，避免每轮重复传图导致体积暴涨。
        messages = [{"role": "system", "content": system}]
        for h in self.history:
            messages.append({"role": h["role"], "content": h["content"]})
        messages.append({"role": "user", "content": user_content})

        payload = {
            "model": config.LLM_MODEL,
            "messages": messages,
            "max_tokens": 800,
            "temperature": 0.5,
        }
        # DeepSeek 默认思考模式会拖慢对话，关掉
        is_deepseek = ("deepseek" in config.LLM_MODEL.lower()
                       or "deepseek" in config.LLM_BASE_URL.lower())
        if is_deepseek:
            payload["thinking"] = {"type": "disabled"}

        url = f"{config.LLM_BASE_URL}/chat/completions"
        headers = {
            "Authorization": f"Bearer {config.LLM_API_KEY}",
            "Content-Type": "application/json",
        }
        resp = requests.post(url, headers=headers, json=payload,
                             timeout=config.LLM_TIMEOUT)
        resp.raise_for_status()
        data = resp.json()
        reply = zh.to_simplified(
            (data["choices"][0]["message"].get("content") or "").strip())

        # 记录历史（文本形式，图片不留存）
        record = text
        if frame is not None:
            record = f"[含画面] {text}"
        self.history.append({"role": "user", "content": record})
        self.history.append({"role": "assistant", "content": reply})
        # 只保留最近 20 条，避免上下文过长
        if len(self.history) > 20:
            self.history = self.history[-20:]
        return reply
