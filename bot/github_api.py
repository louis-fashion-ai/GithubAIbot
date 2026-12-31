"""GitHub App 认证 + 用到的几个 API。

认证链路：私钥签一个 9 分钟有效的 JWT -> 换一个 1 小时有效的 installation token
-> 拿这个 token 去调资源 API。token 在过期前 5 分钟重新换，别永久缓存。
"""

import threading
import time
from datetime import datetime, timedelta, timezone

import httpx
import jwt

API = "https://api.github.com"
HEADERS = {
    "Accept": "application/vnd.github+json",
    "X-GitHub-Api-Version": "2022-11-28",
}


class GitHub:
    def __init__(self, cfg):
        self.cfg = cfg
        self._token = ""
        self._expires_at = 0.0
        self._last_post = 0.0
        self._post_lock = threading.Lock()
        self._token_lock = threading.Lock()

    def _app_jwt(self) -> str:
        now = int(time.time())
        return jwt.encode(
            # iat 往前挪 60 秒容忍时钟漂移，exp 最多 10 分钟
            {"iat": now - 60, "exp": now + 540, "iss": self.cfg.app_id},
            self.cfg.private_key,
            algorithm="RS256",
        )

    def token(self) -> str:
        # 官方建议缓存 installation token 用到过期；多个后台任务同时进来时
        # 加把锁，别并发刷新把同一个 token 换好几遍。
        with self._token_lock:
            if self._token and self._expires_at - time.time() > 300:
                return self._token
            r = httpx.post(
                f"{API}/app/installations/{self.cfg.installation_id}/access_tokens",
                headers={**HEADERS, "Authorization": f"Bearer {self._app_jwt()}"},
                timeout=15,
            )
            r.raise_for_status()
            data = r.json()
            self._token = data["token"]
            self._expires_at = (
                datetime.strptime(data["expires_at"], "%Y-%m-%dT%H:%M:%SZ")
                .replace(tzinfo=timezone.utc)
                .timestamp()
            )
            return self._token

    @staticmethod
    def _retry_wait(r: httpx.Response, attempt: int) -> float | None:
        """返回该等几秒；None 表示不该重试。官方限流文档：
        主限流 403/429 且 x-ratelimit-remaining=0，要等 x-ratelimit-reset；
        次级限流会给 retry-after；其余 403 是真没权限，重试也没用。"""
        if r.status_code not in (429, 500, 502, 503, 504) and not (
            r.status_code == 403
            and (r.headers.get("x-ratelimit-remaining") == "0" or "retry-after" in r.headers)
        ):
            return None

        h = r.headers
        delay = 2 ** attempt
        if h.get("retry-after"):
            try:
                delay = float(h["retry-after"])
            except ValueError:
                pass  # HTTP-date 之类不认识的格式，退回指数退避
        if h.get("x-ratelimit-remaining") == "0" and h.get("x-ratelimit-reset"):
            try:
                delay = max(delay, float(h["x-ratelimit-reset"]) - time.time())
            except ValueError:
                pass
            if delay > 15:
                return None  # 主限流要等整点，别反复撞墙
        return min(max(delay, 0), 15)

    def _request(self, method: str, path: str, **kwargs) -> httpx.Response:
        headers = {
            **HEADERS,
            **kwargs.pop("headers", {}),
            "Authorization": f"Bearer {self.token()}",
        }
        for attempt in range(3):
            try:
                r = httpx.request(
                    method, f"{API}{path}", headers=headers, timeout=30, **kwargs
                )
            except httpx.TransportError:
                # 连接被掐断这类网络抖动，退避一下再试
                if attempt == 2:
                    raise
                time.sleep(2 ** attempt)
                continue
            wait = self._retry_wait(r, attempt) if attempt < 2 else None
            if wait is not None:
                time.sleep(wait)
                continue
            r.raise_for_status()
            return r

    def _post(self, path: str, payload: dict) -> None:
        # 官方 Best practices：连续的写请求至少隔 1 秒，免得撞上次级限流。
        with self._post_lock:
            gap = time.monotonic() - self._last_post
            if gap < 1:
                time.sleep(1 - gap)
            self._last_post = time.monotonic()
        self._request("POST", path, json=payload)

    def comment(self, repo: str, number: int, body: str) -> None:
        if self.cfg.dry_run:
            print(f"[dry-run] comment {repo}#{number}\n{body}\n")
            return
        self._post(f"/repos/{repo}/issues/{number}/comments", {"body": body})

    def add_labels(self, repo: str, number: int, labels: list) -> None:
        if not labels:
            return
        if self.cfg.dry_run:
            print(f"[dry-run] labels {repo}#{number} -> {labels}")
            return
        self._post(f"/repos/{repo}/issues/{number}/labels", {"labels": labels})

    def already_commented(self, repo: str, number: int, marker: str) -> bool:
        """重投（或对同一 issue 的重复触发）不该刷出第二条评论。查一次比事后删容易。"""
        if self.cfg.dry_run:
            return False
        # 这个端点按 id 升序返回，且没有 sort/direction。老 issue 评论超过 100 条时，
        # 只取第一页会漏掉刚发出的标记；加 since 把范围收在最近几天的新评论里。
        # GitHub 只让重投最近 3 天的投递，进程重启后 _seen 会清空，所以查重窗口
        # 得盖住整个重投窗口（多留 1 天缓冲），否则隔天重投会刷出第二条评论。
        since = (datetime.now(timezone.utc) - timedelta(days=4)).strftime(
            "%Y-%m-%dT%H:%M:%SZ"
        )
        r = self._request(
            "GET",
            f"/repos/{repo}/issues/{number}/comments",
            params={"per_page": 100, "since": since},
        )
        return any(marker in c.get("body", "") for c in r.json())

    def pr_diff(self, repo: str, number: int) -> str:
        r = self._request(
            "GET",
            f"/repos/{repo}/pulls/{number}",
            headers={"Accept": "application/vnd.github.v3.diff"},
        )
        return r.text[:20000]
