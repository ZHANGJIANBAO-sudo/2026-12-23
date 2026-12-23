"""视觉大模型分析：把触发那一帧编码后，通过 OpenAI 兼容接口送去分析。
兼容通义千问VL / 智谱GLM-4V / 豆包 / GPT-4o 等，只改 .env 的 base_url 和 model。"""
import base64
import json
import os
import requests
import config
import zh


def encode_image(path_or_frame) -> str:
    """接受图片路径或 numpy BGR 帧，返回 data URL。"""
    if isinstance(path_or_frame, str):
        with open(path_or_frame, "rb") as f:
            raw = f.read()
    else:
        import cv2
        ok, buf = cv2.imencode(".jpg", path_or_frame)
        if not ok:
            raise RuntimeError("图片编码失败")
        raw = buf.tobytes()
    b64 = base64.b64encode(raw).decode("utf-8")
    return f"data:image/jpeg;base64,{b64}"


def analyze(path_or_frame, trigger_reason="", condition=None):
    """调用视觉模型，返回 (是否满足, 分析文本)。

    condition 为用户自定义触发条件（自然语言）；传入时先让模型判断是否满足，
    只有满足才给出分析。condition 为 None/空时不做条件过滤，直接分析。
    """
    if not config.LLM_API_KEY:
        raise RuntimeError("未配置 LLM_API_KEY，请在 .env 中填写")

    image_url = encode_image(path_or_frame)
    url = f"{config.LLM_BASE_URL}/chat/completions"
    headers = {
        "Authorization": f"Bearer {config.LLM_API_KEY}",
        "Content-Type": "application/json",
    }

    if condition:
        system = (
            "你是一个监控画面分析助手。用户会给你一个“触发条件”，你必须先判断当前画面"
            "是否满足该条件。严格按以下格式输出，不要输出其它内容：\n"
            "第1行只写：满足 或 不满足（不要加标点或其它字）\n"
            "如果写“满足”，第2行起给出分析，格式为：\n"
            "  - 画面观察：客观描述发生了什么\n"
            "  - 情绪判断：如有人物，判断其情绪并标注不确定度(高/中/低)\n"
            "  - 关注建议：给出1-3条具体可操作的建议；无则写“暂无需关注”\n"
            "如果写“不满足”，后面不要写任何内容。\n" + zh.PROMPT_RULE
        )
        user_text = (
            f"触发条件：{condition}\n"
            f"触发来源：{trigger_reason}\n"
            "请判断当前画面是否满足上面的触发条件，并按格式回答。"
        )
    else:
        system = config.ANALYSIS_CONTEXT + zh.PROMPT_RULE
        user_text = (
            f"[{trigger_reason}]\n"
            "请按以下结构回答：\n"
            "1. 画面观察：客观描述发生了什么\n"
            "2. 情绪判断：如有人物，判断其情绪并标注不确定度(高/中/低)\n"
            "3. 关注建议：如有需要关注的情况，给出1-3条具体可操作的建议；无则写“暂无需关注”"
        )

    payload = {
        "model": config.LLM_MODEL,
        "messages": [
            {"role": "system", "content": system},
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": user_text},
                    {"type": "image_url", "image_url": {"url": image_url}},
                ],
            },
        ],
        "max_tokens": 800,
        "temperature": 0.3,
    }
    # DeepSeek 默认开启思考模式，会先输出思考过程，既慢又干扰“满足/不满足”首行判断。
    # 针对 DeepSeek 关闭思考，让告警更快、结果更干净。
    is_deepseek = ("deepseek" in config.LLM_MODEL.lower()
                   or "deepseek" in config.LLM_BASE_URL.lower())
    if is_deepseek:
        payload["thinking"] = {"type": "disabled"}

    resp = requests.post(
        url, headers=headers, json=payload, timeout=config.LLM_TIMEOUT
    )
    resp.raise_for_status()
    data = resp.json()
    msg = data["choices"][0]["message"]
    text = zh.to_simplified((msg.get("content") or "").strip())

    if not condition:
        return True, text
    # 解析“满足/不满足”。有的模型会在前面带思考或客套话，从前几行里找判断词，
    # 并把判断词那一行及之前的内容从分析结果里剥离掉。
    raw_lines = text.splitlines()
    hit = None
    hit_idx = 0
    for i, ln in enumerate(raw_lines[:6]):
        s = ln.strip()
        if s.startswith("不满足") or "不满足" in s[:6]:
            hit, hit_idx = False, i
            break
        if s.startswith("满足") or "满足" in s[:6]:
            hit, hit_idx = True, i
            break
    satisfied = hit if hit is not None else True  # 找不到判断词时按“满足”处理，避免漏报
    analysis = "\n".join(raw_lines[hit_idx + 1:]).strip() if satisfied else ""
    return satisfied, analysis
