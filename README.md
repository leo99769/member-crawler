# member-crawler

面向「需登录、按会员权限可见」的资源站点，做**合规、稳定、可断点续爬**的采集与本地归档。

模块化 Python 工程，覆盖：登录态持久化 → 列表分页遍历 → 详情容错解析 → 广告清洗 → 媒体归档 → SQLite 结构化入库 → 断点续爬 / 增量更新 → 进度与失败报告。

> **适用范围（请先读）**
>
> - 仅用于**你本人拥有账号**、且账号本身就有权查看的内容；
> - 仅用于个人学习与本地归档，**禁止商用、禁止二次分发**；
> - 遵守站点 `robots.txt` 与访问频率限制；本项目**不破解、不绕过付费墙/权限、不解决验证码、不入侵**；
> - 若站点的用户协议明确禁止自动化访问，请停止使用；
> - 采集行为带来的后果由使用者自行承担。

---

## 1. 先看效果：一条命令跑通全流程

不需要任何真实站点，工程自带一个本地演示站点（含登录、分页、广告、404、429、robots 禁止目录）：

```bash
pip install -r requirements.txt
python -m crawler demo
```

输出（节选）：

```
[1/4] 全量采集（第 4 页完成后模拟 Ctrl+C，验证断点）…
      已中断：完成 4 个列表页，断点已保存
[2/4] 断点续爬（--resume，应跳过已完成页）…
      本次完成 8 页，新增 42 条
[3/4] 增量采集（应连续 2 页无新增后自动停止）…
      本次完成 6 页，新增 0 条
[4/4] 校验数据库、归档与状态机…
  ✓ 阶段 1 确实被中断且保存了断点（done_pages=4）
  ✓ 续爬只处理剩余页面（pages_ok=8）
  ✓ 已爬 57（已爬=57）
  ✓ 失效 3（失效=3）
  ✓ 已跳过 3（robots）（已跳过=3）
  ✓ 媒体文件已落盘 228 个（downloaded=228）
  ✓ 软删除与恢复（删除后 1 / 恢复后 0）
  ...
 结果：16/16 项通过
```

演示数据落在 `data/demo/`，可以直接用 SQLite 客户端打开 `data/demo/crawler.db` 看字段与内容。

### 1.1 真实站点验证（Wikimedia Commons）

仓库附带一份现成的 Commons 配置，可直接复现「50 张自由许可图片」的完整采集：

```bash
python -m crawler -c config/commons.config.yaml -s config/commons.selectors.yaml \
  crawl --mode pages --category Domestic_cats --pages 1 --max-items 50
```

实测结果（2026-11-26）：

| 指标 | 结果 |
| --- | --- |
| 列表条目 | 74（分类页一页） |
| 详情成功 | 50 |
| 图片下载 | 50 个 / 7.17 MB（49 JPEG + 1 PNG，37KB~453KB） |
| 失败 / 风控 | 0 / 0 |
| 耗时 | 约 2 分钟（60 请求/分钟，2 并发） |

图片在 `data/commons/media/`，原始页面在 `data/commons/raw/`，可视化清单是 `data/commons/gallery.html`。
Commons 内容为自由许可，但署名要求各不相同，二次使用前请点开来源页确认。

> 为什么不用商业图库做测试：商业图库的图片是签约素材，批量下载（即使带水印）超出个人学习范围，也可能违反站点条款。robots.txt 允许抓页面，并不等于授权你复制图片。

---

## 2. 目录结构

```
member-crawler/
├── config/
│   ├── config.yaml               # 行为配置：延迟、并发、页码、Headers、账号来源
│   ├── selectors.yaml            # 站点选择器：换站只改这一份
│   ├── commons.config.yaml       # 真实站点验证：Wikimedia Commons
│   ├── commons.selectors.yaml
│   └── credentials.example.yaml  # 本地凭据样例（真实文件被 gitignore）
├── crawler/
│   ├── app.py                    # 组件装配
│   ├── cli.py                    # 命令行入口
│   ├── config.py                 # 配置加载 / 合并 / 校验
│   ├── logger.py                 # 控制台 + 轮转日志 + 单次运行日志 + JSONL 事件
│   ├── exceptions.py             # 异常体系（区分「单条失败」与「整体停止」）
│   ├── models.py                 # 数据模型与状态常量
│   ├── cleaner.py                # URL 规范化 / 文本清洗 / 时间解析 / MD5
│   ├── ratelimit.py              # 令牌桶 + 随机间隔 + 冷却闸门
│   ├── robots.py                 # robots.txt 策略与 Crawl-delay
│   ├── auth.py                   # Cookie 持久化、失效检测、自动重登、手工导入
│   ├── http_client.py            # 请求头模拟、重试、429/403 封禁识别、编码兜底
│   ├── parser.py                 # 列表 / 详情解析，广告与冗余节点过滤
│   ├── storage.py                # SQLite 建表、唯一索引、upsert、软删除
│   ├── archive.py                # 原始 HTML(gzip) 与媒体文件按分类归档
│   ├── checkpoint.py             # 断点状态（原子写入）
│   ├── scheduler.py              # 全量 / 增量 / 分类 / 页码 / 补爬 / 续爬
│   ├── reporter.py               # 进度输出与汇总报告
│   └── demo.py                   # 一键演示编排
├── demo/mock_site.py             # 本地演示站点（标准库实现）
├── docs/schema.sql               # 数据库表结构
├── tests/                        # 31 个单元 / 集成测试
├── requirements.txt
├── pytest.ini
└── LICENSE
```

---

## 3. 接入你自己的站点

### 3.1 安装

```bash
python -m venv .venv
# Windows: .venv\Scripts\activate
source .venv/bin/activate
pip install -r requirements.txt
python -m crawler init
```

要求 Python ≥ 3.10（使用 `X | None` 类型语法）。

### 3.2 改配置

1. `config/config.yaml` → `site.base_url` 改成目标站点；
2. `config/selectors.yaml` → 按目标站点 DOM 改选择器（`listing` / `detail` / `media`）；
3. `crawl.listing_path` 改成真实分页规则，必须同时含 `{slug}` 与 `{page}`，例如：
   - `/category/{slug}/page/{page}`
   - `/list/{slug}?page={page}`
4. `categories` 填真实分类 slug 与显示名。

### 3.3 配置账号（三选一）

```bash
# 方式 A：环境变量（推荐）
#   Windows PowerShell
$env:CRAWLER_USERNAME="your-account"; $env:CRAWLER_PASSWORD="your-password"
#   macOS / Linux
export CRAWLER_USERNAME="your-account"; export CRAWLER_PASSWORD="your-password"

# 方式 B：本地凭据文件（已被 .gitignore 忽略）
cp config/credentials.example.yaml config/credentials.local.yaml
# 编辑后填入账号密码

# 方式 C：扫码/短信登录后，从浏览器复制 Cookie 导入
python -m crawler auth import-cookie --cookie "sid=xxx; uid=123"
```

> 账号密码不会写进代码或仓库；日志里只打印 Cookie 的**名称**，不打印值。
> 遇到图形验证码 / 滑块，本项目不会去破解 —— 请用方式 C 手工导入登录后的 Cookie。

### 3.4 先小流量验证，再全量

```bash
python -m crawler auth check                       # 登录态是否有效
python -m crawler crawl --mode pages --category tech --pages 1
python -m crawler db stats                          # 看入库结果
```

确认字段、正文、附件都对了，再跑全量：

```bash
python -m crawler crawl --mode full
```

---

## 4. 调度模式

| 命令 | 说明 |
| --- | --- |
| `crawl --mode full` | 全量：遍历所有分类的所有页 |
| `crawl --mode incremental` | 增量：连续 N 页没有新 URL 就停（默认 2 页） |
| `crawl --mode category --category tech` | 只跑指定分类 |
| `crawl --mode pages --category tech --pages 3` | 只跑指定页；`--pages 1-5` 跑区间 |
| `crawl --mode keyword --keyword "猫" --pages 1-3` | **按关键词搜索采集** |
| `crawl --mode retry --limit 200` | 补爬：重试所有「待补爬」记录 |
| `crawl --mode full --resume` | 从断点继续（上次被 Ctrl+C / 断网 / 封禁打断） |
| `crawl --mode full --refresh` | 已爬过的也重新抓（内容更新时用） |
| `crawl ... --max-items 50` | 本次最多处理 50 条详情，适合小流量试跑 |

常用覆盖参数：`--concurrency 1`、`--delay-min 2 --delay-max 4`、`--max-pages 20`、`--max-items 50`、`--no-media`。

### 关键词爬取

在 `config.yaml` 里配好搜索页模板，就能按关键词采集：

```yaml
crawl:
  keyword_path: "/search?q={keyword}&page={page}"   # 用 {offset} 分页的站点改成 offset={offset}
  page_size: 20                                     # 用 {offset} 时必填（每页条数）
```

```bash
python -m crawler crawl --mode keyword --keyword "猫" --pages 1-3
python -m crawler crawl --mode keyword --keyword "猫" --max-items 50
```

- `{keyword}` 会自动 URL 编码，中文、空格都安全；
- 支持 `{page}`（页码）和 `{offset}`（偏移量）两种分页方式；
- 搜索结果页结构与分类页不同时，在 `selectors.yaml` 里加一个 `search:` 块（字段与 `listing` 相同），不写则自动复用 `listing`；
- 断点续爬同样适用，检查点按 `kw:<关键词>` 区分；
- **搜索页常是 robots.txt 的重点限制对象**：程序会先校验，被禁止时直接跳过并记日志，不会硬闯（已有对应测试）。

本地演示站带 `/search` 接口，测试已覆盖「2 页 / 10 条 / 其中 1 条 404」的完整链路：

```bash
python -m pytest tests/test_integration.py -k keyword -q
```

### 断点续爬怎么工作

- 每翻完一页就把 `(分类, 页码)` 写入 `data/state/checkpoint.json`，`os.replace` 原子落盘；
- 列表页解析出的详情 URL 会进入 `pending_details` 队列，成功后才移除；
- 进程被强杀时不会执行收尾，`finished` 保持 `false`，下次 `--resume` 会：
  1. 先补完 `pending_details`；
  2. 跳过已完成的页；
  3. 从中断处继续。
- 正常跑完的任务会把 `finished` 置为 `true`，`--resume` 会当作新任务开始，避免误跳过。

### 增量更新怎么工作

- 每条 URL 入列表即写库，靠 `url` 唯一索引去重；
- 增量模式下，若连续 `incremental_overlap_pages` 页的新增数为 0，认为已经追上历史数据，停止该分类；
- 已爬/已失效/已跳过的条目不会重复抓详情，只有 `--refresh` 才会强制重抓。

---

## 5. 字段与状态

统一字段（`resources` 表）：

| 字段 | 说明 |
| --- | --- |
| `resource_id` | **MD5(规范化 URL)**，32 位十六进制 |
| `url` | 规范化 URL（去 fragment、去跟踪参数、query 排序） |
| `title` / `summary` / `author` | 标题 / 简介 / 作者 |
| `category` / `tags` | 分类名 / 标签（JSON 数组） |
| `published_at` | 归一后的 ISO 时间 `YYYY-MM-DDTHH:MM:SS` |
| `content_text` / `content_html` | 清洗后正文 / 去广告后的 HTML 片段 |
| `media_count` | 媒体数量，明细在 `media` 表 |
| `status` | 见下方状态机 |
| `http_status` / `error` | 最后一次请求状态码 / 错误摘要 |
| `raw_path` | 原始 HTML(gzip) 相对路径 |
| `content_hash` | 正文 + 标题的哈希，用于判断「内容未变」 |
| `crawl_count` | 被成功抓取的次数 |
| `first_seen_at` / `last_seen_at` / `crawled_at` / `updated_at` | 时间戳 |
| `deleted_at` | 软删除标记，非空即视为已删除，可 restore |

状态机：

```
列表页发现 ──► 待补爬
                 ├── 详情解析成功 ──► 已爬
                 ├── HTTP 404/410 ──► 失效
                 └── robots 禁止  ──► 已跳过

已爬 ──复查发现 404──► 失效
任意状态 ──db soft-delete──► deleted_at 非空（数据保留，可 db restore）
```

媒体类型：`image` / `video` / `file` / `embed`。
`storage.download_kinds` 默认只下载 `image` 和 `file`，视频只记录地址，避免磁盘被撑爆。

---

## 6. 数据库表结构

完整 SQL 见 [`docs/schema.sql`](docs/schema.sql)（由 `crawler/storage.py::SCHEMA` 生成）。

| 表 | 作用 |
| --- | --- |
| `resources` | 资源主表；`url` 与 `resource_id` 双唯一索引 |
| `media` | 媒体明细；`(resource_id, url)` 唯一，保留本地路径与大小 |
| `crawl_runs` | 每次任务的模式、目标、统计、状态 |
| `failures` | 失败链接明细（阶段、状态码、重试次数），供 `db failures` 查看 |
| `meta` | 键值元信息 |

关键索引：

```sql
CREATE UNIQUE INDEX ux_resources_url ON resources(url);
CREATE UNIQUE INDEX ux_resources_rid ON resources(resource_id);
CREATE INDEX ix_resources_category ON resources(category);
CREATE INDEX ix_resources_status   ON resources(status);
```

写入策略：

- 列表页 → `upsert_listings()` **批量**写入「待补爬」占位，只补空字段，不覆盖已抓内容；
- 详情页 → `upsert_detail()` **单条**写入并升级状态，同时按 `content_hash` 判断是否真的变化；
- 媒体 → `(resource_id, url)` 幂等 upsert，已下载的 `local_path` 会保留；
- 所有写操作走同一条连接 + 线程锁，避免 SQLite `database is locked`。

---

## 7. 本地归档布局

```
data/
├── crawler.db                          # SQLite
├── raw/<分类>/<resource_id>.html.gz    # 原始页面（gzip，含来源 URL 与归档时间注释）
├── media/<分类>/<resource_id>/<短哈希>.<ext>
└── state/
    ├── checkpoint.json                 # 断点
    └── cookies.json                    # 登录 Cookie（POSIX 下 0600）
logs/
├── crawler.log                         # 轮转日志
├── run-<时间戳>.log                    # 单次运行日志
├── events-<时间戳>.jsonl               # 机器可读事件流（http/page/ban/run_end）
├── report-<run_id>.md                  # 汇总报告
└── failures-<run_id>.csv               # 失败链接清单
```

归档保留原始 HTML 的意义：站点改版或页面下线后，可以拿原始页面重新跑解析。

---

## 8. 稳定性与合规设计

### 三层限流

1. `rate_limit.requests_per_minute`：全局令牌桶，**跨线程共享**，并发再高也不会超过这个速率；
2. `delay_min` / `delay_max`：每次请求前的随机间隔（`jitter`），避免固定节奏特征；
3. `robots.txt` 的 `Crawl-delay` 会自动抬高最小间隔。

### 重试与退避

- 网络异常、5xx：指数退避重试（`backoff_base` / `backoff_max`）；
- 429：优先遵循 `Retry-After`；
- 404/410/451：不重试，直接标记「失效」。

### 封禁识别与安全停止

- 403 / 429 且命中 `ban.keywords`（如「访问过于频繁」「人机验证」「captcha」）→ 判定风控；
- 命中后全局冷却 `ban.cooldown_seconds`，冷却闸门对所有线程生效；
- 连续命中 `ban.max_consecutive` 次 → 抛 `BanDetected(fatal=True)`，**保存断点后整体停止**，不会继续硬撞。

### 登录态

- Cookie 持久化到 `data/state/cookies.json`，启动时优先复用；
- `auth.check_path` + `check_marker` / `logged_out_marker` 判断是否失效；
- 每 `recheck_every_requests` 次请求巡检一次；
- 失效后自动重登一次（`auto_relogin`），仍失败则抛 `SessionExpired` 安全停止，退出码 2。

### 单条失败不影响整体

- 详情页的抓取、归档、解析、入库**四步全部独立 try**；
- 失败写入 `failures` 表并把资源留在「待补爬」，下次 `--mode retry` 可补；
- 列表页失败累计到 `max_consecutive_page_failures` 才放弃该分类，其它分类继续。

### robots.txt

- 每个 URL 请求前都会校验；
- 被禁止的 URL 记为「已跳过」，不会静默忽略；
- `robots.txt` 取不到时由 `robots_on_error` 决定放行（`allow`）还是拒绝（`deny`）。

---

## 9. 配置速查

| 配置项 | 作用 | 建议 |
| --- | --- | --- |
| `site.base_url` | 站点根地址 | 必须含协议 |
| `site.respect_robots` | 是否遵守 robots | 保持 `true` |
| `crawl.listing_path` | 分页模板 | 必须含 `{slug}` `{page}` |
| `crawl.keyword_path` | 关键词搜索页模板 | 必须含 `{keyword}` + `{page}`/`{offset}` |
| `crawl.page_size` | 搜索页每页条数 | 用 `{offset}` 时必填 |
| `crawl.max_pages` | 单分类页数上限 | 防止分页死循环 |
| `crawl.max_items` | 本次详情处理上限 | 0 不限；试跑填 50 |
| `crawl.incremental_overlap_pages` | 增量判定页数 | 2~3 |
| `http.delay_min/max` | 请求间隔 | 1~3 秒起步 |
| `http.rate_limit.requests_per_minute` | 全局速率 | 20~40 |
| `http.concurrency` | 详情并发 | 1~3，别贪多 |
| `http.max_retries` | 重试次数 | 3 |
| `http.ban.cooldown_seconds` | 风控冷却 | 60 起 |
| `auth.recheck_every_requests` | 登录态巡检间隔 | 100~200 |
| `storage.download_media` | 是否下载媒体 | 按磁盘决定 |
| `logging.level` | 日志级别 | 日常 `INFO`，排障 `DEBUG` |

---

## 10. 日志与排查

```bash
# 看某次运行的失败链接
python -m crawler db failures --limit 50

# 看还有多少待补爬
python -m crawler db pending --limit 20

# 导出结构化数据
python -m crawler db export --format csv  --out data/export.csv
python -m crawler db export --format jsonl --include-html --out data/export.jsonl

# 软删除与恢复
python -m crawler db soft-delete --url https://example.com/res/1
python -m crawler db soft-delete --status 失效
python -m crawler db restore --url https://example.com/res/1
```

事件流 `logs/events-*.jsonl` 一行一个事件，适合事后统计：

```json
{"ts":"2026-11-26T22:10:01+08:00","event":"http","url":"...","status":200,"bytes":8123}
{"ts":"2026-11-26T22:10:02+08:00","event":"page","category":"tech","page":1,"items":5,"new":5,"ok":5,"invalid":0,"skipped":1,"failed":0}
```

---

## 11. 常见问题

**登录失败 / 一直提示未登录**
- 检查 `auth.username_field` / `password_field` 是否与表单 `name` 一致；
- 有 CSRF 的站点要配 `csrf_field` + `csrf_regex`；
- 有验证码就不要尝试自动登录，改用 `auth import-cookie`。

**频繁 429 / 403**
- 把 `requests_per_minute` 降到 20 以下、`concurrency` 降到 1、`delay_min` 提到 2 秒以上；
- 确认没有多个任务同时跑同一站点；
- 若已触发 `max_consecutive`，任务会安全停止，等冷却后 `--resume` 继续。

**分页抓不全 / 抓多了**
- 先确认 `listing.next_page` 选择器是否正确；没有下一页选择器时，程序靠「空列表 / 重复页 / 404 / max_pages」判断结束；
- 分页 URL 不是数字递增的站点，把 `listing_path` 换成实际规则；
- 若站点对超出范围的页返回第一页内容，程序会通过「页面签名重复」自动停止，不会无限循环。

**正文为空 / 抓到了导航栏**
- 调整 `detail.content`，选一个真正包住正文的容器；
- 把站点特有的广告 class 加进 `detail.remove`；
- `detail.ad_keywords` 会按行过滤，注意不要把正常内容词写进去。

**中文乱码**
- 把 `site.encoding` 改成 `gbk` 或 `gb18030`；程序也会先看响应头与 `<meta charset>`。

**Windows 控制台中文乱码**
- `chcp 65001` 后再运行，或用 Windows Terminal。

---

## 12. 测试

```bash
pip install -r requirements-dev.txt
python -m pytest
```

覆盖：URL 规范化、时间解析、广告过滤、字段兜底、媒体抽取、唯一索引、状态流转、软删除、断点读写、令牌桶、robots、全量/增量/单页/断点续爬集成测试。

---

## 13. 需求对照

| 需求 | 实现位置 |
| --- | --- |
| 登录态持久化与失效检测 | `auth.py` |
| 请求头与延迟模拟、限流、重试、封禁识别 | `http_client.py`、`ratelimit.py` |
| 列表分页自适应遍历与 URL 去重 | `scheduler.py`、`parser.py`、`cleaner.py` |
| 详情页容错解析、过滤广告与冗余节点 | `parser.py` |
| 数据清洗、统一字段、MD5 资源 ID、状态机 | `cleaner.py`、`models.py` |
| 建表、URL 唯一索引、分类归档、批量/单条写入、软删除 | `storage.py`、`archive.py` |
| 全量 / 增量 / 指定分类页码、进度、失败汇总 | `scheduler.py`、`reporter.py` |
| 网络 / 404 / 429 / 解析异常捕获且不中断 | `exceptions.py`、`scheduler.py` |
| 日志可追溯 | `logger.py`、`logs/events-*.jsonl` |
| 断点续爬与增量更新 | `checkpoint.py`、`scheduler.py` |

---

## 14. 免责声明

本项目是通用的采集工程实践，不针对任何特定站点，也不包含任何绕过权限、破解、反反爬对抗的实现。

使用者必须自行确保：拥有合法账号与访问权限、遵守目标站点的 `robots.txt` 与服务条款、控制访问频率、不传播抓取到的受版权保护内容。因不当使用产生的一切后果由使用者承担。
