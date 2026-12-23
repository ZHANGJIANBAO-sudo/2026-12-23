"""AI 整理话语：把口语化、没条理的输入改写成清楚完整的表达。

复用 .env 里配置的大模型，不额外增加账号或费用。
"""
import requests
import zh

SYSTEM_PROMPT = (
    "你是表达整理助手。用户会用口语化、零散、没有条理的话描述需求。"
    "请把它整理成条理清晰、简明完整的一段话，方便对方直接理解。"
    "严格要求：\n"
    "1. 保留原意、事实、数字、名称和语气态度，不添加任何原文没有的信息。\n"
    "2. 不替用户做决定，不改变请求内容，不补全不确定的细节。\n"
    "3. 只输出整理后的正文，不要标题、解释、引号、前后缀或额外客套话。\n"
    "4. 如果原文已经很清楚，就原样返回。\n"
    "5. " + zh.PROMPT_RULE
)


def polish(text, base_url, api_key, model, timeout=60):
    """返回整理后的文本。text 为空时抛 ValueError。"""
    text = (text or "").strip()
    if not text:
        raise ValueError("输入内容为空")
    if not api_key:
        raise ValueError("未配置 API Key，请先在「设置」里填写")

    payload = {
        "model": model,
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": text},
        ],
        "temperature": 0.2,
    }
    # DeepSeek 默认思考模式会输出 reasoning，这里关掉，避免干扰纯文本整理
    if "deepseek" in (model or "").lower() or "deepseek" in (base_url or "").lower():
        payload["thinking"] = {"type": "disabled"}

    resp = requests.post(
        (base_url or "").rstrip("/") + "/chat/completions",
        json=payload,
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        },
        timeout=timeout,
    )
    resp.raise_for_status()
    data = resp.json()
    choices = data.get("choices") or []
    if not choices:
        raise ValueError("模型没有返回内容")
    message = choices[0].get("message") or {}
    content = (message.get("content") or "").strip()
    # 兼容少数服务把正文放在 reasoning_content 之外的异常结构
    if not content:
        raise ValueError("模型返回为空，请重试")
    return zh.to_simplified(content)
