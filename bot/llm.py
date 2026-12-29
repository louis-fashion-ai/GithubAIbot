"""OpenAI 兼容接口的极简封装：丢 prompt 进去，拿文本出来。"""

import httpx


def chat(cfg, system: str, user: str, max_tokens: int = 600) -> str:
    r = httpx.post(
        f"{cfg.llm_base_url}/chat/completions",
        headers={"Authorization": f"Bearer {cfg.llm_api_key}"},
        json={
            "model": cfg.llm_model,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            "temperature": 0.2,
            "max_tokens": max_tokens,
        },
        timeout=60,
    )
    r.raise_for_status()
    choice = r.json()["choices"][0]
    msg = choice["message"]
    content = msg.get("content")
    if isinstance(content, str):
        return content.strip()
    # 官方 schema 里 content 允许为 null（拒答、content_filter、只出 tool_calls 等）。
    # 别让 None.strip() 抛个莫名的 AttributeError，把原因写清楚给日志看。
    detail = f"finish_reason={choice.get('finish_reason') or 'unknown'}"
    if msg.get("refusal"):
        detail += f", refusal={msg['refusal']}"
    raise ValueError(f"模型没有返回文本（{detail}）")
