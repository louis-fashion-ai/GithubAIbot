"""Webhook 入口。

GitHub 只给我们 10 秒，调模型动辄几十秒，所以验签后立刻回 202，活儿丢后台任务。
"""

import hashlib
import hmac
import json
import logging

from cachetools import TTLCache
from fastapi import BackgroundTasks, FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse

from . import config, github_api, tasks

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("githubaibot")

cfg = config.load()
gh = github_api.GitHub(cfg)
app = FastAPI(title="GithubAIbot")

# 重投窗口只有 3 天，留 14 天余量；容量上限防止长期运行时内存无限增长。
_seen = TTLCache(maxsize=10_000, ttl=14 * 24 * 3600)


def verify(body: bytes, sig: str, secret: str) -> None:
    """必须用原始字节验签：先 body() 后 json()，顺序反了算出来的签名对不上。"""
    expected = "sha256=" + hmac.new(
        secret.encode(), body, hashlib.sha256
    ).hexdigest()
    if not hmac.compare_digest(expected, sig):
        raise HTTPException(401, "bad signature")


def first_time(delivery_id: str) -> bool:
    if delivery_id in _seen:
        return False
    _seen[delivery_id] = True
    return True


@app.get("/healthz")
def healthz():
    return {"ok": True}


@app.post("/webhook")
async def webhook(request: Request, bg: BackgroundTasks):
    body = await request.body()
    verify(body, request.headers.get("X-Hub-Signature-256", ""), cfg.webhook_secret)

    event = request.headers.get("X-GitHub-Event", "")
    delivery = request.headers.get("X-GitHub-Delivery", "")
    # 官方要求用 X-GitHub-Delivery 防重放。正常投递一定有；别把空串写进去重表，
    # 否则万一代理剥掉这个头，第一条之后的所有请求都会被当成重复投递静默丢掉。
    if not delivery:
        return {"skipped": "no delivery id"}
    if not first_time(delivery):
        return {"skipped": "duplicate delivery"}

    try:
        payload = json.loads(body)
    except ValueError:
        return JSONResponse({"skipped": "invalid json"}, status_code=400)
    if not isinstance(payload, dict):
        return JSONResponse({"skipped": "invalid payload"}, status_code=400)
    # 自己发的评论不再触发自己，否则无限套娃
    if (payload.get("sender") or {}).get("type") == "Bot":
        return {"skipped": "bot event"}

    # 建/改 webhook 时 GitHub 会立刻 ping 一下探活，installation 这类事件也不带 repository。
    # 不早退的话下面取 full_name 直接 KeyError，GitHub 的 Recent deliveries 里就挂一条红的 500。
    if event == "ping":
        return {"pong": payload.get("zen", "")}

    repo = (payload.get("repository") or {}).get("full_name")
    if not repo:
        return {"skipped": f"{event}: no repository"}

    opened = payload.get("action") == "opened"
    item = payload.get("issue") or payload.get("pull_request") or {}
    # 官方提醒 GitHub 会不断加新事件和 action。事件名对上了但载荷缺关键对象时，
    # 别派给后台任务再抛 KeyError，直接跳过，免得留下一条 500 的失败投递。
    if not isinstance(item, dict) or not item:
        return {"skipped": f"{event}: no item"}
    comment = payload.get("comment") or {}
    if not isinstance(comment, dict):
        comment = {}

    if event == "issues" and opened:
        bg.add_task(tasks.triage_issue, gh, cfg, repo, item)
    elif event == "pull_request" and opened:
        bg.add_task(tasks.review_pr, gh, cfg, repo, item)
    elif (
        event == "issue_comment"
        and payload.get("action") == "created"
        and cfg.bot_mention in (comment.get("body") or "").lower()
    ):
        bg.add_task(tasks.reply_mention, gh, cfg, repo, item, comment)
    else:
        return {"skipped": f"{event}/{payload.get('action')}"}

    log.info("accepted %s %s#%s", event, repo, item.get("number"))
    return JSONResponse({"status": "accepted", "event": event}, status_code=202)
