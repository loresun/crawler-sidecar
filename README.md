# crawler-sidecar (:8313)

知乎 / 微博 / 贴吧 的采集器。接管本机已登录的 Chrome，不用扫码、不用维护 cookie。

> 跑起来后打开 <http://127.0.0.1:8313/manual> 有完整使用手册（前置条件 / 三种采法 / 各平台账号 ID / 排障 / 平台限制）。

## 两种运行形态

| | 边车模式（默认） | 独立模式 |
|---|---|---|
| 开关 | `CRAWLER_STANDALONE=0` | `CRAWLER_STANDALONE=1` |
| 抓取 | ✅ | ✅ |
| 存储 | ❌ 交给 8305 入 MySQL | ✅ 自己的本地 SQLite |
| 界面 | ❌ 用 8305 的 `/social` | ✅ 自带，访问 `/` |
| 定时采集 | ❌ 归 8305 调度 | ✅ 自带，规则存库、界面里增删改 |
| 依赖 | 需要 8305 | **无，可整体分发** |

独立模式是为了「把这套东西整个拷给别人」：对方配一个 SQLite 路径就能跑起来，
不需要 MySQL、不需要 8305。自带界面刻意零外部依赖（不引 CDN、不引框架，
样式与脚本全内联在 `app/webui/index.html`），少一个依赖就少一处装不上的可能。

### 独立模式的两种库

`CRAWLER_DB_BACKEND` = `sqlite`（默认）或 `mysql`。

```bash
# 独立 SQLite —— 零依赖，拷走就能跑
CRAWLER_STANDALONE=1 CRAWLER_SQLITE_PATH=./data/crawler.db python run.py

# MySQL —— 已经有实例的场景（需要 pip install pymysql）
CRAWLER_STANDALONE=1 CRAWLER_DB_BACKEND=mysql \
  CRAWLER_MYSQL_HOST=127.0.0.1 CRAWLER_MYSQL_USER=xxx \
  CRAWLER_MYSQL_PASSWORD=xxx CRAWLER_MYSQL_DB=crawler python run.py

# 打开 http://127.0.0.1:8313/ ，页头会显示当前落在哪个库
```

表名统一带 `crawler_` 前缀（`crawler_documents` / `crawler_comments` /
`crawler_accounts`）—— 这样即使把它指向一个已有的 MySQL（比如 8305 的 aidocs），
也不会跟人家的 `documents` 撞车。

`pymysql` 是**可选依赖**：不装完全不影响 SQLite 模式，只有真选了 mysql 才会 import
（没装会给一句人话，不是裸 ImportError）。

⚠️ 独立模式的存储层（`app/store.py` + `app/db.py`）**刻意不复用 8305 的代码**。
这份重复是可分发性的代价，是有意的。

## 原理

用 Playwright `connect_over_cdp` 接管本机 `127.0.0.1:9222` 上已登录的 Chrome，
**复用 `browser.contexts[0]`（默认 context）**，因此天然带着用户的真实登录态与
指纹，不需要维护 cookie 文件、不需要扫码。

> ⚠️ 绝不能改成 `browser.new_context()` —— 那是干净上下文，不带登录 cookie，
> 接管 9222 就失去了全部意义。

playwright driver 与 CDP 连接是模块级单例并按需重连（每请求起一次 driver
要多花 0.5~1s，调度器批量跑时会被放大）。

## 接口

| 方法 | 路径 | 说明 |
|---|---|---|
| POST | `/crawl/{platform}/search` | 关键词搜索 |
| POST | `/crawl/{platform}/detail` | 按链接取正文 |
| POST | `/crawl/{platform}/creator` | 账号追更，额外返回 `profile` |
| GET | `/healthz` | 浏览器连通性（默认轻量、不开页面；`?deep=1` 才查登录态，结果缓存 10 分钟） |
| GET | `/` | 自带界面（仅独立模式有数据） |
| GET | `/manual` | 使用手册（随项目分发，不用另找文档） |
| GET | `/api/stats` · `/api/documents` · `/api/documents/{id}` · `/api/accounts` | 独立模式的数据接口；边车模式下返回 409 |
| CRUD | `/api/schedules`（GET/POST）· `/api/schedules/{id}`（PUT/DELETE）· `/api/schedules/{id}/run` | 定时规则，仅独立模式 |

`platform` ∈ `zhihu` / `weibo` / `tieba`。返回统一为
`{platform, items[], comments[], profile?, errors[]}`。

`creator` 的 `user_id` 各平台语义不同：

| 平台 | user_id |
|---|---|
| 微博 | 数字 uid |
| 知乎 | `url_token`（主页 URL 里 `/people/` 后那串） |
| 贴吧 | `portrait`（形如 `tb.1.xxxx.yyyy`） |

## 运行

pm2 进程名 `crawler-sidecar`：`pm2 restart crawler-sidecar`

依赖 9222 上的 Chrome 常开（由 `cdp-perm-watchdog` 保活）。

测试：`.venv/bin/python -m pytest tests/ -q`（纯解析层单测，不需要浏览器）

## 各平台实测要点

写实现前踩过的坑，改代码前先看这里：

**微博** —— 搜索页链接带 `?refer_flag=`，该值随请求变化，而 8305 用 `source_url`
做去重键，故 `normalize_weibo_url` 会剥掉查询参数。

**知乎** —— `limit` 不能直接透传给 `search_v3`：每页混着 `ai_zhida` /
`knowledge_ad` / `relevant_query` 非内容卡片（实测 20 条里仅 16 条可入库），
所以固定 20 条一页翻、滤够为止。另外搜索返回的 answer 对象常不带 `question`
字段，缺 qid 时退到 `/answer/{id}`。

**贴吧** —— 三处与常见写法都不同：
1. 搜索 `/mo/q/search/multsearch` 返回 `data.card_list[]`，只有
   `cardStyle == "thread"` 是帖子；作者字段叫 `user` 不是 `author`，
   主键叫 `user_id` 不是 `id`，`portrait` 是完整头像 URL（要抠出 `tb.1.x.y` 段）
2. PC 页 `/p/{tid}` 的 `.d_post_content` 等选择器**全部命中 0**（正文未服务端
   渲染），可用的是移动版 `/mo/q/m?kz={tid}`
3. 楼层选择器是 `li.post_list_item` + 内部 `div.content`。曾用
   `div[class*=post]`，会匹配到底部「发表回复」表单，抓回来全是
   「发布 / 下载手机贴吧」垃圾

> 平台限制（非实现缺陷）：贴吧网页版只渲染前几条回复，页面明写「打开贴吧App
> 查看全部 N 条评论」，故贴吧评论天然只能采到少数几条。

## 排障

- `browser_connected: false` → 先看 `curl http://127.0.0.1:9222/json/version`
- 某平台 `logged_in: false` → 在那个 Chrome 里重新登录该平台，无需重启本服务
  （8305 侧会收到 `login_expired` 并推飞书告警）

## 出处

平台接口与三范式（search / detail / creator）的思路参考
[MediaCrawler](https://github.com/NanmiCoder/MediaCrawler)。该项目是
**Non-Commercial Learning License 1.1**，本服务为自建知识库自用，未复制其代码。
