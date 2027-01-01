"""OpenAI 兼容接口的极简封装：丢 prompt 进去，拿文本出来。"""

import random
import time

import httpx


def _retry_wait(r: httpx.Response, attempt: int) -> float | None:
    """临时 429/5xx 才重试；None 表示放弃。官方 Rate limits 指引：
    x-should-retry: false 优先级最高（账单/额度类 429 不该重试），
    延迟头优先 retry-after-ms，其次 Retry-After，再退回有界指数退避 + jitter。"""
    if r.status_code not in (429, 500, 502, 503, 504):
        return None
    if r.headers.get("x-should-retry", "").lower() == "false":
        return None
    for key, scale in (("retry-after-ms", 0.001), ("retry-after", 1.0)):
        if r.headers.get(key):
            try:
                return min(max(float(r.headers[key]) * scale, 0), 15)
            except ValueError:
                pass  # HTTP-date 之类不认识的格式，退回指数退避
    return min(2 ** attempt + random.random(), 15)


def chat(cfg, system: str, user: str, max_tokens: int = 600) -> str:
    url = f"{cfg.llm_base_url}/chat/completions"
    headers = {"Authorization": f"Bearer {cfg.llm_api_key}"}
    payload = {
        "model": cfg.llm_model,
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ],
        "temperature": 0.2,
        "max_tokens": max_tokens,
    }
    for attempt in range(3):
        try:
            r = httpx.post(url, headers=headers, json=payload, timeout=60)
        except httpx.TransportError:
            # 连接被掐断这类抖动，退避一下再试；这是裸 httpx 调用，没有 SDK 重试叠加。
            if attempt == 2:
                raise
            time.sleep(2 ** attempt + random.random())
            continue
        wait = _retry_wait(r, attempt) if attempt < 2 else None
        if wait is not None:
            time.sleep(wait)
            continue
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
