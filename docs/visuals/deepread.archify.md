# 精读：把一篇文章变成五分钟可核对的笔记 {#deepread}

精读把「分块读全文、按需联网检索、结构化成文」做成一次可观察的 agent run。报告校验后写入 MySQL；同一篇再次打开直接读缓存，不重复花额度。

- 正文由工具分块读取，上限 60,000 字符、每段 12,000 字符，长文不会一次性塞进提示词。
- 需要外部事实时调用 DeepSeek 搜索，最多 4 次；MiniMax 只负责最终成文。
- 报告是 schema 校验后的结构，缓存键包含正文哈希、提示词版本与模型。
- 没有 key、额度耗尽或搜索失败时，界面明确说明，不会伪装成功。

@answer scope="单用户 · MiniMax-M3.1-Flash · 2026-11-27/28 aliyun 部署"
@meta locale=zh-CN style=editorial
@source pydantic title="PydanticAI" url=https://ai.pydantic.dev
@source deepseek title="DeepSeek 搜索 API" url=https://api-docs.deepseek.com/zh-cn/api/search
@source archify title="Archify" url=https://github.com/tt-a1i/archify

## 一次精读发生了什么？ {#flow span=12}

阅读面板只发一个 POST 请求；后端用 SSE 把阶段、读取进度与检索结果推回来。agent 运行时是 PydanticAI，搜索走 DeepSeek 的独立 Search API。[ ](source:pydantic)[](source:deepseek)

@workflow id=deepread-flow title="一次精读的处理链"
| panel | 阅读面板 | frontend |
| api | radar-api | backend |
| agent | 精读 Agent | backend |
| report | 成文与缓存 | backend |
| panel > api | POST |
| api > agent | 启动 |
| agent > report | 读全文 + 按需检索 |

@steps id=deepread-steps
| read | 读全文 | 每段 12,000 字符，最多 6 次；长文不会一次性塞进提示词。 | deepread-flow | agent |
| search | 按需检索 | 最多 4 次，每次 6 条；预算用尽会写进 limitations。 | deepread-flow | agent |
| report | 成文与缓存 | schema 校验后 upsert；再次打开同一篇直接命中。 | deepread-flow | report |
## 离线与联网差在哪里？ {#modes}

两条路走同一个报告 schema；联网只增加检索、引用与交叉验证，不改变结构。

| 维度 | 离线精读 | 联网精读 |
| --- | --- | --- |
| 触发 | 没有 DeepSeek key，或只读原文 | 有 key，agent 判断需要外部事实 |
| 检索 | 0 次 | 最多 4 次，每次 6 条 |
| 线上实测 | 34.3s / 21.8k tok | 104.3s / 94.2k tok |
| 产出 | 结构、观点、术语、风险、行动 | 加上延伸阅读与交叉验证 |

## 为什么不是把全文塞给模型？ {#budget}

分块读取让正文长度可控，也让进度可见。搜索与读取都有硬预算；超出的请求由工具拒绝，报告在 `limitations` 里说明，不补造来源。

@facts id=budget
| 正文可读上限 | 60,000 字符 |
| 单次读取 | 12,000 字符 |
| 最多读取 | 6 次 |
| 搜索上限 | 4 次 |
| 每次搜索结果 | 6 条 |
| 缓存有效期 | 90 天 |

@callout id=limit level=note title="预算用尽时"
| 工具返回 search_budget_exhausted；模型不能再检索，报告必须在 limitations 中写明这一点。 |

## 失败时界面怎么处理？ {#fallback}

| 情况 | 用户看到 | 数据与成本 |
| --- | --- | --- |
| 没有 LLM key | 错误卡，提示配置 | 不发模型请求 |
| MiniMax 额度耗尽 | 错误卡 + 恢复时间 | 不发模型请求 |
| 没有 DeepSeek key | 面板提示未配置，仍可离线精读 | 0 次搜索 |
| 搜索失败或限流 | 报告继续，limitations 说明 | 已发生的搜索计费 |
| 正文更新或缓存过期 | 旧报告 + 重新精读入口 | 重跑才花额度 |
| 缓存写入失败 | 报告仍返回，done.saved=false | 下次重新生成 |

## 上线后实测与边界 {#evidence}

下面的数字来自 2026-11-27/28 本次 aliyun 部署实测，不是厂商基准。

@facts id=measured
| 离线样本 | 426510 · 22,714 字符 · 34.3s |
| 搜索样本 | 426509 · 5,406 字符 · 4 次检索 · 104.3s |
| 搜索用量 | 77,906 input / 16,281 output tokens |
| 缓存 | 2 行；再次打开命中 |
| 搜索 key | 已配置，search_configured=true |
| 额度 | 未耗尽 |

@callout id=boundary level=warning title="边界"
| 单用户、API 无鉴权；密钥只放服务器 .env，浏览器不接触密钥。 |
| 检索上限 4 次；长文加多轮搜索会明显抬高 token 成本。 |
| 模型在第 4 次搜索后仍尝试了两次，工具按预算拒绝，报告如实记录。 |

## 下次上线前检查什么？ {#checklist}

- [ ] `DEEPREAD_ENABLED=1`，并重启 radar-api
- [ ] `DEEPSEEK_API_KEY` 已配置，`/api/deepread/status` 返回 `search_configured: true`
- [ ] `article_deepreads` 表存在
- [ ] 对一篇未缓存文章跑一次搜索版精读
- [ ] 再打开同一篇，确认 `cached: true`