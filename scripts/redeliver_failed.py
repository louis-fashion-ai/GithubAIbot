"""列出并重投 GitHub App 最近 3 天的失败 webhook 投递（默认只看不投）。

    python scripts/redeliver_failed.py            # 只列出来
    python scripts/redeliver_failed.py --apply    # 真的重投

GitHub 不会自动重投失败投递，但 App 提供了 REST API：
GET /app/hook/deliveries?status=failure 与 POST /app/hook/deliveries/{id}/attempts。
这两个端点只认 App JWT，不认 installation token，所以直接复用 github_api 里的签 JWT 逻辑。
重投沿用同一个 X-GitHub-Delivery（guid 不变），服务端已有的 delivery 去重和评论标记会挡住重复回帖。
"""

import os
import sys

import httpx

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
from bot import config, github_api  # noqa: E402


def main(apply: bool = False) -> None:
    cfg = config.load()
    jwt = github_api.GitHub(cfg)._app_jwt()
    headers = {**github_api.HEADERS, "Authorization": f"Bearer {jwt}"}

    r = httpx.get(
        f"{github_api.API}/app/hook/deliveries",
        params={"status": "failure", "per_page": 100},
        headers=headers,
        timeout=30,
    )
    r.raise_for_status()
    failed = r.json()
    print(f"failed deliveries: {len(failed)}")
    for d in failed:
        print(f"  {d['id']} {d['event']}/{d.get('action')} {d.get('status_code')} guid={d['guid']}")
        if apply:
            resp = httpx.post(
                f"{github_api.API}/app/hook/deliveries/{d['id']}/attempts",
                headers=headers,
                timeout=30,
            )
            resp.raise_for_status()
            print(f"    -> redelivered ({resp.status_code})")
    if not apply and failed:
        print("加 --apply 才会真的重投")


if __name__ == "__main__":
    main("--apply" in sys.argv)
