<div align="center">

# Radar Pipeline

**面向中文读者的技术内容雷达**：自动抓取 → LLM 分类打分 → 去重聚类 → 每日语音早报。

RSS / dev.to → MySQL → OpenAI 兼容 LLM → FastAPI + React 看板

</div>

![全局状态](docs/screenshots/dashboard.png)

<p align="center"><sub>截图来自本项目的实际运行实例（数字为真实运行数据）。</sub></p>

## 目录

- [特性](#特性)
- [截图](#截图)
- [架构](#架构)
- [快速开始](#快速开始)
- [配置项](#配置项)
- [命令行工具](#命令行工具)
- [部署（systemd）](#部署systemd)
- [目录结构](#目录结构)
- [设计要点](#设计要点)
- [许可](#许可)

## 特性

- **多源抓取**：内置 SAP Community RSS（Technology / Blog 版块）与 dev.to 标签流两个抓取器，抓取器无 LLM 调用、按主机限速（全局跨进程锁 + 每主机间隔 + 403 退避）。
- **LLM 分类与多维评分**：一次调用同时产出分类、中文摘要、原文提取，以及 4 个质量维度（开发价值 / 新颖度 / 实用性 / 推荐度）+ 关注度、受众标签、聚类提示。带字段漂移归一化、`<think>` 剥离、JSON Schema 降级与配额识别。
- **原文捕获**：Firecrawl 或纯 HTTP 抓正文 → 存 MySQL `content` + 落地 `data/content/*.md` 镜像；正文缺失的行在正文补回后会自动升级重评。
- **排序与聚类**：`rank_score = 0.35·关注度 + 0.25·新颖度 + 0.15·行为 + 0.15·推荐度 + 0.10·实用性`；话题热度与新颖度用本地词法计算（不花额度），同一事件跨来源归入 cluster。
- **任务可观测**：Workflow → Task → Attempt 三层任务模型，SSE 实时推送，前端「任务」页含值守链路、失败信箱与运行节奏甘特图。
- **每日早报（含音频）**：每天 07:05 按同一套选集生成中文口播稿并合成为 mp3，页面可边看边听。
- **浏览行为反馈**：匿名 session 埋点（view / open / star / dwell）→ `user_signals` 表 → 72h 半衰期加权回写排序。
- **内容治理**：软删除 + 宽限期物理清理（`curate.py`），每步可逆。

## 截图

| 阅读视图（推荐 / 热门 / 最新 / 话题量） | 文章详情（评分 + 受众画像） |
|---|---|
| ![阅读](docs/screenshots/articles-foryou.png) | ![文章详情](docs/screenshots/article-detail.png) |

| 任务与进度 | 统计 |
|---|---|
| ![任务](docs/screenshots/jobs.png) | ![统计](docs/screenshots/stats.png) |

| 今日早报（文稿 + 音频） | 移动端 |
|---|---|
| ![早报](docs/screenshots/briefing.png) | ![移动端](docs/screenshots/mobile-articles.png) |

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
        W["看板 / 阅读 / 任务 / 早报"]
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
| `scripts/backfill_pub_dates.py` | 修复缺失 / 错误的发布时间 |
| `scripts/curate.py` | 垃圾内容 `--scan` / `--apply` / `--restore-*` / `--purge` |
| `scripts/build_briefing_audio.py` | 生成当日早报文稿与 mp3 |
| `scripts/category_drift.py` | 统计分类漂移（模型返回标签 vs 枚举） |
| `scripts/reset_classification.py` | 清空分类产出（保留正文与抓取结果），用于整体重跑 |
| `scripts/migrate_*.py` | 历史库的结构迁移 |

所有脚本都从 `backend/` 目录运行，示例见各文件头部的 docstring。

## 部署（systemd）

`deploy/` 下是生产用的 systemd 单元与部署脚本：

| 单元 | 频率 | 作用 |
|---|---|---|
| `radar-api.service` | 常驻 | FastAPI + 调度器 |
| `radar-frontend.service` | 常驻 | Vite 前端 |
| `radar-fetch.timer` | 每小时 | 抓取（无 LLM） |
| `radar-classify.timer` | 每 30 分钟 | 分类，直到配额窗口用尽 |
| `radar-enrich.timer` | 每 5 小时（配额重置后 10 分钟） | 抓正文 |
| `radar-curate.timer` | 每天 04:20 | 软删除与过期清理 |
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
    api.py          #   FastAPI 路由（REST + SSE）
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
  src/pages/        # 看板 / 统计 / 任务 / 阅读 / 早报
  src/ui.jsx        # 取数 hooks、组件与格式化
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
- **测试不需要外部依赖**：`backend/tests/` 覆盖配额窗口、词法、聚类、治理、调度等逻辑，直接 `pytest` 即可。

## 许可

[MIT](LICENSE)

> 抓取与分类的内容版权归原作者所有。请遵守目标站点的 robots / 服务条款，并控制抓取频率（本项目默认已做限速与退避）。
