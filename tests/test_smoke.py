"""最小验证：验签、去重、派单。不联网、不调模型。

server 在 import 时就会读环境变量，所以先把环境摆好。
"""

import hashlib
import hmac
import json
import os
import time as _time

os.environ.update(
    GITHUB_APP_ID="1",
    GITHUB_PRIVATE_KEY="unused",
    GITHUB_INSTALLATION_ID="2",
    GITHUB_WEBHOOK_SECRET="secret",
    LLM_API_KEY="sk-test",
    DRY_RUN="1",
)

from fastapi.testclient import TestClient  # noqa: E402
from cachetools import TTLCache  # noqa: E402

from bot import server, tasks  # noqa: E402
from bot.server import app  # noqa: E402

SECRET = "secret"
ISSUE = {
    "action": "opened",
    "repository": {"full_name": "you/repo"},
    "issue": {"number": 1, "title": "启动就报 500", "body": "日志里只有一行 error"},
    "sender": {"type": "User"},
}


def post(raw: bytes, delivery: str | None = "d1", event: str = "issues", secret: str = SECRET):
    sig = "sha256=" + hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()
    headers = {
        "Content-Type": "application/json",
        "X-GitHub-Event": event,
        "X-Hub-Signature-256": sig,
    }
    if delivery is not None:
        headers["X-GitHub-Delivery"] = delivery
    return TestClient(app).post("/webhook", content=raw, headers=headers)


def setup_function():
    server._seen.clear()


def test_bad_signature_is_401():
    r = post(json.dumps(ISSUE).encode(), secret="wrong")
    assert r.status_code == 401


def test_duplicate_delivery_is_skipped():
    raw = json.dumps(ISSUE).encode()
    assert post(raw).status_code == 202
    assert post(raw).json() == {"skipped": "duplicate delivery"}


def test_delivery_cache_expires(monkeypatch):
    clock = [0.0]
    monkeypatch.setattr(
        server, "_seen", TTLCache(maxsize=10, ttl=3, timer=lambda: clock[0])
    )
    assert server.first_time("old")
    clock[0] = 4
    assert server.first_time("old")
    assert not server.first_time("old")


def test_delivery_cache_is_bounded(monkeypatch):
    monkeypatch.setattr(
        server, "_seen", TTLCache(maxsize=2, ttl=60, timer=lambda: 0.0)
    )
    assert server.first_time("a")
    assert server.first_time("b")
    assert server.first_time("c")
    assert len(server._seen) == 2
    assert server.first_time("a")


def test_missing_delivery_id_does_not_poison_dedupe():
    """没有 delivery 头时别把空串记进去重表，否则后续正常请求全被静默跳过。"""
    raw = json.dumps(ISSUE).encode()
    assert post(raw, delivery=None).json() == {"skipped": "no delivery id"}
    assert post(raw, delivery="d-real").status_code == 202


def test_ping_does_not_500():
    """建 webhook 时那条 ping 没有 repository，以前直接 KeyError 变成 500。"""
    raw = json.dumps({"zen": "Design for failure.", "hook_id": 1}).encode()
    r = post(raw, delivery="ping-1", event="ping")
    assert r.status_code == 200 and r.json()["pong"] == "Design for failure."


def test_malformed_json_is_400_not_500():
    """签名合法但正文不是 JSON 时返回 400，别在 Recent deliveries 里留红记录。"""
    r = post(b"not json", delivery="bad-json")
    assert r.status_code == 400 and r.json() == {"skipped": "invalid json"}


def test_event_missing_expected_object_is_skipped(monkeypatch):
    """载荷缺 issue 等对象时早退，不派后台任务也不 500。"""
    calls = []
    monkeypatch.setattr(tasks, "triage_issue", lambda *a: calls.append(a))
    payload = {"action": "opened", "repository": {"full_name": "you/repo"}, "sender": None}
    r = post(json.dumps(payload).encode(), delivery="no-item")
    assert r.status_code == 200 and r.json() == {"skipped": "issues: no item"}
    assert not calls


def test_parse_json_array_falls_back_to_empty():
    """模型偶尔返回 JSON 数组，按空结果处理，别触发 AttributeError。"""
    assert tasks._parse_json('["bug"]') == {}


def test_label_failure_still_posts_comment(monkeypatch):
    """标签没建好不该连回帖一起吞掉——这条以前是整段 try 一起挂。"""
    posted = []

    class FakeGH:
        def add_labels(self, *a):
            raise RuntimeError("422: label does not exist")

        def already_commented(self, *a):
            return False

        def comment(self, repo, number, body):
            posted.append(body)

    monkeypatch.setattr(
        tasks.llm, "chat", lambda *a, **k: '{"labels": ["bug"], "reply": "收到"}'
    )
    cfg = type("Cfg", (), {"labels": ("bug",)})()
    tasks.triage_issue(FakeGH(), cfg, "you/repo", {"number": 2, "title": "t", "body": "b"})

    assert len(posted) == 1 and tasks.MARKER in posted[0]


def test_issue_opened_dispatches_triage(monkeypatch):
    calls = []
    monkeypatch.setattr(tasks, "triage_issue", lambda *a: calls.append(a))
    r = post(json.dumps(ISSUE).encode())
    assert r.json() == {"status": "accepted", "event": "issues"}
    assert len(calls) == 1


def _mention_payload(body="收到了吗 @GitHubAIBot？", action="created"):
    return {
        "action": action,
        "repository": {"full_name": "you/repo"},
        "issue": {"number": 3, "title": "t", "body": "b"},
        "comment": {"id": 77, "body": body},
        "sender": {"type": "User"},
    }


def test_mention_dispatches_reply(monkeypatch):
    calls = []
    monkeypatch.setattr(tasks, "reply_mention", lambda *a: calls.append(a))
    r = post(json.dumps(_mention_payload()).encode(), delivery="m1", event="issue_comment")
    assert r.status_code == 202
    assert len(calls) == 1 and calls[0][-1]["id"] == 77


def test_comment_without_mention_is_skipped(monkeypatch):
    calls = []
    monkeypatch.setattr(tasks, "reply_mention", lambda *a: calls.append(a))
    r = post(
        json.dumps(_mention_payload(body="普通评论", action="edited")).encode(),
        delivery="m2",
        event="issue_comment",
    )
    assert r.json() == {"skipped": "issue_comment/edited"}
    assert not calls


def test_reply_mention_dedupes_per_comment_before_llm(monkeypatch):
    """查过标记的评论不再调模型；标记带 comment id，不撞分诊的 MARKER。"""
    called = []
    monkeypatch.setattr(tasks.llm, "chat", lambda *a: (called.append(a), "回答")[1])
    posted = []

    class FakeGH:
        def already_commented(self, repo, number, marker):
            return marker == "<!-- githubaibot:reply:77 -->"

        def comment(self, repo, number, body):
            posted.append(body)

    cfg = type("Cfg", (), {"bot_mention": "@githubaibot"})()
    tasks.reply_mention(
        FakeGH(), cfg, "you/repo", {"number": 3, "title": "t"},
        {"id": 77, "body": "@githubaibot 怎么查？"},
    )
    assert not called and not posted


# ---- _request 的小退避重试 ----

import pytest  # noqa: E402
import httpx  # noqa: E402

import bot.github_api as ga  # noqa: E402


class _Resp:
    def __init__(self, status, headers=None):
        self.status_code = status
        self.headers = headers or {}

    def raise_for_status(self):
        if self.status_code >= 400:
            req = httpx.Request("GET", "https://api.github.com/x")
            raise httpx.HTTPStatusError(
                f"{self.status_code} error",
                request=req,
                response=httpx.Response(self.status_code, request=req),
            )

    def json(self):
        return []


def _gh():
    gh = ga.GitHub(type("Cfg", (), {})())
    gh._token = "t"  # 绕开换 token 的网络往返，直接给个没过期的
    gh._expires_at = _time.time() + 3600
    return gh


def test_5xx_retried_then_ok(monkeypatch):
    """偶发 503 该退避重试一次，而不是直接把分诊挂掉。"""
    calls, slept = [], []
    responses = [_Resp(503), _Resp(200)]
    monkeypatch.setattr(
        ga.httpx, "request", lambda m, u, **k: (calls.append(u), responses.pop(0))[1]
    )
    monkeypatch.setattr(ga.time, "sleep", slept.append)

    r = _gh()._request("GET", "/repos/x/y")
    assert r.status_code == 200
    assert len(calls) == 2 and slept


def test_403_without_ratelimit_is_not_retried(monkeypatch):
    """403 且 x-ratelimit-remaining 不为 0，说明是真没权限，重试没有意义。"""
    calls, slept = [], []
    responses = [_Resp(403, {"x-ratelimit-remaining": "4990"})]
    monkeypatch.setattr(
        ga.httpx, "request", lambda m, u, **k: (calls.append(u), responses.pop(0))[1]
    )
    monkeypatch.setattr(ga.time, "sleep", slept.append)

    with pytest.raises(httpx.HTTPStatusError):
        _gh()._request("GET", "/repos/x/y")
    assert len(calls) == 1 and not slept


def test_secondary_rate_limit_403_with_retry_after(monkeypatch):
    """次级限流也会返 403，靠 retry-after 识别，别当成没权限。"""
    calls, slept = [], []
    responses = [_Resp(403, {"retry-after": "3"}), _Resp(200)]
    monkeypatch.setattr(
        ga.httpx, "request", lambda m, u, **k: (calls.append(u), responses.pop(0))[1]
    )
    monkeypatch.setattr(ga.time, "sleep", slept.append)

    assert _gh()._request("GET", "/repos/x/y").status_code == 200
    assert len(calls) == 2 and slept == [3.0]


def test_primary_rate_limit_far_reset_gives_up(monkeypatch):
    """主限流要等整点（远超 cap），直接放弃而不是反复撞墙。"""
    calls, slept = [], []
    responses = [
        _Resp(429, {"x-ratelimit-remaining": "0", "x-ratelimit-reset": str(_time.time() + 3600)})
    ]
    monkeypatch.setattr(
        ga.httpx, "request", lambda m, u, **k: (calls.append(u), responses.pop(0))[1]
    )
    monkeypatch.setattr(ga.time, "sleep", slept.append)

    with pytest.raises(httpx.HTTPStatusError):
        _gh()._request("GET", "/repos/x/y")
    assert len(calls) == 1 and not slept


def test_redeliver_script_uses_app_jwt(monkeypatch):
    """失败投递 API 只认 App JWT；默认只看不投，--apply 才 POST /attempts。"""
    from scripts import redeliver_failed as rf

    monkeypatch.setattr(rf.config, "load", lambda: type("Cfg", (), {})())
    monkeypatch.setattr(rf.github_api.GitHub, "_app_jwt", lambda self: "app-jwt")

    class _Resp:
        def __init__(self, status, data):
            self.status_code = status
            self._data = data

        def raise_for_status(self):
            pass

        def json(self):
            return self._data

    gets, posts = [], []
    delivery = {"id": 42, "event": "issues", "action": "opened", "status_code": 500, "guid": "g1"}
    monkeypatch.setattr(
        rf.httpx, "get",
        lambda url, **k: (gets.append((url, k)), _Resp(200, [delivery]))[1],
    )
    monkeypatch.setattr(
        rf.httpx, "post",
        lambda url, **k: (posts.append((url, k)), _Resp(202, {}))[1],
    )

    rf.main(apply=False)
    assert gets[0][1]["params"]["status"] == "failure"
    assert gets[0][1]["headers"]["Authorization"] == "Bearer app-jwt"
    assert not posts

    rf.main(apply=True)
    assert posts[0][0].endswith("/app/hook/deliveries/42/attempts")
    assert posts[0][1]["headers"]["Authorization"] == "Bearer app-jwt"


def test_already_commented_narrows_to_recent_comments(monkeypatch):
    """since 既要避开老 issue 第一页看不到新标记，也要盖住 3 天重投窗口。"""
    calls = []
    marker = "<!-- githubaibot:v1 -->"

    class _Comments:
        def json(self):
            return [{"body": f"收到\n\n{marker}"}]

    monkeypatch.setattr(
        ga.GitHub, "_request",
        lambda self, method, path, **kw: (calls.append(kw), _Comments())[1],
    )
    gh = _gh()
    gh.cfg.dry_run = False
    assert gh.already_commented("you/repo", 1, marker)
    from datetime import datetime, timezone

    since = calls[0]["params"]["since"]
    assert calls[0]["params"]["per_page"] == 100
    assert since.endswith("Z") and "T" in since
    days_ago = (
        datetime.now(timezone.utc)
        - datetime.strptime(since, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    ).days
    assert 3 <= days_ago <= 5


def test_consecutive_posts_are_paced(monkeypatch):
    """官方建议连续写请求至少隔 1 秒，避免次级限流。"""
    calls, slept = [], []
    monkeypatch.setattr(ga.GitHub, "_request", lambda self, *a, **k: calls.append(a))
    monkeypatch.setattr(ga.time, "sleep", slept.append)
    gh = _gh()
    gh._last_post = ga.time.monotonic()
    gh._post("/repos/x/y/issues/1/comments", {"body": "hi"})
    assert len(calls) == 1 and slept and slept[0] > 0.9


def test_concurrent_token_refresh_only_mints_once(monkeypatch):
    """官方建议缓存 installation token；多个后台任务同时过期也只该换一次。"""
    import threading
    from datetime import datetime, timedelta, timezone

    calls = []

    class _TokenResp:
        def raise_for_status(self):
            pass

        def json(self):
            exp = datetime.now(timezone.utc) + timedelta(hours=1)
            return {"token": "t-new", "expires_at": exp.strftime("%Y-%m-%dT%H:%M:%SZ")}

    def fake_post(*a, **k):
        calls.append(1)
        _time.sleep(0.05)  # 让其他线程有机会同时进到 token()
        return _TokenResp()

    monkeypatch.setattr(ga.httpx, "post", fake_post)
    monkeypatch.setattr(ga.GitHub, "_app_jwt", lambda self: "jwt")
    gh = _gh()
    gh.cfg.installation_id = "1"
    gh._token = ""
    threads = [threading.Thread(target=gh.token) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(calls) == 1


# ---- llm.chat 对 content=null 的兜底 ----

from bot import llm  # noqa: E402


def _fake_llm_response(monkeypatch, data):
    class _Resp:
        status_code = 200
        headers = {}

        def raise_for_status(self):
            pass

        def json(self):
            return data

    monkeypatch.setattr(llm.httpx, "post", lambda *a, **k: _Resp())


def test_chat_null_content_reports_reason(monkeypatch):
    """content_filter 会让 message.content 为 null，报错要说清原因而不是 AttributeError。"""
    _fake_llm_response(
        monkeypatch,
        {"choices": [{"finish_reason": "content_filter", "message": {"content": None}}]},
    )
    cfg = type("Cfg", (), {"llm_base_url": "http://x", "llm_api_key": "k", "llm_model": "m"})()
    with pytest.raises(ValueError, match="content_filter"):
        llm.chat(cfg, "sys", "user")


def test_chat_refusal_is_not_silently_treated_as_empty(monkeypatch):
    """拒答时 content 可能为空、refusal 有内容，日志里应能看见 refusal。"""
    _fake_llm_response(
        monkeypatch,
        {"choices": [{"finish_reason": "stop", "message": {"content": None, "refusal": "抱歉"}}]},
    )
    cfg = type("Cfg", (), {"llm_base_url": "http://x", "llm_api_key": "k", "llm_model": "m"})()
    with pytest.raises(ValueError, match="抱歉"):
        llm.chat(cfg, "sys", "user")


# ---- llm.chat 的临时错误退避重试 ----

def _llm_cfg():
    return type("Cfg", (), {"llm_base_url": "http://x", "llm_api_key": "k", "llm_model": "m"})()


def test_chat_retries_429_and_prefers_retry_after_ms(monkeypatch):
    """官方要求优先 retry-after-ms，其次 Retry-After；临时限流后应能继续拿到结果。"""
    slept = []

    class _Resp:
        def __init__(self, status, headers=None, body=None):
            self.status_code, self.headers, self._body = status, headers or {}, body

        def raise_for_status(self):
            if self.status_code >= 400:
                raise RuntimeError(f"HTTP {self.status_code}")

        def json(self):
            return self._body

    responses = [
        _Resp(429, {"retry-after-ms": "250", "retry-after": "99"}),
        _Resp(200, body={"choices": [{"message": {"content": " 好了 "}}]}),
    ]
    monkeypatch.setattr(llm.httpx, "post", lambda *a, **k: responses.pop(0))
    monkeypatch.setattr(llm.time, "sleep", slept.append)

    assert llm.chat(_llm_cfg(), "sys", "user") == "好了"
    assert slept == [0.25]


def test_chat_stops_when_x_should_retry_false(monkeypatch):
    """账单/额度类 429 会带 x-should-retry: false，重试也没用，别白撞。"""
    calls = []

    class _Resp:
        status_code = 429
        headers = {"x-should-retry": "false", "retry-after": "1"}

        def raise_for_status(self):
            raise RuntimeError("HTTP 429")

    monkeypatch.setattr(llm.httpx, "post", lambda *a, **k: (calls.append(1), _Resp())[1])
    monkeypatch.setattr(llm.time, "sleep", lambda *_: calls.append("sleep"))

    with pytest.raises(RuntimeError, match="429"):
        llm.chat(_llm_cfg(), "sys", "user")
    assert calls == [1]


def test_chat_retries_503_overload_with_backoff(monkeypatch):
    """模型临时过载（503）没有延迟头时用有界指数退避 + jitter 重试。"""
    slept = []

    class _Resp:
        def __init__(self, status, headers=None, body=None):
            self.status_code, self.headers, self._body = status, headers or {}, body

        def raise_for_status(self):
            if self.status_code >= 400:
                raise RuntimeError(f"HTTP {self.status_code}")

        def json(self):
            return self._body

    responses = [
        _Resp(503, headers={}),
        _Resp(200, body={"choices": [{"message": {"content": "恢复"}}]}),
    ]
    monkeypatch.setattr(llm.httpx, "post", lambda *a, **k: responses.pop(0))
    monkeypatch.setattr(llm.time, "sleep", slept.append)
    monkeypatch.setattr(llm.random, "random", lambda: 0.1)

    assert llm.chat(_llm_cfg(), "sys", "user") == "恢复"
    assert slept == [1.1]
