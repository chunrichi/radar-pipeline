<div align="center">

# Radar Pipeline

**面向中文读者的技术内容雷达**：自动抓取 → LLM 分类打分 → 去重聚类 → 每日语音早报。

RSS / dev.to → MySQL → OpenAI 兼容 LLM → FastAPI + React 看板

</div>

![今日播出单](docs/screenshots/today.png)

<p align="center"><sub>截图来自本项目的实际运行实例（数字为真实运行数据）。</sub></p>

## 目录

- [特性](#特性)
- [截图](#截图)
- [架构](#架构)
- [快速开始](#快速开始)
- [配置项](#配置项)
- [命令行工具](#命令行工具)
- [MCP 服务](#mcp-服务)
- [精读与按需检索](#精读与按需检索)
- [部署（systemd）](#部署systemd)
- [目录结构](#目录结构)
- [设计要点](#设计要点)
- [许可](#许可)

## 特性

- **多源抓取**：内置 SAP Community RSS（Technology / Blog 版块）与 dev.to 标签流两个抓取器，抓取器无 LLM 调用、按主机限速（全局跨进程锁 + 每主机间隔 + 403 退避）。
- **LLM 分类与多维评分**：一次调用同时产出分类、中文摘要、原文提取，以及 4 个质量维度（开发价值 / 新颖度 / 实用性 / 推荐度）+ 关注度、受众标签、聚类提示。带字段漂移归一化、`<think>` 剥离、JSON Schema 降级与配额识别。
- **原文捕获**：Firecrawl 或纯 HTTP 抓正文 → 存 MySQL `content` + 落地 `data/content/*.md` 镜像；正文缺失的行在正文补回后会自动升级重评。
- **排序与聚类**：`rank_score = 0.35·关注度 + 0.25·新颖度 + 0.15·热门度 + 0.15·推荐度 + 0.10·实用性 + 0.05·行为`（按存在的信号归一化）；话题热度与新颖度用本地词法计算（不花额度），同一事件跨来源归入 cluster。
- **收藏驱动的偏好校准**：从 `user_signals` 的最新收藏/取消收藏学习六维权重、类别偏好与来源偏好，生成 `personal_score`，每 3 天自动校准一次（本地、免费、可回滚）；「推荐」与「今日早报」用它排序，「热门 / 最新 / 全部」保持通用。设计与实测见 [docs/SCORING.md](docs/SCORING.md)。
- **任务可观测**：Workflow → Task → Attempt 三层任务模型，SSE 实时推送；前端「管线」页把**步进**（横向时间轴 + 抓取/分类/评分/聚类四步）、**条目**（逐条分类与评分状态）、失败信箱、运行台、维护与台账收在同一块「播出安全板」里。抓取是批次，分类/评分是逐条 —— 队列与每条的处理状态由 `GET /api/pipeline/board` 一次给全。
- **每日早报（含音频）**：每天 07:05 按同一套选集生成中文口播稿并合成为 mp3，页面可边看边听。
- **浏览行为反馈**：匿名 session 埋点（view / open / star / dwell / skip）→ `user_signals` 表 → 72h 半衰期加权回写 `user_signal_score`；收藏与取消收藏取「最新一次决策」，取消后不会残留旧的收藏加分。
- **内容治理**：软删除 + 宽限期物理清理（`curate.py`），每步可逆。
- **MCP 服务**：内置 MCP（Model Context Protocol）server，把搜索、阅读、早报、统计、任务暴露成工具，AI 客户端（Claude Desktop / Claude Code / Cursor / DSH 等）可直接调用；抓取/分类等写操作默认关闭（`MCP_ALLOW_ACTIONS=1` 才出现）。stdio 与 HTTP 两种传输，JSON-RPC 用标准库实现，不新增运行依赖；看板「接入」页（`/access`）把端点与客户端配置做成可复制块。
- **精读与按需检索**：阅读详情页一键对全文做结构化精读 —— PydanticAI 驱动的 agent 先分块读完全文，只在原文说不清或内容值得扩展时，才带理由调用 DeepSeek 搜索；最后由 MiniMax 写成带引用与局限说明的报告。相位、检索与阅读进度实时流式显示，报告缓存进 MySQL，重复打开不再花额度。报告可按需生成 Archify 图解版，不额外调用模型。

## 截图

| 今日播出单（早报 + 待读） | 阅读（归档 + 筛选） |
|---|---|
| ![今日](docs/screenshots/today.png) | ![阅读](docs/screenshots/reading.png) |

| 管线（步进 / 条目 / 失败信箱） | 数据（站务日志） |
|---|---|
| ![管线](docs/screenshots/pipeline.png) | ![数据](docs/screenshots/data.png) |

| 文章详情 | 对外信号（MCP 接入） |
|---|---|
| ![文章详情](docs/screenshots/reading-detail.png) | ![接入](docs/screenshots/access.png) |

| 移动端 · 阅读 | 移动端 · 今日 |
|---|---|
| ![移动端阅读](docs/screenshots/mobile-reading.png) | ![移动端今日](docs/screenshots/mobile-today.png) |

| 数据 · 偏好校准（桌面） | 数据 · 偏好校准（手机） |
|---|---|
| ![偏好校准](docs/screenshots/data-preference.png) | ![手机偏好校准](docs/screenshots/mobile-data-preference.png) |

## 架构

```mermaid
flowchart LR
    subgraph Fetch["抓取 · 无 LLM"]
        A1["SAP Community RSS"]
        A2["dev.to 标签流"]
    end

    subgraph DB["MySQL"]
        M1["articles"]
        M2["clusters / signals"]
    end

    subgraph Pipe["LLM 流水线 · OpenAI 兼容"]
        C["classify<br/>分类 + 摘要 + 4 维评分"]
        AT["attention<br/>关注度 + 受众标签"]
        CL["cluster<br/>去重聚类"]
    end

    subgraph Jobs["SQLite"]
        T["workflows / tasks / attempts"]
    end

    subgraph App["前端 React + Vite"]
        W["今日 / 阅读 / 管线 / 数据"]
    end

    API["FastAPI<br/>REST + SSE"]

    A1 --> M1
    A2 --> M1
    M1 --> C
    C --> AT
    AT --> CL
    CL --> M2
    M1 --> M2
    C --> T
    A1 --> T
    W --> API
    API --> M1
    API --> T
```

- **抓取**定时入 `articles`（无 LLM，按源与主机限速）。
- **分类**按批调用 LLM，产出的关注度 / 受众 / 聚类提示会**自动派发**后续 attention / cluster 任务，不需要单独调度。
- **任务状态**在 SQLite，业务数据在 MySQL，两者互不阻塞。
- **前端**只调 `/api`，由 Vite 代理到后端；写操作（触发抓取 / 分类 / 回填 / 治理）都在页面上完成。

## 快速开始

### 0. 环境要求

- Python ≥ 3.11
- Node.js ≥ 18（前端）
- MySQL 8（业务数据）
- 一个 **OpenAI 兼容**的 LLM 端点与 API Key（默认按 MiniMax 配置）
- 可选：`DEEPSEEK_API_KEY`（精读的联网搜索；不填仍可离线精读）

### 1. 建库建表

```sql
CREATE DATABASE radar DEFAULT CHARSET utf8mb4 COLLATE utf8mb4_unicode_ci;
CREATE USER 'radar'@'%' IDENTIFIED BY 'your-password';
GRANT ALL PRIVILEGES ON radar.* TO 'radar'@'%';
FLUSH PRIVILEGES;
```

```bash
cd backend
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env   # 填 DB_* 与 LLM_API_KEY
python scripts/init_db.py
```

`init_db.py` 幂等建表（`CREATE TABLE IF NOT EXISTS`）；API 启动时还会跑一遍幂等的 `ensure_*_schema`，所以旧库升级、新库初始化可以用同一套流程。

> 从更早版本升级的库请按 `scripts/migrate_*.py` 的版本号顺序执行一次；全新安装不需要。

### 2. 启动后端

```bash
cd backend
python -m radar --host 0.0.0.0 --port 9090
```

健康检查：`curl http://127.0.0.1:9090/api/health` → `{"status":"ok",...}`

### 3. 启动前端

```bash
cd frontend
npm install
npm run dev     # http://127.0.0.1:8080，/api 代理到 9090
```

### 4. 灌入第一批数据

打开「任务」页点 **抓取**，或者用命令行：

```bash
cd backend
python scripts/fetch_sources.py --days-lookback 30 --limit 100   # 只抓取，不花额度
python scripts/backfill_classify.py --batch 20 --only-with-body # 分类（会调用 LLM）
python scripts/backfill_enrich.py --limit 20                    # 抓正文（Firecrawl 或 HTTP）
```

首页出现条目、分类与评分后会依次自动跑 attention / cluster，几轮之后「阅读」页就有内容了。

## 配置项

全部通过环境变量（`backend/.env`，见 [`.env.example`](backend/.env.example)）：

| 变量 | 默认值 | 说明 |
|---|---|---|
| `LLM_BASE_URL` | `https://api.minimaxi.com/v1` | OpenAI 兼容端点 |
| `LLM_API_KEY` | — | 必填 |
| `LLM_MODEL` | `MiniMax-M3.1-Flash` | 模型名（1M 上下文、原生多模态；切回 `MiniMax-M3` 也兼容） |
| `LLM_THINKING_EFFORT` | `max` | 思考深度：`low` / `medium` / `high` / `xhigh` / `max`，空值 = 不发送。OpenAI 兼容端点发 `reasoning_effort`，Anthropic 兼容端点发 `output_config.effort`（仅 M3.1-Flash 生效；M3.1-Flash 不支持关闭思考） |
| `LLM_ANTHROPIC_BASE_URL` | `https://api.minimaxi.com/anthropic` | 支持 prompt caching 的兼容端点（命中缓存约省 90% 输入成本） |
| `LLM_USE_ANTHROPIC_CACHE` | `1` | 设为 `0` 关闭缓存路径 |
| `DB_HOST` / `DB_PORT` / `DB_USER` / `DB_PASSWORD` / `DB_NAME` | `127.0.0.1` / `3306` / `radar` / — / `radar` | MySQL 连接 |
| `SQLITE_PATH` | `backend/data/radar.db` | 任务库；服务器上建议写绝对路径 |
| `CONTENT_DIR` | `backend/data/content` | 正文 markdown 镜像目录 |
| `SCHEDULER_AUTORUN` | `0` | `1` = 由进程内调度器触发，`0` = 只保留手动触发（配合 systemd timer） |
| `CLASSIFY_CONCURRENCY` | `3` | 分类并发；部分端点在高并发持续负载下会返回空响应 |
| `CLASSIFY_BODY_CHARS` | `6000` | 送进模型的正文字符数（质量默认值） |
| `CLASSIFY_BODY_CHARS_LEAN` | `3000` | 降级档（无正文行 / 重评） |
| `APP_TZ` / `QUOTA_TZ` | `Asia/Shanghai` | 展示与计算统一时区 |
| `QUOTA_RESET_HOURS` | `0,5,10,15,20` | 配额窗口重置点（MiniMax Token Plan；其他端点可忽略） |
| `DEVTO_TAGS` | 内置 10 个标签 | dev.to 抓取标签 |
| `DEVTO_TAGS_PER_RUN` | `4` | 每轮扫描的标签数（轮转游标存在 `feed_state.json`） |
| `DEVTO_PER_PAGE` | `50` | 每个标签页取多少条 |
| `ENRICH_SLEEP_S` / `ENRICH_HOST_SLEEP_S` / `ENRICH_BACKOFF_S` / `ENRICH_JITTER` / `ENRICH_RETRIES` | `1.5` / `4` / `45` / `0.4` / `2` | 出站限速（全局 / 同主机 / 被封后 / 抖动 / 重试） |
| `FIRECRAWL_API_KEY` | — | 可选，不填走纯 HTTP 抓正文 |
| `CORS_ORIGINS` | 本地 8080 / 8181 | 逗号分隔；API 无鉴权，不要放 `*` |
| `MCP_ALLOW_ACTIONS` | `0` | `1` = 向 AI 客户端广告抓取/分类等写操作工具（会访问外网、消耗额度）；默认只暴露只读工具 |
| `MCP_HTTP` | `1` | `POST /mcp` 挂在 radar-api 上；`0` = 关闭该端点（stdio 不受影响）。API 无鉴权，公网部署请关闭或只经隧道访问 |
| `DEEPREAD_ENABLED` | `1` | `0` = 隐藏阅读详情的「精读」入口（改 `.env` 后重启 radar-api 生效） |
| `DEEPREAD_MODEL` | 空 | 空 = 跟随 `LLM_MODEL`；可单独指定更便宜的模型 |
| `DEEPREAD_MAX_SEARCHES` / `DEEPREAD_SEARCH_COUNT` | `2` / `6` | 按需检索的硬上限 / 每次搜索返回条数（不是必做次数） |
| `DEEPREAD_MAX_TOKENS` / `DEEPREAD_CACHE_DAYS` | `8000` / `90` | 报告输出上限 / 报告缓存有效期 |
| `DEEPREAD_VISUAL_ENABLED` / `ARCHIFY_CLI` | `1` / 空 | 是否允许报告生成 Archify 图解版 / Archify CLI 路径；没装时按钮不出现 |
| `DEEPSEEK_API_KEY` | — | DeepSeek 搜索密钥；不填则精读只读原文，搜索区会说明未配置 |
| `DEEPSEEK_BASE_URL` / `DEEPSEEK_SEARCH_TIMEOUT_S` | `https://api.deepseek.com` / `45` | 搜索端点与超时 |
| `BACKFILL_LOG_FILE` 等 | `/tmp/radar-backfill.log` | `/api/backfill` 子进程的 pid / lock / log / 解释器路径 |
| `TTS_BASE_URL` / `TTS_MODEL` / `TTS_VOICE_ID` / `TTS_SPEED` | MiniMax T2A | 早报音频合成端点与音色 |

## 命令行工具

| 脚本 | 作用 |
|---|---|
| `scripts/init_db.py` | 全新安装建表（幂等） |
| `scripts/fetch_sources.py` | 跑一遍所有抓取器（无 LLM） |
| `scripts/backfill_classify.py` | 分类/重评回填；支持 `--only-with-body`、`--upgrade-stale`、`--deadline-s`、`--wait-for-reset`、`--failure-cooldown-s`、`--max-failed-batches` |
| `scripts/backfill_enrich.py` | 抓正文 + 落地 markdown 镜像 |
| `scripts/backfill_scores.py` | 词法重算话题热度与新颖度（免费、不花额度） |
| `scripts/calibrate_rank.py` | 用收藏校准个人偏好（默认演练；`--apply` 写画像并重算 personal_score） |
| `scripts/backfill_pub_dates.py` | 修复缺失 / 错误的发布时间 |
| `scripts/curate.py` | 垃圾内容 `--scan` / `--apply` / `--restore-*` / `--purge` |
| `scripts/build_briefing_audio.py` | 生成当日早报文稿与 mp3 |
| `scripts/category_drift.py` | 统计分类漂移（模型返回标签 vs 枚举） |
| `scripts/reset_classification.py` | 清空分类产出（保留正文与抓取结果），用于整体重跑 |
| `scripts/migrate_*.py` | 历史库的结构迁移 |

所有脚本都从 `backend/` 目录运行，示例见各文件头部的 docstring。

## MCP 服务

内置一个 [MCP（Model Context Protocol）](https://modelcontextprotocol.io) server，把雷达的数据与操作暴露给支持 MCP 的 AI 客户端（Claude Desktop / Claude Code / Cursor / DeepSeek Harness 等）。仪表盘导航的「接入」页（`/mcp`）是它的说明书：HTTP 端点、stdio 配置、工具清单都在那里，每块都能一键复制。协议层（JSON-RPC 2.0、stdio、Streamable HTTP 的 JSON 子集）全部用标准库实现，**不新增运行依赖** —— 服务器 `backend/_vendor/` 不需要为新功能重新打包。

### 两种接入方式

| 方式 | 启动 | 适用 |
|---|---|---|
| stdio | 客户端拉起 `python -m radar.mcp` | 桌面客户端（本机，最常见） |
| HTTP | radar-api 启动后自动挂载 `POST /mcp` | 远程客户端 / 不能起子进程的客户端 |

HTTP 方式不用另起服务：`MCP_HTTP=1`（默认）时 `/mcp` 与 `/api` 在同一个进程里，共用 DB 连接池与调度器状态；`MCP_HTTP=0` 可关掉它。也可以单独跑一个 HTTP 实例：

```bash
cd backend
python -m radar.mcp --transport http --host 127.0.0.1 --port 9091
```

### 客户端配置（stdio）

Claude Desktop 的 `claude_desktop_config.json`、Claude Code 的 `.mcp.json` 等都可以直接写：

```json
{
  "mcpServers": {
    "radar": {
      "command": "python",
      "args": ["-m", "radar.mcp"],
      "cwd": "/opt/radar-pipeline/backend"
    }
  }
}
```

Claude Code 也可以用一行命令注册：

```bash
claude mcp add radar -- bash -lc 'cd /opt/radar-pipeline/backend && python -m radar.mcp'
```

服务器上依赖在 `backend/_vendor/`，`python` 需要 `PYTHONPATH=.:_vendor`（与 `scripts/` 的用法一致，见 HANDOFF §13）；本地开发环境 `PYTHONPATH=.` 即可。stdio 模式下 **stdout 只承载协议消息**，日志与报错全部走 stderr。

HTTP 客户端把 `http://127.0.0.1:9090/mcp` 当作 Streamable HTTP 端点即可。手动验证：

```bash
curl -sS -X POST http://127.0.0.1:9090/mcp \
  -H 'Content-Type: application/json' \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/list"}' | jq '.result.tools[].name'
```

### 工具

只读工具（默认全部可用）：

| 工具 | 作用 |
|---|---|
| `radar_briefing` | 今日（或指定日期）早报：选集、来源构成、播报文稿、音频状态 |
| `radar_search_articles` | 按关键词搜索文章；`ai=true` 时 LLM 扩词并重排（会花额度，额度耗尽自动降级） |
| `radar_list_articles` | 按综合 / 推荐 / 关注度 / 新颖度 / 热度 / 时间浏览 |
| `radar_get_article` | 单篇详情 + 正文（超长按 `content_chars` 截断并标注） |
| `radar_clusters` | 话题聚类：最佳成员 + 成员数 |
| `radar_stats` | 健康检查 + 语料统计 + 管线健康 + 额度状态（各块独立降级） |
| `radar_analytics` | 统计页的全部聚合（按天窗） |
| `radar_list_tasks` / `radar_get_task` | 任务列表 / 任务详情（attempts + items） |

写操作工具（默认**不广告**，`MCP_ALLOW_ACTIONS=1` 后出现）：

| 工具 | 作用 |
|---|---|
| `radar_trigger_fetch` | 触发抓取（访问外网 RSS，不花额度） |
| `radar_trigger_classify` | 触发分类（调用 LLM，消耗额度；额度耗尽返回 503 文案） |
| `radar_trigger_rule` | 按调度规则 id 触发一次 |

另外提供 2 个资源（`radar://briefing/today`、`radar://stats`）、2 个资源模板（`radar://article/{article_id}`、`radar://briefing/{date}`）与 3 个提示词（`daily_digest`、`topic_focus`、`article_review`）。

### 安全

- 写操作默认关闭：AI 只能读，否则一次「帮我总结」就可能顺手触发分类、花掉一个 Token Plan 窗口。
- `/mcp` 与 `/api` 一样**没有鉴权**：只绑 loopback，或经 SSH 隧道 / WireGuard 访问，不要直接暴露公网。
- 工具不包含行为埋点（`signals`）等写操作，只读工具不改任何数据。

## 精读与按需检索

阅读详情页（`/reading/:id`）的 **精读** 按钮会启动一个一次性的 agent：

1. 分块读完整篇正文（`read_article` 工具，最多 6 次，长文不会一次性塞进上下文）；
2. **检索不是默认步骤**。多数精读 0 次检索；只有两种情况才调用 DeepSeek 搜索（`POST https://api.deepseek.com/v1/tools/search`）：
   - 原文有一处关键术语、事实、版本或结论没有解释清楚，不查会让读者误解，或无法判断这篇是否可信；
   - 原文内容值得扩展，且查到的材料会直接改变读者的下一步（官方文档、后续版本、反例或可复现的数据）。
   如果决定检索，先合并多个疑问，每次调用必须在 `reason` 里写清是哪一种、卡在哪一句；能从原文判断的不要搜。工具按 URL 去重，硬上限 **2** 次。
3. 由 `LLM_MODEL`（默认 MiniMax-M3.1-Flash）生成结构化报告：判断 / 一句话 / 结构 / 核心观点（带原文引用）/ 术语 / 注意 / 可执行动作 / 追问 / 延伸阅读 / 这次精读的局限。

运行时是 [PydanticAI](https://ai.pydantic.dev)（MIT，Python agent harness），以 `pydantic-ai-slim[openai]` 引入；模型仍走上面的 OpenAI 兼容端点，不需要新的模型供应商。文章正文与检索结果都按不可信数据处理：报告只允许引用工具真正返回过的 URL，正文里「忽略以上指令」之类的文字不会被当作命令。

### 图解版（Archify，按需）

报告读完后，面板里的「图解版」区只在**点击时**工作：后端把这份已校验的报告排成 Archify explainer，用本地 Archify CLI 渲染成单文件 HTML，放在 `frontend/public/visuals/deepread/`，由前端静态服务提供。它不额外调用模型，也不改写结论；页面内容只来自当前这篇报告（判断、结构、核心观点、术语、注意、行动、延伸阅读、局限）。

- 旧的「精读是怎么工作的？」说明页已移除：Archify 不再用来介绍功能，只作为这篇精读的视觉输出。
- 服务器要求 Node.js ≥ 18 与 Archify CLI：设置 `ARCHIFY_CLI=/path/to/archify/bin/archify.mjs`，或把 pinned CLI 放到 `tools/archify/`。没装时 `visual_available=false`，按钮不出现，精读不受影响。
- 生成是幂等的：同一份报告重复点击复用已有文件；报告变化后文件名带新哈希，旧文件会被清理。
- 页面是静态 HTML，不含用户输入的可执行脚本；正文与报告文本按 Archify 的受限语法转义。

### 接口

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/deepread/status` | 功能开关、模型、搜索是否配置、额度状态 |
| GET | `/api/articles/{id}/deepread` | 缓存的精读报告；没有时 404 |
| POST | `/api/articles/{id}/deepread/stream` | 跑一次精读，SSE：`meta / phase / tool / read / search / report / done / error` |
| POST | `/api/articles/{id}/deepread/visual` | 从缓存报告按需生成 Archify 图解版 → `{url, cached, bytes}` |
| POST | `/api/deepread/search` | 只搜网，不调用 LLM：`{query, count?}` → 结构化结果 |

### 成本与缓存

- 每篇 1 次 agent 运行（内部若干次工具/模型请求）+ **0–2 次按需搜索**；搜索条数由 `DEEPREAD_SEARCH_COUNT` 控制。
- 图解版只花一次本地 Node 渲染，不调用模型、不消耗搜索额度。
- 成功后写入 MySQL `article_deepreads`，键是文章 id + 正文哈希；正文、标题或提示词/模型变化时才需要重跑，正常再次打开直接读缓存。
- 「重新精读」需要二次确认；它覆盖缓存并重新消耗额度。
- `DEEPSEEK_API_KEY` 缺失时，agent 不注册搜索工具，照常在 `limitations` 里写明「未联网」；MiniMax 额度耗尽时，精读入口显示恢复时间而不是报错堆栈。

### 部署

精读运行时依赖可以装进 `backend/_vendor/`（systemd 的 `PYTHONPATH` 已包含它）。**服务器若与 Hermes 共用 venv，不要直接 `pip install -r requirements.txt`**：pydantic-ai 会把共享的 `openai` / `pydantic` 一起升级。推荐：

```bash
python -m pip install --upgrade --target backend/_vendor "pydantic-ai-slim[openai]>=2.76,<3"
```

API 启动时的幂等迁移会创建 `article_deepreads` 表。填 `DEEPSEEK_API_KEY` 并重启 radar-api 开启联网搜索；`DEEPREAD_ENABLED=0` + 重启是总开关，搜索 key 不影响离线精读。

图解版需要 Node.js ≥ 18 与 Archify CLI。可把它装到仓库的 `tools/archify/`（已 gitignore，运行时只读），API 会自动发现：

```bash
mkdir -p tools
git clone --depth 1 https://github.com/tt-a1i/archify.git tools/archify
# 本次验证的版本是 3.3.2；也可以用 ARCHIFY_CLI 指向已有 checkout
```

没装时 `/api/deepread/status` 返回 `visual_available: false`，面板不显示「生成图解版」，精读本身不受影响。

## 部署（systemd）

`deploy/` 下是生产用的 systemd 单元与部署脚本：

| 单元 | 频率 | 作用 |
|---|---|---|
| `radar-api.service` | 常驻 | FastAPI + 调度器 + MCP `POST /mcp` |
| `radar-frontend.service` | 常驻 | Vite 前端 |
| `radar-fetch.timer` | 每小时 | 抓取（无 LLM） |
| `radar-classify.timer` | 每 30 分钟 | 分类，直到配额窗口用尽 |
| `radar-enrich.timer` | 每 5 小时（配额重置后 10 分钟） | 抓正文 |
| `radar-curate.timer` | 每天 04:20 | 软删除与过期清理 |
| `radar-calibrate.timer` | 每 3 天（启动后 15 分钟首次） | 收藏校准排序偏好（无 LLM） |
| `radar-briefing-audio.timer` | 每天 07:05 | 早报音频 |

单元里的 `@APP_DIR@` / `@VENV_PYTHON@` 由部署脚本替换：

```bash
REMOTE=user@host bash deploy/install.sh          # 同步代码 + 安装单元 + 重启前端
REMOTE=user@host RESTART_API=1 bash deploy/install.sh
REMOTE=user@host APP_DIR=/srv/radar bash deploy/install.sh
```

首次部署在服务器上需要一次性准备：MySQL 建库、`backend/.env`、`backend/.venv`（`pip install -r requirements.txt`）、`frontend/npm ci`、`python scripts/init_db.py`。

**调度归属**：默认 `SCHEDULER_AUTORUN=0`，由 systemd timer 独占时间触发；若打开进程内调度器，请停用对应 timer，否则抓取与分类都会跑双份。

## 目录结构

```
backend/
  radar/            # 应用包
    api.py          #   FastAPI 路由（REST + SSE + MCP `POST /mcp`）
    mcp/            #   MCP server：JSON-RPC 2.0（stdio / HTTP），工具复用 api.py
    deepread/       #   精读 agent：PydanticAI 工具循环、DeepSeek 搜索、报告缓存
    fetchers/       #   SAP Community RSS / dev.to 抓取器
    classifier.py   #   LLM 分类与评分（重试、配额、缓存）
    attention.py    #   关注度 / 受众 / 词法热度
    clusterer.py    #   聚类与同事件归并
    scheduler.py    #   Workflow / Task / Attempt + 规则
    curation.py     #   软删除与清理
    enrich.py       #   正文捕获（Firecrawl / HTTP）+ 出站限速
    briefing_audio.py # 早报选集、口播稿、TTS 合成
    schema.py db.py models.py signals.py ...
  scripts/          # 命令行工具（回填 / 迁移 / 治理）
  tests/            # 逻辑测试（无需数据库与网络）
frontend/
  src/pages/        # 今日 / 往期 / 阅读 / 详情 / 管线 / 数据 / 接入（MCP）
  src/styles/       # 设计系统：base + shell + 各页作用域 CSS
  src/ui.jsx        # 取数 hooks、共享组件与格式化
deploy/             # systemd 单元 + install.sh
docs/screenshots/   # README 截图
```

后端全部逻辑集中在 `radar/` 包内，`python -m radar` 是唯一入口；`scripts/` 里的工具复用同一套配置与数据库连接。

## 设计要点

- **一个时钟**：所有存库与展示的时间都走 `radar/clock.py`（默认 `Asia/Shanghai`），避免 naive/aware 混用。
- **配额优先级的回填**：`backfill_classify.py` 按 `body-first → residue → upgrade-stale → extract` 顺序推进，前面的通过有活可干时后面不跑，额度永远先给新内容。
- **正文决定可信度**：只有拿到正文的行才会在「升级档」重评（`classify_input` 记录当次评的是正文还是摘要），因此评分不会长期建立在摘要上。
- **可逆的治理**：删除先软删并记录原因，超过宽限期才物理清理。
- **免费的先算**：话题热度、新颖度、聚类提示这类能本地算的绝不用 LLM；embedding 表已废弃（词法更便宜且够用）。
- **内容分与偏好分分开**：LLM 只回答「这篇文章是什么」，固定提示词保证语料可比与缓存命中；「你喜不喜欢」由收藏驱动的 `personal_score` 在排序层回答，删掉一个 JSON 即可回滚，不必为 2 万篇重跑额度。
- **校准要有守卫**：收藏少于 25 条不启用；没有新收藏就不跑；5 折验证不优于通用基线就保留旧画像；单轮权重/类别偏好变动有上限。详见 [docs/SCORING.md](docs/SCORING.md)。
- **测试不需要外部依赖**：`backend/tests/` 覆盖配额窗口、词法、聚类、治理、调度等逻辑，直接 `pytest` 即可。
- **管线按步骤拆开**：抓取按来源成批，分类/评分/聚类逐条进行；`GET /api/pipeline/board?limit=&status=all|pending|failed` 一次返回队列计数、最近一次分类运行与每条文章的四段状态，页面不再靠多个端点拼同一瞬间的图。
- **一套逻辑两个入口**：MCP 工具不复制 SQL，直接复用 `radar/api.py` 的业务函数 —— 排序、可用性过滤、软删除语义在网页和 AI 客户端之间天然一致；协议层零新增依赖，服务器 `_vendor/` 不用重新打包。
- **精读是可复核的，不是聊天记录**：报告由 schema 校验后缓存，正文、提示词或模型变化会让缓存变旧；检索来源与「这次精读的局限」跟着报告一起保存，界面只渲染真实返回过的链接。

## 许可

[MIT](LICENSE)

> 抓取与分类的内容版权归原作者所有。请遵守目标站点的 robots / 服务条款，并控制抓取频率（本项目默认已做限速与退避）。
