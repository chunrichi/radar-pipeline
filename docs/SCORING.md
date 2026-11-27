# 打分与个人偏好校准

> 这份文档回答两件事：**现在一篇文章的分数是怎么算出来的**，以及
> **为什么、怎样让排序每 3 天向你的收藏偏好靠近一点**。
> 代码入口：`backend/radar/classifier.py`（LLM 评分）、`backend/radar/lexical.py`（新颖度/热度）、
> `backend/radar/attention.py`（行为分与 rank_score）、`backend/radar/personalize.py`（偏好校准）。

## 0. 一句话版本

`rank_score` 是"这篇文章客观上值不值得读"的通用分；`personal_score` 是在它旁边加的
"**你**会不会收藏"的分。后者从 `user_signals` 里的收藏/取消收藏学习，每 3 天更新一次，
只影响「推荐」与「今日早报」的排序；「热门 / 最新 / 全部」保持通用，随时可以跳出偏好。

## 1. 当前打分链路

一篇文章从入库到出现在「推荐」里，经过四层：

    抓取 → 正文 → LLM 分类评分 → 词法新颖度/热度 → 行为分 → rank_score → feed

### 1.1 LLM 分类评分

`classifier.py` 一次调用同时产出分类、中文摘要、原文提取和五维 0–1 分：

| 字段 | 含义 | 谁在用 |
| --- | --- | --- |
| `attention_score` | 关注度：读者会不会点开读完 | rank_score 35% |
| `novelty_llm` | 新颖度：与常见内容的差异（主观） | 与词法相似度合成 novelty_signal |
| `usefulness` | 实用性：能不能拿来做事的程度 | rank_score 10% |
| `recommendation` | 综合推荐度 | rank_score 15% |
| `development_value` | 技术/开发参考价值 | **旧 rank_score 完全没用**；personal_score 用 |
| `category` | 14 个枚举之一 | 类别偏好、筛选 |
| `audience_tags` | 1–3 个"谁最想读" | 详情页展示；暂未参与排序 |
| `cluster_hint` | 同事件聚合 key | 同话题视图、去重 |

提示词是固定的（system prompt 走 prompt cache），所以**模型分数本身不携带个人偏好**。
这是有意的：见第 3 节。

### 1.2 词法阶段：novelty_signal 与 topic_heat

`lexical.py` 在本地算，不花额度、不联网：

* `novelty_signal = 0.6 × novelty_llm + 0.4 × (1 − 与全库最相似文章的余弦)`
  ——"模型觉得新"与"语料里确实没出现过"的折中；
* `topic_heat`＝同话题最近有多少新文章、最新一篇有多新；30 天半衰期。
  它是"热门度"，不是"你的偏好"。

### 1.3 行为分：user_signal_score

前端埋点写入 `user_signals`（view / open / star / dwell / skip）。聚合规则：

| 事件 | 权重 | 说明 |
| --- | --- | --- |
| view | +0.05 | 只是出现在列表里 |
| open | +0.20 | 点进详情 |
| star | +0.50 | **收藏（决策，不是累积）** |
| dwell | +0.30 × log10(秒+1) | 读得越久越高 |
| skip | −0.20 | 取消收藏也写这个事件 |

事件按 72 小时半衰期衰减，过 sigmoid 压到 0–1。

> 2026-11-28 修：旧实现把所有历史 `star` 事件相加，取消收藏时新的
> `skip`（−0.20）抵不过旧的 `star`（+0.50），"取消收藏"在行为分里
> 等于没取消。现在只取**最新一次** star/skip 决策，跨 session 用
> `AUTO_INCREMENT id` 判先后，和"已收藏"列表的判定完全一致。

### 1.4 rank_score 合成

`attention.recompute_rank_scores()` 用当前存在的信号做加权平均，缺失项不惩罚：

    rank_score = Σ(wᵢ·signalᵢ) / Σ(wᵢ)

| 信号 | 权重 |
| --- | --- |
| attention_score 关注度 | 0.35 |
| novelty_signal 新颖度 | 0.25 |
| topic_heat 热门度 | 0.15 |
| recommendation 推荐度 | 0.15 |
| usefulness 实用性 | 0.10 |
| user_signal_score 行为 | 0.05 |

（README 旧文写的是"0.15 行为"，与代码不符，已按本表修正。）

### 1.5 消费面

* **推荐**（`/api/articles/feed?feed=for-you`）：按 `personal_score`，
  没有画像时退回 `rank_score`；
* **今日早报**（`/api/briefing/feed`、音频）：同一份快照按
  `COALESCE(personal_score, rank_score)` 取 12 条，再按**来源家族**执行"单一来源 ≤ 50%"——
  SAP 与 dev.to 各自最多 6 席，避免两个 dev.to source 名合起来吃掉 10 席；
* **热门**：关注度 × 新鲜度，7 天窗口，保持通用；
* **最新 / 全部**：按发布时间，保持通用；
* **同话题**：按簇内最佳成员的 rank_score，保持通用。

分类/评分/聚类的任务看板只关心 `rank_score IS NULL OR recommendation IS NULL`，
新增的 `personal_score` 不改变"这条评过分没有"的判定。

## 2. 现在这套逻辑的问题（用线上数据说话）

2026-11-28 线上：20,999 篇已分类文章，499 篇有阅读信号，96 篇当前收藏
（107 条收藏事件、3 条取消收藏；81 个匿名 session，其中 93 条收藏来自同一台设备，
实际只有一位读者）。

在"已读过的 499 篇"里，收藏 vs 未收藏的单维区分度（AUC，0.5 = 随机）：

| 信号 | AUC | 结论 |
| --- | --- | --- |
| development_value | **0.654** | 最强，却没进旧排序 |
| recommendation | 0.635 | 有效 |
| usefulness | 0.615 | 有效 |
| novelty_signal | 0.603 | 有效 |
| attention_score | 0.568 | 偏弱 |
| topic_heat | **0.483** | 反相关：越"热"越不容易被收藏 |
| 旧 rank_score | 0.616 | 低于单用开发价值 |
| 旧 rank_score 全库百分位 | 0.553 | 收藏文章平均只在第 55 百分位 |
| 旧 rank_score 进入全库 Top 500 | **0 篇** | 收藏的文章几乎从不进推荐前列 |

类别层面差异更大（已读样本里的收藏率）：

| 类别 | 已读 | 收藏 | 收藏率 |
| --- | --- | --- | --- |
| SAP-AI | 103 | 33 | 32% |
| Tutorial | 65 | 16 | 25% |
| Integration | 56 | 12 | 21% |
| SAP-Platform | 85 | 17 | 20% |
| SAP-ERP | 79 | 8 | 10% |
| AI-Agent | 28 | 2 | 7% |
| News-Update | 32 | 1 | 3% |

来源看着更极端（SAP-RSS 22% vs Vibe-Coding 3%），但 Vibe-Coding 有 1.1 万篇、
只被读过 63 篇——这是**曝光偏差**，不是偏好，所以没有直接拿来源做加权。

结论：旧公式不是"差一点"，而是**没有使用最强的两个信号**（开发价值、类别），
同时把一个反相关的信号（热门度）给了 15%。

## 3. 为什么不在 LLM 层调，而是在排序层调

把 96 条收藏写进提示词、每 3 天重跑 2 万篇当然也能"更偏向个人喜好"，但代价是：

1. **额度**：2 万篇 ≈ 几个 5 小时窗口；收藏偏好每天微调一次，永远追不上。
2. **缓存**：system prompt 每 3 天变一次，prompt cache 的前缀全部失效。
3. **一致性**：只有新文章用新提示词，旧文章仍是旧分；同一条目跨时间的分数不可比。
4. **可回滚性**：提示词改坏了只能整库重跑；排序权重改坏了删一个 JSON 即可。

所以模型继续回答"文章是什么"，偏好由一个**本地、免费、可解释**的排序层回答。
两者解耦，任一层都能单独替换。

## 4. personal_score 怎么算

    personal_score = clamp(
        Σ(wᵢ·scoreᵢ) / Σ(wᵢ)                  # 六维加权（含开发价值）
        + 0.08 × (category_affinity(c) − 全库均值)
        + 0.08 × min(0, source_affinity(family(s))),   # 来源只降不升
        0, 1)

### 4.1 标签

对每个有信号的已分类、未删除文章：

* **正样本**：最新一次 star/skip 决策是 star；
* **负样本**：读过（view/open/dwell）但当前不是收藏；取消收藏也算负样本；
* 每条样本按决策/最后一次事件的时间做 **90 天半衰期**衰减，近期收藏票更重；
* `user_signal_score` 不能当特征——它由同一批收藏事件构成，属于标签泄漏。

线上首轮：96 正 / 403 负 / 3 取消收藏，加权后约 96 票（数据都发生在一个月内）。

### 4.2 六维权重

从通用基线 `(0.32, 0.23, 0.13, 0.14, 0.09, 0.09)` 出发（旧的 5 维 + 开发价值 0.09），
按每个维度对收藏的区分度做**温和倾斜**：

    multiplierᵢ = exp(κ × (AUCᵢ − 0.5) × 2),  κ = 1.2 × n/(n+80)
    wᵢ ∝ priorᵢ × multiplierᵢ，再归一化

* 收藏越多，κ 越大：25 条时只有满幅的约 30%，300 条时约 79%；
* 单个维度相对基线的倍率被夹在 [0.6, 1.6]，且每轮绝对变动 ≤ 0.03；
* 不做多元 logistic（96 个正样本会把共线的推荐度/实用性压成负数），
  用单维 AUC 倾斜可以保证权重非负、方向可解释、不会突然翻转。

首轮在线上数据上得到（会随新收藏变化）：

| 维度 | 基线 | 校准后 |
| --- | --- | --- |
| 关注度 | 0.32 | 0.312 |
| 新颖度 | 0.23 | 0.235 |
| 热门度 | 0.13 | 0.113 |
| 推荐度 | 0.14 | 0.149 |
| 实用性 | 0.09 | 0.093 |
| 开发价值 | 0.09 | 0.098 |

**为什么变化这么小**：96 条收藏里只有 1/4 被收藏，噪声很大；宁可每 3 天挪一点，
也不要因为某一个星期的兴趣波动把整栏推荐翻掉。积累到几百条后幅度会自然变大。

### 4.3 类别偏好

对每个类别算平滑后的收藏率，再转成相对全库的对数几率：

    p_c = (加权收藏_c + m × p₀) / (加权已读_c + m)，m = 10
    affinity_c = clamp((logit(p_c) − logit(p₀)) / 1.5, −1, 1)

* `m=10` 个伪观测：3 次阅读 0 收藏的类别不会被当成比 32 次阅读 1 收藏更差；
* 再减去**全库按类别篇数加权的均值**，使全库平均加成 ≈ 0，分数水平仍可与 rank_score 比较；
* 类别加成上限 ±0.08，属于"推一把"而不是"只看这一类"；
* 未出现在已读集合里的类别 affinity = 0，拿到的是全库均值修正，不会被误判为不喜欢。

首轮线上画像：

| 类别 | affinity | 解读 |
| --- | --- | --- |
| SAP-AI | +0.42 | 明显偏好 |
| Tutorial | +0.18 | 偏好 |
| Integration | +0.08 | 略偏好 |
| SAP-Platform | +0.03 | 中性偏正 |
| SAP-ERP | −0.43 | 读得多但很少收藏 |
| AI-Agent | −0.48 | 泛 Agent 内容不如 SAP 场景 |
| News-Update | −0.77 | 新闻更新最不容易被收藏 |

### 4.4 来源偏好（只降不升）

类别解决不了"同一类里的不同来源"：一个 SAP Tutorial 和一篇 dev.to Tutorial
在类别上都是 Tutorial，但线上行为差得很远——SAP Community 读了 435 篇、收藏 95 篇
（22%），dev.to 读了 64 篇、收藏 1 篇（1.6%）。这不是曝光量的问题：两边都是
"已经点开过"的样本，差别在"点开之后会不会收藏"。

于是按**来源家族**再学一个平滑对数几率：

    p_f = (加权收藏_f + 20 × p₀) / (加权已读_f + 20)
    source_affinity_f = clamp((logit(p_f) − logit(p₀)) / 1.5, −1, 1)

* 家族而不是原始 source 名：Vibe-Coding 与 Vibe-Coding-Daily 是同一个
  dev.to 管线，SAP-RSS / SAP-AI / Blog / Technology 都是 SAP Community 版块；
  按名字分会把同一股偏好拆成几份，改名一次就学错。
* 加权已读 < 20 的家族不参与（新来源没有证据，保持中性）；
* **只惩罚、不奖励**：min(0, affinity)。已经常读的来源不需要再抬高；
  明确很少收藏的来源降 0.08 上限。这样不会把 1.1 万篇非 SAP 内容一刀切掉，
  只是不让它们继续占满推荐页顶部。
* 首轮：SAP Community +0.10、dev.to −0.81（按 90 天衰减后的加权样本）。
  按 0.08 的系数，dev.to 约 −0.065。

### 4.5 守卫

| 条件 | 行为 |
| --- | --- |
| 收藏 < 25 条 | 不生成画像，推荐继续用 rank_score |
| 没有新的收藏/取消收藏 | 本轮跳过（3 天定时多数时候是 no-op） |
| 距上次成功校准 < 66 小时 | 跳过（重启/强制触发不会抖动） |
| 5 折 CV AUC < 0.55 | 拒绝，保留旧画像 |
| 5 折 CV AUC 比通用基线低 0.005 以上 | 拒绝，保留旧画像 |
| 单轮权重变动 / 单类别（来源）变动 | ≤ 0.03 / ≤ 0.15 |
| 写文件 | 临时文件 + 原子替换；API 不会读到半个 JSON |

"通用基线"指固定六维权重的分数；"候选"指学习后的六维 + 类别项 + 来源项。
每一折都在训练集上重新拟合权重、类别偏好和来源偏好，再在留出集上比较——
不是在它记住的那 96 条上自评。

2026-11-28 实测：

* 候选 5 折 AUC **0.668**
* 通用基线 **0.618**
* 去掉类别/来源项 **0.620**

提升主要来自两个主题项；六维权重本身只挪了不到 2 个百分点。

### 4.6 全库效果（离线模拟 20,993 篇）

| 指标 | 旧 rank_score | personal_score |
| --- | --- | --- |
| 收藏文章的平均全库百分位 | 0.553 | **0.885** |
| 进入全库 Top 50 的收藏文章 | 0 篇 | 15 篇 |
| 推荐 Top 20 的来源构成 | 以 dev.to 为主 | SAP 18 / dev.to 2 |

这是离线模拟（收藏文章本身已读过，存在"同一批数据"的乐观偏差），
但它衡量的是"如果按新分排序，这些你确实收藏过的文章会排到多前"，
方向上比 AUC 更贴近「推荐」页的实际体验。实跑后线上 Top 10 为
6 篇 SAP-AI、2 篇 Tutorial、2 篇 SAP-Platform。

## 5. 每 3 天怎么跑

三层入口，都是同一段代码 `personalize.calibrate()`：

1. **systemd timer**（线上真正执行的）：
   `deploy/systemd/radar-calibrate.timer`，启动 15 分钟后第一次，
   之后每 3 天一次；服务执行 `scripts/calibrate_rank.py --apply`；
2. **调度规则**：`scheduler.json` 里的 `calibrate-3d`（4320 分钟），
   在「管线 → 工作流」里可见，可手动运行；当前部署由 timer 负责触发，
   `SCHEDULER_AUTORUN=0` 时规则不会自己跑；
3. **手动**：

```bash
cd backend
PYTHONPATH=. python scripts/calibrate_rank.py            # 演练，不写盘
PYTHONPATH=. python scripts/calibrate_rank.py --apply    # 写画像 + 重算 personal_score
curl -sS -X POST 'http://127.0.0.1:9090/api/calibrate?force=1'
```

一次 `--apply` 做四件事：

1. 读 `user_signals` + 文章分数，拟合画像；
2. 原子写 `data/preference_profile.json`；
3. 分页跑 `recompute_rank_scores(force=True)`，把 2 万篇的
   `personal_score` 重算一遍（同时刷新 rank_score）；
4. 往 SQLite `tasks` 写一条 `calibrate` 运行记录（管线页可见）。

整轮没有网络、没有 LLM，几秒完成。日常新文章由每次分类后的 rank followup
增量补 `personal_score`，不需要等下一次校准。

## 6. 查看、回滚、调参

### 查看

```bash
curl -sS http://127.0.0.1:9090/api/profile | python -m json.tool
```

返回当前权重、权重相对基线的差值、类别 affinity 排行、每类已读/收藏数、
CV 指标、最近 30 次运行历史（含被拒绝的原因）。没有画像时返回
`active=false` 和原因，而不是 404。

### 回滚

任选其一：

```bash
# 1) 完全退回通用排序
rm data/preference_profile.json
curl -sS -X POST http://127.0.0.1:9090/api/attention   # 下次 rank pass 会清空 personal_score
# 2) 暂时停用 3 天定时
systemctl disable --now radar-calibrate.timer
```

删掉 JSON 后，`load_profile()` 返回 None，for-you 改回按 rank_score；
下一次 rank pass 会把 `personal_score` 写回 NULL。文章本身与 rank_score
都不受影响。

### 调参

都在 `radar/personalize.py` 顶部，改完跑测试 + 手动 `--force`：

| 常量 | 默认 | 作用 |
| --- | --- | --- |
| `MIN_STARS` | 25 | 启用画像的最低收藏数 |
| `MIN_INTERVAL_HOURS` | 66 | 两次成功校准的最小间隔 |
| `MAX_WEIGHT_STEP` | 0.03 | 单轮单维最大变动 |
| `MAX_AFFINITY_STEP` | 0.15 | 单轮单类最大变动 |
| `DECAY_HALF_LIFE_DAYS` | 90 | 收藏票的半衰期 |
| `SMOOTH_M` | 10 | 类别平滑伪观测数 |
| `BOOST_LAMBDA` | 0.08 | 类别项最大影响 |
| `SOURCE_BOOST_LAMBDA` | 0.08 | 来源项最大惩罚 |
| `SOURCE_MIN_LABELS` | 20 | 来源家族进入画像的最低加权已读数 |
| `TILT_KAPPA` | 1.2 | 维度权重倾斜强度 |
| `CV_MIN` / `CV_MARGIN` | 0.55 / 0.005 | 拒绝阈值 |

## 7. 已知限制与下一步

1. **来源偏好仍是粗粒度的**：按 family 学习，且只惩罚不奖励；加权已读
   < 20 的来源保持中性。没有曝光日志，无法区分"没展示"与"展示了没点"，
   所以它学的是"点开之后会不会收藏"，不是"会不会点开"。
2. **audience_tags 还没有进画像**：自由文本、长尾，96 条收藏下无法稳定学习。
   可以做 token 级平滑，但需要更多收藏。
3. **没有时效衰减**：rank_score 与 personal_score 都不看文章年龄；
   推荐页可能长期被"长青高分"占据。这是排序层的下一个独立议题。
4. **单人假设**：所有 session 的收藏合并成一位读者。若以后多人使用，
   需要按用户隔离标签与画像。
5. **曝光偏差**：负样本只有"读过的文章"，没有"展示过但没点"的样本，
   学到的更接近"读进来之后会不会收藏"，而不是"会不会点开"。

## 8. 验证记录

* 单元测试：`cd backend && PYTHONPATH=. python tests/test_personalize.py`
  （AUC/平滑/标签/来源/写盘/守卫/回滚 13 项）；
* 定时器与规则节拍：`tests/test_scheduler_logic.py` 新增
  `radar-calibrate.timer → calibrate` 的承诺检查，4320 分钟 ≥ 3 天；
* 后端全量测试：21 个测试文件全部退出码 0；
* 线上干跑：2026-11-28 用真实收藏拟合，CV 0.662 > 基线 0.618；
* 线上实跑：写入 20,993 条 personal_score（约 13s）；收藏文章平均全库百分位
  0.550 → **0.814**，Top 50 中的收藏文章 0 → **13**；Top 10 为 6 篇 SAP-AI、
  2 篇 Tutorial、2 篇 SAP-Platform；早报 6 SAP / 6 dev.to；
