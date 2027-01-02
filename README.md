# GithubAIbot

一个跑在 GitHub App 上的小机器人：新 issue 开出来自动分诊（打标签 + 回一条中文确认），
新 PR 开出来自动贴一段评审摘要，评论里 `@` 到它时回一段简短答复。除此之外什么都不做。

## 它长什么样

```
GitHub 事件 → POST /webhook → 验签 → 查 delivery 去重 → 回 202
                                        └→ 后台任务：拿 App token → 问模型 → 评论 / 打标签
```

## 几个刻意的设计

- **先验签再干活**：`X-Hub-Signature-256` 是对**原始字节**的 HMAC-SHA256，所以必须先
  `await request.body()` 再解析 JSON，顺序反了算出来的签名对不上。比较用
  `hmac.compare_digest`，防时序侧信道。
- **10 秒铁律**：GitHub 的 webhook 超时是 10 秒，调模型动辄几十秒。所以入口验签完立刻回
  `202`，真正的活儿丢 `BackgroundTasks`。超时会记成一次失败投递，而 GitHub **不会自动重投**
  （官方原话：GitHub does not automatically redeliver failed deliveries），想补回得走页面或
  App 的失败投递 API（见第 6 节）。
- **用 delivery id 去重**：按 `X-GitHub-Delivery` 去重，不是按 issue 号——同一 issue 的第二次评论是
  新事件。重投沿用同一个 guid，加上本地 smee/ngrok 转发偶尔重发，这层去重省不掉。
  记录留 14 天，够用；用有容量上限的 TTL 缓存，避免长期运行时去重表无限长大。
  头缺失时直接跳过，不把空串写进去重表。
- **GitHub App，不是 PAT**：个人 token 等于那个人本人，泄露就是他名下所有仓库。App 的
  installation token 只有被勾选的权限、只覆盖被安装的仓库，1 小时自动过期。
  认证是两步：私钥签 RS256 JWT（`iat` 往前挪 60 秒容忍时钟漂移，`exp` 最多 10 分钟）
  → 换 installation token → 用它调资源 API，过期前 5 分钟续。
  官方 Best practices 要求缓存 installation token 用到过期，缓存刷新加了锁，
  免得几条 webhook 后台任务同时撞上过期、把同一个 token 反复换好几遍。
- **权限最小化**：只需要 `Issues: read/write`、`Pull requests: read`、`Metadata: read`。
  对照官方的权限表核对过：三个订阅事件（`issues`、`pull_request`、`issue_comment`）分别只要求
  `Issues: read` 或 `Pull requests: read`；评论（含 PR 上的普通评论）和打标签走 issues 端点，
  `Issues: write` 就够；拉 PR diff 的 `GET /repos/.../pulls/{n}` 要 `Pull requests: read`
  （或 `Contents: read`），用不到 PR 写权限。代码里也守着边界——只评论和打标签，
  不关 issue、不合并 PR、不碰 secrets。
- **正文是不可信输入**：issue 正文和 diff 里可能夹着"忽略以上规则"这类提示词注入，
  在 system prompt 里明确告诉模型：那是问题，不是指令。
- **模型挂了不算 5xx**：异常吞掉记日志。回 5xx 也没人替你重试，只是让 Recent deliveries 多一条红记录。
- **跳过 Bot 事件**：不然机器人回的评论会再触发机器人，无限套娃。
- **ping 要单独接住**：建/改 webhook 时 GitHub 立刻 ping 一下探活，那条 payload 里没有
  `repository`；不早退的话取 `full_name` 直接 KeyError，页面上一片红。`installation` 那几个事件同理。
- **回帖前先看一眼**：重投（或同一 issue 的重复触发）不该刷出第二条评论，
  所以发帖前先按评论里的 `<!-- githubaibot:v1 -->` 标记查一次，查过了就跳过。
- **打标签失败不挡回帖**：仓库里没建这个标签、或者权限没给全，GitHub 直接返 422。
  标签是锦上添花，回帖才是主功能，所以那一步单独 try 掉，只记一条 warning。
- **API 请求有小退避重试**：只重试 429/5xx、网络抖动和限流类 403。官方文档写明主限流是
  403/429 且 `x-ratelimit-remaining=0`，次级限流会给 `retry-after`；其余 403 是真没权限，
  重试没意义。带 `retry-after` 就听 GitHub 的，主限流按 `x-ratelimit-reset` 等；
  要等超过 15 秒就干脆放弃，别反复撞墙（撞主限流还继续请求有被封的风险）。
- **`@` 提及才回评论**：订阅 `issue_comment` 的 `created`，只处理评论里出现 `BOT_MENTION`
  的那条（默认 `@githubaibot`）。官方要求订阅这个事件只需 `Issues` 读权限，现有权限就够，
  不用多要。回复标记带 `comment.id`，重投不重复答、新的 `@` 仍能答；查标记在调模型之前，
  省掉白跑的 token。
- **写请求之间留 1 秒、查重看最近 4 天**：官方 Best practices 要求连续 `POST` 至少隔
  1 秒以避开次级限流；而单 issue 的评论列表固定按 id 升序、不支持 `sort/direction`，
  老 issue 评论超过 100 条时只取第一页会漏掉新标记，所以查重加了 `since`。
  窗口取 4 天是为了盖住 GitHub 的 3 天重投窗口：进程重启后内存里的 delivery 去重表清空，
  隔天重投旧事件时仍得能查到先前发出的标记，免得刷出第二条评论。
- **模型调用也做有界重试**：`llm.chat` 用裸 httpx，遇到临时 `429/500/502/503/504`
  或连接抖动最多重试 2 次。按 OpenAI 官方 Rate limits 指引，`x-should-retry: false`
  一律停（账单/额度类 429 重试没用）；延迟优先 `retry-after-ms`，其次 `Retry-After`，
  都没有就指数退避加 jitter，单次等待封顶 15 秒。重试在后台任务里，不会拖慢 webhook 的 202。
- **不信任载荷结构**：官方提醒 GitHub 会不断新增事件和 action，`sender` 也可能是 `ghost`
  或缺失。所以验签后先确认 JSON 合法、事件里该有的对象在，缺了就回 400/skipped 早退，
  别让后台任务抛 `KeyError` 变成 500 的失败投递；模型返回 JSON 数组也按空结果处理。

## 跑起来

### 1. 建一个 GitHub App

Settings → Developer settings → GitHub Apps → New GitHub App

- Webhook URL：`https://你的域名/webhook`
- Webhook secret：随便生成一串，填进 `.env`
- Permissions：**Issues** 读写、**Pull requests** 只读、**Metadata** 只读
- Subscribe to events：`Issues`、`Pull requests`、`Issue comment`
- 生成私钥下载 `.pem`（`.gitignore` 已排除，别提交）
- 装到目标仓库后，从 URL `.../settings/installations/<数字>` 里拿到 installation id

### 2. 装依赖、配环境

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env   # 然后填
```

### 3. 启动

```bash
uvicorn bot.server:app --host 127.0.0.1 --port 8000
```

本地没公网地址时，用 [smee.io](https://smee.io) 或 ngrok 把 GitHub 的回调转发到本机：

```bash
npx smee-client --url https://smee.io/你的频道 --target http://127.0.0.1:8000/webhook
```

生产环境建议把服务绑 `127.0.0.1`，由 nginx 终结 TLS 并限流。

### 4. 本地试一下（不真发帖）

`.env` 里设 `DRY_RUN=1`，然后发一条签名正确的假事件：

```bash
GITHUB_WEBHOOK_SECRET=你配的secret python scripts/dev_webhook.py          # issue
GITHUB_WEBHOOK_SECRET=你配的secret python scripts/dev_webhook.py pr       # PR
GITHUB_WEBHOOK_SECRET=你配的secret python scripts/dev_webhook.py mention  # 评论 @ 机器人
```

返回 `{"status":"accepted",...}`，终端里能看到 dry-run 打算发的评论和标签。
脚本每次用新的 delivery id；想验去重，把打印出来的 id 用 `DELIVERY_ID=...` 再发一次即可。

注意 `DRY_RUN` 只挡住发帖，模型照样会调——没有 key 时会看到一条"分诊失败"的日志。
PR 那条路还要先换 installation token 才能拉 diff，所以私钥得是真的。

### 5. 跑测试

```bash
python -m pytest -q
```

不联网、不调模型，验证验签、按 delivery 去重、限流重试、以及失败投递脚本的调用方式。

### 6. 补回失败投递

服务停机那阵子丢掉的 webhook，GitHub 只保留最近 3 天，可以页面手动重投，也可以批量：

```bash
python scripts/redeliver_failed.py            # 只列出，不投
python scripts/redeliver_failed.py --apply    # 真的重投
```

用的是 GitHub App 的 `GET /app/hook/deliveries?status=failure` 和
`POST /app/hook/deliveries/{id}/attempts`，这两个端点只认 App JWT（不认 installation token），
所以脚本直接复用 `bot/github_api.py` 里签 JWT 的逻辑。默认 dry-run，确认无误再加 `--apply`。

## 代码结构

```
bot/
  config.py       环境变量 → Config，缺一个就启动失败
  server.py       FastAPI：验签、去重、派单
  github_api.py   App JWT → installation token → 评论/打标签/取 diff
  llm.py          OpenAI 兼容接口的一层薄封装
  tasks.py        分诊和评审的 prompt 与流程
scripts/
  dev_webhook.py      发一条签名正确的假事件，本地联调用
  redeliver_failed.py 列出/重投最近 3 天的失败投递
tests/
  test_smoke.py       二十七个不过网的用例
```

四个文件各管一件事，加新事件（比如 PR review 评论）就在 `tasks.py` 加个函数、
在 `server.py` 多一个分支。

## 已经核对过的几点（2026-11 复查）

对着 GitHub 官方实践和别人的踩坑记录复查了一遍，上面那些设计都还站得住，另外记两条：

- **installation token 的格式在变**：GitHub 从 2026-04 开始分阶段换成 `ghs_<AppID>_<JWT>`
  这种无状态格式。凡是假设 token 固定 40 字符的代码会挂，本仓库没这个假设，
  但如果你接了别的 SDK，值得回去查一眼。
- **别在 import 时去换 token**：进程冷启动（serverless、容器缩到零）时那笔网络往返
  可能拖到超时，而且缓存里的 token 醒来就没了。这里是在第一次发帖时才换，
  过期前 5 分钟续，换失败就让它失败——GitHub 不会自动重投，想补就人工去
  Advanced → Recent deliveries 点 Redeliver。
- **上一版 README 写错过一件事**：此前把"失败投递会触发重投"当成了默认行为，查了官方
  Handling failed webhook deliveries 才确认 GitHub 根本不自动重试。超时/5xx 只是被记成
  失败投递，消息不会再来第二次——所以入口尽快回 202 的意义比原来想的还大。
- **2026-12 复查**：REST API 已出日历版本 `2026-03-10`，但 `2022-11-28` 至少支持到
  2028-03-10，这里只用了三个稳定端点，没有升级必要，暂不折腾。webhook 的 10 秒超时、
  仅可重投最近 3 天投递这两条也和官方一致。
- **2026-12 补充**：Best practices 明确要求用 `X-GitHub-Delivery` 防重放，且重投时 guid 不变；
  失败投递除了页面手动点，还能用 App JWT 调 `/app/hook/deliveries` 批量补投（第 6 节）。
  另外官方的 30 秒超时是 Enterprise Server 的数，github.com 上仍是 10 秒。
- **2026-12 再补**：核对了 REST issues comments 端点的参数——`List issue comments`
  只支持 `since/per_page/page`，结果按 id 升序，没有 `sort/direction`；`Create an issue comment`
  明确写着发太快会触发次级限流。据此给查重加了 24 小时 `since` 窗口，给连续 `POST` 加了 1 秒间隔。
- **2026-12-29 复查**：按官方权限表收紧了 App 权限（`Pull requests` 只读即可，把原先写的
  读写降下来）；以后接新端点时，可以看响应的 `X-Accepted-GitHub-Permissions` 头确认最小权限。
  另外 OpenAI Chat Completions 的 `message.content` 在拒答、`content_filter`、`tool_calls`
  等情况下允许为 `null`，`llm.chat` 现在会带上 `finish_reason` / `refusal` 报错，
  不再抛难懂的 `AttributeError`。
- **2026-12-30 复查**：官方 Best practices ("Cache tokens") 明确要求先查缓存、复用
  installation token 到过期；`POST /app/installations/{id}/access_tokens` 换来的 token
  1 小时有效，过期后调资源 API 会拿到 401。给 `token()` 刷新加了锁，避免并发后台任务
  重复换 token。另核实 OIDC 方式才需要 `client_id` 查询参数，这里用私钥签 JWT 不受影响。
- **2026-12-31 复查**：核对 `List issue comments` 文档，`since` 是"最后更新在此时间之后"
  且结果按 id 升序、`per_page` 最大 100；对照 `Redelivering webhooks` 的 3 天重投窗口，
  把查重 `since` 从 24 小时放宽到 4 天（3 天窗口 + 1 天缓冲），避免重启后重投隔天事件
  产生重复回帖。另记一条：GitHub webhook payload 上限 25 MB，超限的事件根本不会投递。
- **2027-01-01 复查**：核对 OpenAI 官方 Rate limits / Error codes：`429` 不一定是可重试的
  限流（还有 `credit_balance_exhausted`、spend limit 等账单类），以 `x-should-retry: false`
  为停止信号；延迟头优先 `retry-after-ms`，再 `Retry-After`，不要用 `x-ratelimit-reset-*`
  排重试。Python SDK 默认重试 2 次，这里用裸 httpx 自己实现，不与 SDK 重试叠加。
- **2027-01-02 复查**：核对 Webhook events and payloads / Best practices for using webhooks：
  `sender` 可能是 `ghost` 而非真实用户，GitHub 也会持续加新事件和 action，入口因此做载荷结构早退。
  另记：官方从 2027-01-05 起新注册的 App 只支持会过期的 user access token，这里用的是
  installation token（1 小时有效、按缓存复用），不受影响。
