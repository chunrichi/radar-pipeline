import { useState } from 'react'
import { Link, useLocation } from 'react-router-dom'
import {
  Divider,
  Entry,
  Empty,
  Failed,
  Loading,
  PageHead,
  readingPeers,
  useApi,
  n,
  day,
} from '../ui'

/**
 * 全局状态 — the operator's first read.
 *
 * What the pipeline is doing and what is left, before anything else:
 * the backlog scale in the 来源 band, then the entries themselves.
 */
export default function Dashboard() {
  const location = useLocation()
  const sidebar = useApi('/api/sidebar', { interval: 20000 })
  const stats = useApi('/api/stats', { interval: 60000 })
  // 「最近条目」就该是最新发布的：for-you 其实是全库 rank 排序（和早报踩过
  // 同一个坑），拿它当「最近」名不副实。fresh 按 pub_date 倒序，名副其实。
  const forYou = useApi('/api/articles/feed?feed=fresh&limit=4')
  const clusters = useApi('/api/articles/clusters?limit=4')
  const sources = useApi('/api/sources')
  const workflows = useApi('/api/workflows', { interval: 30000 })

  const list = sidebar.data?.sources || []
  const summary = sidebar.data?.summary || {}
  const total = summary.total_articles || 0
  const pending = summary.total_unclassified || 0
  const rules = workflows.data?.rules || []
  const enabled = rules.filter((r) => r.enabled).length

  // 没有读到的值就是未知：显示 —，不要把它当成 0。
  const summaryUnknown = sidebar.data == null
  const rulesUnknown = workflows.data == null

  const byCat = (stats.data?.by_category || [])
    .filter((c) => c.c !== '(unclassified)' && c.c !== '')
    .sort((a, b) => b.n - a.n)
  const head = byCat.slice(0, 10)
  const tailCount = byCat.slice(10).reduce((s, c) => s + c.n, 0)
  const tailLabels = byCat.length - head.length

  // 「最近条目」这一栏的可见顺序，随链接交给详情页翻页用。
  const recentPeers = readingPeers(forYou.data || [])

  return (
    <>
      {/* 状态只说一遍：收录/待分类住在 band，页头只讲本页自己的事实。 */}
      <PageHead
        title="全局状态"
        facts={[
          { label: '来源', value: summaryUnknown ? '—' : list.length },
          { label: '自动模式', value: rulesUnknown ? '—' : `${enabled} / ${rules.length}` },
        ]}
      />

      {/* 1. Where the corpus is, and where it is stuck. */}
      <section className="section">
        <Divider
          name="来源"
          count={summaryUnknown ? '—' : `${list.length} 个`}
          scale={total > 0 ? { value: total - pending, total, label: `${n(pending)} 待分类` } : null}
        />
        {sidebar.error && !sidebar.data ? (
          <Failed what="来源状态" error={sidebar.error} onRetry={sidebar.reload} />
        ) : sidebar.loading && !sidebar.data ? (
          <Loading />
        ) : (
          <div className="rows">
            {list.map((s) => {
              // 缺席是 null，不是 0：实测为 0 的关注度也要如实显示。
              const attn = s.avg_attention == null ? null : Math.round(s.avg_attention * 100)
              return (
                <Link
                  className="row row-source"
                  key={s.name}
                  to={`/articles?source=${encodeURIComponent(s.name)}`}
                >
                  <span className="row-name">
                    {s.name}
                    {s.unclassified > 0 && (
                      <span className="row-sub">有 {s.unclassified} 篇还没分类</span>
                    )}
                  </span>
                  <span className="row-fact">{n(s.total)} 收录</span>
                  <span className="row-fact" data-state={s.unclassified > 0 ? 'alive' : 'absent'}>
                    {s.unclassified > 0 ? `${n(s.unclassified)} 待分类` : '已清空'}
                  </span>
                  <span className="row-fact" data-state={attn == null ? 'absent' : undefined}>
                    {attn == null ? '未评估' : `关注度 ${attn}`}
                  </span>
                </Link>
              )
            })}
          </div>
        )}
      </section>

      {/* 2. The entries themselves, in the same column. */}
      <section className="section">
        <Divider name="最近条目" count={day(new Date())}>
          <Link className="divider-link" to="/articles">
            全部 →
          </Link>
        </Divider>
        {forYou.error ? (
          <Failed what="最近条目" error={forYou.error} onRetry={forYou.reload} />
        ) : forYou.loading && !forYou.data ? (
          <Loading />
        ) : (forYou.data || []).length === 0 ? (
          <Empty hint="在「任务」页触发一次分类，条目就会出现在这里。">
            还没有已分类的条目。
          </Empty>
        ) : (
          <div className="rows">
            {(forYou.data || []).map((a, i) => (
              <Entry
                key={a.id}
                article={a}
                index={i + 1}
                peers={recentPeers}
                peersLabel="最近条目"
              />
            ))}
          </div>
        )}
      </section>

      {/* 3. Same subject, more than one source. */}
      {(clusters.data || []).length > 0 && (
        <section className="section">
          <Divider name="同话题" count={`${clusters.data.length} 组`}>
            <Link className="divider-link" to="/articles?tab=clusters">
              全部 →
            </Link>
          </Divider>
          <div className="rows">
            {clusters.data.map((c) => (
              <Link
                className="row row-cluster"
                key={c.cluster_key}
                to={`/articles/${c.best.id}`}
                state={{ from: location.pathname + location.search }}
              >
                <span className="row-name">
                  {c.cluster_label || c.cluster_key}
                  <span className="row-sub">{c.best.title}</span>
                </span>
                <span className="row-fact">{c.member_count} 篇</span>
              </Link>
            ))}
          </div>
        </section>
      )}

      {/* 4. What the corpus is made of — and how far the labels have drifted. */}
      {byCat.length > 0 && (
        <section className="section">
          <Divider name="分类分布" count={`${byCat.length} 个标签`}>
            <span className="divider-count">
              最大 {byCat[0].c} {n(byCat[0].n)} 篇
            </span>
          </Divider>
          <div className="rows">
            {head.map((c) => (
              <Link
                className="row row-cat"
                key={c.c}
                to={`/articles?category=${encodeURIComponent(c.c)}`}
              >
                <span className="row-name">{c.c}</span>
                <span className="row-fact">{n(c.n)} 篇</span>
                <span className="row-fact" data-state="absent">
                  {total > 0 ? `${Math.round((c.n / total) * 100)}%` : '—'}
                </span>
              </Link>
            ))}
            {tailLabels > 0 && (
              <div className="row row-cat">
                <span className="row-name">
                  其余 {tailLabels} 个标签
                  <span className="row-sub">
                    每个都不足 {n(head[head.length - 1]?.n || 0)} 篇，是历史分类漂移留下的
                  </span>
                </span>
                <span className="row-fact">{n(tailCount)} 篇</span>
                <span className="row-fact" data-state="absent">
                  {total > 0 ? `${Math.round((tailCount / total) * 100)}%` : '—'}
                </span>
              </div>
            )}
          </div>
        </section>
      )}

      {/* 5. The rules, read-only — editing lives on 任务. */}
      <section className="section">
        <Divider
          name="自动模式"
          count={rulesUnknown ? '—' : `${enabled} / ${rules.length} 启用`}
        >
          {/* 总开关是事实，不是进度：不画一条与读数字自相矛盾的满尺。 */}
          <span className="divider-count">
            {rulesUnknown
              ? '总开关 —'
              : workflows.data.enabled
                ? '总开关已开'
                : '总开关已关'}
          </span>
          <Link className="divider-link" to="/jobs">
            管理 →
          </Link>
        </Divider>
        {workflows.error && !workflows.data ? (
          <Failed what="自动模式规则" error={workflows.error} onRetry={workflows.reload} />
        ) : workflows.loading && !workflows.data ? (
          <Loading />
        ) : rules.length === 0 ? (
          <Empty hint="在「任务」页可以开关规则、改间隔。">没有配置任何规则。</Empty>
        ) : (
          <div className="rows">
            {rules.map((r) => (
              <div className="row row-rule" key={r.id}>
                <span className="row-name">
                  {r.id}
                  <span className="row-sub">
                    {r.kind} · 每 {r.interval_min} 分钟 · {r.source}
                  </span>
                </span>
                <span className="row-fact" data-state={r.enabled ? 'alive' : 'absent'}>
                  {r.enabled ? '启用' : '已停用'}
                </span>
              </div>
            ))}
          </div>
        )}
      </section>

      <FetchPanel sources={sources.data?.fetchers} sourcesError={sources.error} />
    </>
  )
}

/** A manual fetch, with its outcome stated in words rather than JSON. */
function FetchPanel({ sources: sourcesProp, sourcesError }) {
  const sources = sourcesProp || []
  const [source, setSource] = useState('SAP-RSS')
  const [busy, setBusy] = useState(false)
  const [result, setResult] = useState(null)
  const [error, setError] = useState(null)

  const run = async () => {
    setBusy(true)
    setResult(null)
    setError(null)
    try {
      const r = await fetch('/api/fetch', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ source, limit_per_feed: 30, days_lookback: 30 }),
      })
      const body = await r.json().catch(() => null)
      if (!r.ok) throw new Error(body?.detail ? String(body.detail) : `HTTP ${r.status}`)
      setResult(body)
    } catch (e) {
      setError(e.message || String(e))
    } finally {
      setBusy(false)
    }
  }

  return (
    <section className="section">
      <Divider name="手动抓取" count={sourcesError ? '—' : sources.length ? `${sources.length} 个来源` : null} />
      {sourcesError && (
        <Failed what="来源列表" error={sourcesError} />
      )}
      <div className="actions mt-16">
        <div className="field">
          <label className="field-label" htmlFor="fetch-source">
            来源
          </label>
          <select
            id="fetch-source"
            value={source}
            disabled={sources.length === 0}
            onChange={(e) => setSource(e.target.value)}
          >
            {sources.map((s) => (
              <option key={s}>{s}</option>
            ))}
          </select>
        </div>
        <button onClick={run} disabled={busy || sources.length === 0}>
          {busy ? '抓取中…' : '开始抓取'}
        </button>
        <span className="grow" />
      </div>

      {error && (
        <div className="state state-alert mt-16">
          <strong>抓取失败。</strong> {error}
        </div>
      )}

      {result && (
        <div className="result">
          <dl>
            {result.task_id != null && (
              <>
                <dt>任务</dt>
                <dd>#{result.task_id}</dd>
              </>
            )}
            {result.fetched != null && (
              <>
                <dt>抓到</dt>
                <dd>{n(result.fetched)} 条</dd>
              </>
            )}
            {result.inserted != null && (
              <>
                <dt>新入库</dt>
                <dd>{n(result.inserted)} 条</dd>
              </>
            )}
            <dt>来源</dt>
            <dd>{result.source || source}</dd>
          </dl>
          {result.task_id != null && (
            <p className="mt-10">
              <Link to="/jobs">去「任务」页看这次抓取的进度 →</Link>
            </p>
          )}
        </div>
      )}
    </section>
  )
}
