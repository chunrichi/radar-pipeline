import { useState } from 'react'
import { Link } from 'react-router-dom'
import {
  CURATION_REASON,
  Empty,
  Failed,
  Loading,
  PageHead,
  SCORE_ROWS,
  Section,
  day,
  full,
  n,
  stamp,
  useApi,
} from '../ui'
import { Bars, Bins, Columns, Figure, InkMatrix, PlateMissing, shareText } from '../charts'

/**
 * 站务日志 — the station's paperwork, counted.
 *
 * Seven blocks, read in the order the machine fills the corpus: what came in,
 * from where, how it was filed, how it was scored, how the runs behind it
 * went, what the ranking learned from the reader's favorites, and what was
 * taken back out. Every figure is counted from the two real stores — MySQL for
 * the corpus, SQLite for the task log — and a missing figure is stated as
 * absence rather than quietly left out.
 *
 * This is the same world as the rest of the station: studio paper, hairlines,
 * ink. A chart is a printed plate, so its numbers are written on it. Ink varies
 * in density where a plate needs two tones; the signal red appears only where a
 * value is live (today) or abnormal (a failure). Nothing is invented: a missing
 * figure is 未评估, an empty day is an empty column.
 */

const WINDOWS = [7, 30, 90]
const BIN_EDGES = ['0–20', '20–40', '40–60', '60–80', '80–100']
const SCORE_LABEL = Object.fromEntries(SCORE_ROWS.map((r) => [r.key, r.label]))
const EVENT_LABEL = {
  view: '浏览',
  open: '打开',
  star: '收藏',
  dwell: '停留',
  skip: '跳过',
}

/* The learned profile has one more axis than the five-dim distribution above:
   开发价值 is what the generic rank_score never used, so it gets a row here. */
const PREF_LABEL = Object.fromEntries(
  [...SCORE_ROWS, { key: 'development_value', label: '开发价值' }].map((r) => [
    r.key,
    r.label,
  ]),
)
const PREF_ORDER = [
  'attention_score',
  'novelty_signal',
  'topic_heat',
  'recommendation',
  'usefulness',
  'development_value',
]
const PREF_WEIGHT_SCALE = 0.4 // the bars share one scale; no weight exceeds ~0.35

const md = (iso) => (iso ? String(iso).slice(5) : '—')
const num = (v) => (v == null ? '—' : n(v))
const pctInt = (v) => (v == null ? null : Math.round(Number(v) * 100))
const sumOf = (arr, key) => arr.reduce((s, x) => s + (x[key] || 0), 0)
const signed = (v, digits = 2) =>
  v == null
    ? '—'
    : `${v > 0 ? '+' : v < 0 ? '−' : ''}${Math.abs(v).toFixed(digits)}`
const rateText = (v) => (v == null ? '—' : `${Math.round(Number(v) * 100)}%`)
const num3 = (v) => (v == null ? '—' : Number(v).toFixed(3))
const familyLabel = (family) =>
  ({ sap: 'SAP Community', vibe: 'dev.to' })[family] || family

/**
 * At most three ticks on a column plate — the first day, the peak and today —
 * and never two touching. A peak inside the first or last two columns keeps
 * its number on the facts line but drops its date, so at 90 days the peak
 * cannot run into the start date or 「今天」.
 */
const peakCanLabel = (i, days, peakDay) =>
  i >= 2 && i < days.length - 2 && days[i].day === peakDay

const tickAt = (i, days, peakDay) => {
  const last = days.length - 1
  if (i === last) return '今天'
  if (i === 0) return md(days[i].day)
  return peakCanLabel(i, days, peakDay) ? md(days[i].day) : ''
}

/** The same spacing rule decides which columns print their value on top. */
const markedAt = (i, days, peakDay) =>
  i === days.length - 1 || peakCanLabel(i, days, peakDay)

const blockError = (err, name, what, retry) =>
  err[name] ? <Failed what={what} error={err[name]} onRetry={retry} /> : null

/* ------------------------------------------------------------------ */
/* the window selector                                                */
/* ------------------------------------------------------------------ */

function WindowPicker({ days, onChange, busy }) {
  return (
    <div className="data-window">
      <span className="data-window-label" id="data-window-label">
        窗口
      </span>
      <span className="data-window-group" role="group" aria-labelledby="data-window-label">
        {WINDOWS.map((d) => (
          <button
            key={d}
            type="button"
            className="data-window-btn"
            aria-pressed={days === d}
            onClick={() => onChange(d)}
          >
            {d} 天
          </button>
        ))}
      </span>
      <span className="data-window-busy" role="status">
        {busy ? '结算中…' : ''}
      </span>
    </div>
  )
}

/** One figure in the focus band: the number first, its name beneath. */
function Focus({ label, value, alert }) {
  return (
    <span className="data-focus-item">
      <span className="data-focus-value display" data-alert={alert || undefined}>
        {value}
      </span>
      <span className="data-focus-label">{label}</span>
    </span>
  )
}

/* ------------------------------------------------------------------ */
/* the body-status strip — ink density, never colour-only             */
/* ------------------------------------------------------------------ */

function BodyStatus({ rows }) {
  const total = rows.reduce((s, r) => s + r.value, 0)
  if (!total) return <PlateMissing>正文状态没有记录。</PlateMissing>
  const label = rows.map((r) => `${r.label} ${n(r.value)}`).join('，')
  return (
    <div className="data-stack-wrap">
      <div className="data-stack" role="img" aria-label={`正文状态 ${label}`}>
        {rows.map((r) =>
          r.value > 0 ? (
            <span
              key={r.key}
              className="data-stack-seg"
              data-tone={r.tone}
              style={{ width: `${(r.value / total) * 100}%` }}
            />
          ) : null,
        )}
      </div>
      <div className="data-stack-legend">
        {rows.map((r) => (
          <div className="data-stack-row" key={r.key}>
            <span className="data-stack-swatch" data-tone={r.tone} aria-hidden="true" />
            <span className="data-stack-label">{r.label}</span>
            <span className="data-stack-num num" data-alert={r.alert || undefined}>
              {n(r.value)}
            </span>
            <span className="data-stack-share num">{shareText(r.value / total)}</span>
          </div>
        ))}
      </div>
    </div>
  )
}

/* ------------------------------------------------------------------ */
/* the page                                                           */
/* ------------------------------------------------------------------ */

export default function Data() {
  const [days, setDays] = useState(30)
  const { data, error, loading, reload } = useApi(`/api/analytics?days=${days}`, {
    interval: 120000,
  })

  if (error && !data) {
    return (
      <>
        <PageHead title="站务日志" meta="截至 — · 全库 — 条" />
        <Failed what="站务台账" error={error} onRetry={reload} />
      </>
    )
  }
  if (!data) {
    return (
      <>
        <PageHead title="站务日志" meta="截至 — · 全库 — 条" />
        <Loading>正在结算站务台账…</Loading>
      </>
    )
  }

  // The window the payload was actually counted on — never the selector's
  // value while a new window is still in flight.
  const winDays = data.window_days || days
  const c = data.corpus
  const intake = data.intake
  const sources = data.sources || []
  const categories = data.categories || []
  const matrix = data.matrix || { rows: [], cols: [], values: [] }
  const scores = data.scores || []
  const signals = data.signals
  const clusters = data.clusters
  const curation = data.curation
  const tasks = data.tasks
  const err = data.errors || {}
  const windowBusy = data.window_days != null && data.window_days !== days
  const windowFailed =
    tasks == null
      ? null
      : tasks.window_failed != null
        ? tasks.window_failed
        : sumOf(tasks.days || [], 'failed')

  // `(unclassified)` is the absence of a category, not a fifteenth one: it is
  // drawn (rows sit in it right now) but never counted as a 类.
  const namedCategories = categories.filter((x) => x.category !== '(unclassified)')
  const categoryItems = categories.map((x) => ({
    name: x.category === '(unclassified)' ? '（未分类）' : x.category,
    value: x.count,
  }))

  const signalsText = signals
    ? (signals.events || [])
        .map((e) => `${EVENT_LABEL[e.event] || e.event} ${n(e.count)}`)
        .join(' · ')
    : ''

  // ---- intake: one column per day of the window, peak and today labelled
  const shownIntake = intake?.days || []
  const intakePeak = shownIntake.reduce(
    (a, b) => (b.count > a.count ? b : a),
    shownIntake[0] || { day: '', count: 0 },
  )
  const intakePoints = shownIntake.map((d, i) => ({
    key: d.day,
    tick: tickAt(i, shownIntake, intakePeak.day),
    value: d.count,
    now: i === shownIntake.length - 1,
    marked: markedAt(i, shownIntake, intakePeak.day),
  }))

  // ---- runs: one column per day, ink for done and red for failed
  const taskDays = tasks?.days || []
  const runPeak = taskDays.reduce(
    (a, b) => {
      const t = b.done + b.failed
      return t > a.total ? { day: b.day, total: t } : a
    },
    { day: '', total: 0 },
  )
  const runPoints = taskDays.map((d, i) => ({
    key: d.day,
    tick: tickAt(i, taskDays, runPeak.day),
    value: d.done,
    failed: d.failed,
    now: i === taskDays.length - 1,
    marked: markedAt(i, taskDays, runPeak.day),
  }))
  const runShownTotal = sumOf(taskDays, 'done') + sumOf(taskDays, 'failed')

  // ---- curated rows: what is in the corpus and what is not
  const bodyRows = c
    ? [
        { key: 'ok', label: '正文正常', value: c.body_ok, tone: 'ok' },
        { key: 'gone', label: '源站已删', value: c.body_gone, tone: 'gone' },
        { key: 'nav', label: '只有导航', value: c.body_nav_only, tone: 'nav' },
        { key: 'error', label: '抓取出错', value: c.body_error, tone: 'error', alert: true },
        { key: 'untracked', label: '未记录', value: c.body_untracked, tone: 'untracked' },
      ].filter((r) => r.value != null)
    : []
  const bodyTotal = bodyRows.reduce((s, r) => s + r.value, 0)
  const reasonItems = Object.entries(curation?.by_reason || {}).map(([reason, count]) => ({
    name: CURATION_REASON[reason] || reason,
    value: count,
  }))

  return (
    <div className="wrap data-page">
      <PageHead
        title="站务日志"
        meta={
          <>
            截至 {full(data.generated_at)} · 全库 {n(c?.total)} 条
          </>
        }
        actions={<WindowPicker days={days} onChange={setDays} busy={windowBusy} />}
      />

      {error && data && (
        <p className="data-band" role="status">
          上一次刷新失败（{error}），下面仍是 {full(data.generated_at)} 的结算。
        </p>
      )}

      <div className="data-focus" role="group" aria-label="重点读数">
        <div className="data-focus-group">
          <span className="data-focus-kicker">窗口 {winDays} 天</span>
          <div className="data-focus-row">
            <Focus label="入库" value={num(intake?.window_total)} />
            <Focus label="运行" value={num(tasks?.window_total)} />
            <Focus label="失败" value={num(windowFailed)} alert={windowFailed > 0} />
          </div>
        </div>
        <div className="data-focus-group">
          <span className="data-focus-kicker">全库</span>
          <div className="data-focus-row">
            <Focus label="待分类" value={num(c?.unclassified)} />
            <Focus
              label="正文可用"
              value={
                c?.body_ok == null || !c.total
                  ? '—'
                  : `${Math.round((c.body_ok / c.total) * 100)}%`
              }
            />
            <Focus label="已下架" value={num(curation?.deleted)} />
          </div>
        </div>
      </div>

      {/* 收录 */}
      <Section title="收录" count={c ? `${n(c.total)} 条` : '—'}>
        {blockError(err, 'corpus', '语料', reload) ||
          blockError(err, 'intake', '入库时间', reload) ||
          (shownIntake.length > 0 ? (
            <>
              <Figure
                name="按日入库"
                right={intake.start ? `${intake.start} → ${intake.end}` : null}
                label={`按日入库，窗口 ${winDays} 天，共 ${n(intake.window_total)} 条`}
                facts={[
                  { label: '近 7 天', value: num(intake.last7) },
                  { label: `窗口内（${winDays} 天）`, value: num(intake.window_total) },
                  { label: '窗口峰值', value: `${n(intakePeak.count)}（${md(intakePeak.day)}）` },
                  {
                    label: '历史单日峰值',
                    value: intake.day_peak
                      ? `${n(intake.day_peak.count)}（${day(intake.day_peak.day)}）`
                      : '—',
                  },
                ]}
              >
                <Columns
                  points={intakePoints}
                  height={150}
                  label={`按日入库，${shownIntake.length} 天，共 ${n(intake.window_total)} 条，峰值 ${n(intakePeak.count)} 条`}
                />
              </Figure>

              <div className="data-readouts">
                <Readout label="有发布日期" value={num(c?.dated)} unit="条" />
                <Readout label="发布日期缺失" value={num(c?.undated)} unit="条" />
                <Readout
                  label="发布日期跨度"
                  value={c?.first_pub ? `${day(c.first_pub)} → ${day(c.last_pub)}` : '—'}
                />
                <Readout
                  label="入库跨度"
                  value={c?.first_seen ? `${day(c.first_seen)} → ${day(c.last_seen)}` : '—'}
                />
                <Readout
                  label="正文可用"
                  value={
                    c?.body_ok == null
                      ? '—'
                      : `${n(c.body_ok)}（${shareText(c.body_ok / c.total)}）`
                  }
                />
                <Readout label="源站已删" value={num(c?.body_gone)} unit="条" />
                <Readout label="抓取出错" value={num(c?.body_error)} unit="条" />
                <Readout label="正文未记录" value={num(c?.body_untracked)} unit="条" />
              </div>
            </>
          ) : (
            <PlateMissing>这个窗口里没有任何条目入库。</PlateMissing>
          ))}
      </Section>

      {/* 来源 */}
      <Section title="来源" count={sources.length > 0 ? `${sources.length} 个` : '—'}>
        {blockError(err, 'sources', '来源', reload) ||
          (sources.length > 0 ? (
            <div className="data-split">
              <div className="data-split-a">
                <Figure name="来源构成" label={`来源构成，共 ${n(c?.total)} 条`}>
                  <Bars
                    items={sources.map((s) => ({ name: s.source, value: s.total }))}
                    label={`来源构成，共 ${n(c?.total)} 条`}
                  />
                </Figure>
              </div>
              <div className="data-split-b">
                <Figure name="五维均分" right="原始分 0–1">
                  <table className="table data-table">
                    <thead>
                      <tr>
                        <th>来源</th>
                        {SCORE_ROWS.map((r) => (
                          <th className="num" key={r.key}>
                            {r.label}
                          </th>
                        ))}
                      </tr>
                    </thead>
                    <tbody>
                      {sources.map((s) => (
                        <tr key={s.source}>
                          <td data-label="来源">
                            <span className="data-source-cell">
                              <span className="data-source-name">{s.source}</span>
                              <span className="data-source-count num">{n(s.total)} 条</span>
                            </span>
                          </td>
                          {SCORE_ROWS.map((r) => {
                            const v = pctInt(s.avg?.[r.key])
                            return (
                              <td
                                className="num"
                                key={r.key}
                                data-label={r.label}
                                data-empty={v == null || undefined}
                              >
                                {v == null ? <span className="data-absent">未评估</span> : v}
                              </td>
                            )
                          })}
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </Figure>
              </div>
            </div>
          ) : (
            <PlateMissing>没有来源记录。</PlateMissing>
          ))}
      </Section>

      {/* 分类 */}
      <Section
        title="分类"
        count={categories.length > 0 ? `${namedCategories.length} 类` : '—'}
      >
        {blockError(err, 'categories', '分类', reload) ||
          (categories.length > 0 ? (
            <div className="data-split">
              <div className="data-split-a">
                <Figure
                  name="分类分布"
                  label={`分类分布，共 ${n(c?.total)} 条、${namedCategories.length} 类`}
                >
                  <Bars
                    items={categoryItems}
                    label={`分类分布，共 ${n(c?.total)} 条、${namedCategories.length} 类`}
                  />
                </Figure>

                {clusters && Object.keys(clusters).length > 0 && (
                  <div className="data-clusters">
                    <div className="data-facts">
                      <span>
                        同话题簇 <b>{n(clusters.keys)}</b>
                      </span>
                      <span>
                        只有一条 <b>{n(clusters.singles)}</b>（
                        {shareText(clusters.keys ? clusters.singles / clusters.keys : null)}）
                      </span>
                      <span>
                        最大簇 <b>{n(clusters.largest)} 条</b>
                      </span>
                      {c?.untagged > 0 && (
                        <span>
                          没有标签 <b>{n(c.untagged)} 条</b>
                        </span>
                      )}
                    </div>
                  </div>
                )}
              </div>
              <div className="data-split-b">
                {blockError(err, 'matrix', '分类 × 来源 矩阵', reload) ||
                  (matrix.rows.length > 0 ? (
                    <Figure
                      name="分类 × 来源"
                      right={`${matrix.rows.length} × ${matrix.cols.length}`}
                      label="分类 × 来源 条数矩阵"
                    >
                      <InkMatrix
                        rows={matrix.rows.map((r) =>
                          r === '(unclassified)' ? '（未分类）' : r,
                        )}
                        cols={matrix.cols}
                        values={matrix.values}
                        label="分类 × 来源 条数矩阵"
                        hint="左右滑动查看全部来源"
                      />
                    </Figure>
                  ) : (
                    <PlateMissing>没有分类 × 来源的交叉表。</PlateMissing>
                  ))}
              </div>
            </div>
          ) : (
            <PlateMissing>没有分类记录。</PlateMissing>
          ))}
      </Section>

      {/* 分数 · 运行 */}
      <div className="data-pair">
        <Section
          title="分数"
          count={scores.length > 0 ? `${scores.length} 项` : '—'}
        >
          {blockError(err, 'scores', '分数', reload) ||
            (scores.length > 0 ? (
              <>
                <Figure
                  name="五维分布"
                  right={`已评估 ${n(scores[0].measured)}`}
                  label={`五维分数分布，共 ${n(scores[0].measured)} 条已评估`}
                >
                  <Bins
                    rows={scores.map((s) => ({ ...s, label: SCORE_LABEL[s.key] || s.key }))}
                    edges={BIN_EDGES}
                    label={`五维分数分布，共 ${n(scores[0].measured)} 条已评估`}
                  />
                </Figure>

                {signals && (
                  <div className="data-signals">
                    <div className="data-readout-line">
                      <span>
                        读者事件 <b>{n(signals.total)} 次</b>
                      </span>
                      <span className="data-secondary">{signalsText}</span>
                    </div>
                    <div className="data-facts">
                      <span>
                        覆盖条目 <b>{n(signals.articles)}</b>
                      </span>
                      <span>
                        有读者分 <b>{n(signals.scored)}</b>（{shareText(signals.coverage)}）
                      </span>
                      <span>
                        会话 <b>{n(signals.sessions)}</b>
                      </span>
                      <span>
                        最早事件 <b>{full(signals.first)}</b>
                      </span>
                    </div>
                  </div>
                )}
              </>
            ) : (
              <PlateMissing>没有分数记录。</PlateMissing>
            ))}
        </Section>

        <Section
          title="运行"
          count={tasks ? `${n(tasks.total)} 次运行` : '—'}
        >
          {blockError(err, 'tasks', '运行记录', reload) ||
            (tasks ? (
              <>
                <Figure
                  name="按日运行"
                  right={loading ? '结算中…' : null}
                  label={`按日运行，窗口 ${winDays} 天，共 ${n(runShownTotal)} 次`}
                  facts={[
                    { label: `窗口内（${winDays} 天）`, value: `${num(tasks.window_total)} 次` },
                    { label: '失败', value: `${n(windowFailed)} 次`, alert: windowFailed > 0 },
                    { label: '峰值', value: `${n(runPeak.total)}（${md(runPeak.day)}）` },
                    { label: '记录起点', value: tasks.first ? full(tasks.first) : '—' },
                  ]}
                >
                  <Columns
                    points={runPoints}
                    height={120}
                    today="rule"
                    label={`按日运行，${taskDays.length} 天，共 ${n(runShownTotal)} 次`}
                  />
                </Figure>

                <Figure
                  name="按类型"
                  right="全部记录"
                  label={`按类型运行，共 ${n(tasks.total)} 次`}
                >
                  <Bars
                    items={tasks.by_kind.map((k) => ({
                      name: k.kind,
                      value: k.total,
                      failed: k.failed,
                      // The row states its own gap rather than averaging over
                      // the runs whose end stamp is missing.
                      sub:
                        k.avg_seconds == null
                          ? `${n(k.untimed)} 次无可用时长`
                          : `均 ${k.avg_seconds}s${k.untimed > 0 ? ` · ${n(k.untimed)} 次无时长` : ''}`,
                    }))}
                    unit="次"
                    label={`按类型运行，共 ${n(tasks.total)} 次`}
                  />
                </Figure>

                <div className="data-readout-line">
                  <span>
                    完成 <b>{n(tasks.done)}</b>
                  </span>
                  <span data-alert={tasks.failed > 0 || undefined}>
                    失败 <b>{n(tasks.failed)}</b>
                  </span>
                  <span>
                    失败率 <b>{shareText(tasks.failure_share)}</b>
                  </span>
                  <span>
                    在跑 <b>{n(tasks.open)}</b>
                  </span>
                  <Link className="data-link" to="/pipeline">
                    去管线页 →
                  </Link>
                </div>
              </>
            ) : (
              <PlateMissing>没有运行记录。</PlateMissing>
            ))}
        </Section>
      </div>

      {/* 偏好 */}
      <Preference />

      {/* 清洗 */}
      <Section
        title="清洗"
        count={curation ? `${n(curation.deleted)} 条下架` : '—'}
      >
        {blockError(err, 'curation', '内容整理', reload) ||
          (curation ? (
            <div className="data-split">
              <div className="data-split-a">
                <Figure name="下架原因" label={`下架 ${n(curation.deleted)} 条，按原因`}>
                  {reasonItems.length > 0 ? (
                    <Bars items={reasonItems} label={`下架 ${n(curation.deleted)} 条，按原因`} />
                  ) : (
                    <PlateMissing>没有下架记录。</PlateMissing>
                  )}
                </Figure>
                <div className="data-facts">
                  <span>
                    正文在库 <b>{num(curation.has_content)}</b>
                    {c ? `（${shareText(curation.has_content / c.total)}）` : ''}
                  </span>
                  <span>
                    拿不到原文 <b>{num(curation.missing_content)}</b>
                  </span>
                  <span>
                    可物理删除 <b>{num(curation.purgeable)}</b>
                  </span>
                  <span>
                    待恢复 <b>{num(curation.held_for_recovery)}</b>
                  </span>
                </div>
              </div>
              <div className="data-split-b">
                <Figure
                  name="正文状态"
                  right={bodyTotal > 0 ? `${n(bodyTotal)} 条` : null}
                  label={`正文状态 ${bodyRows.map((r) => `${r.label} ${n(r.value)}`).join('，')}`}
                >
                  <BodyStatus rows={bodyRows} />
                </Figure>
              </div>
            </div>
          ) : (
            <PlateMissing>没有内容整理记录。</PlateMissing>
          ))}
      </Section>

      {!c && !tasks && sources.length === 0 && (
        <Empty hint="API 没有返回任何一块数据；等一次抓取或分类跑完再看。">
          这一页还没有可统计的内容。
        </Empty>
      )}
    </div>
  )
}

/* ------------------------------------------------------------------ */
/* 偏好 — the ranking profile the last 3 days taught the station      */
/* ------------------------------------------------------------------ */

/**
 * The profile is read from /api/profile, not from /api/analytics: it is one
 * small document about the next three days, while the log above counts the last
 * window. Loading it here keeps the page's main payload unchanged.
 */
function Preference() {
  const { data, error, reload } = useApi('/api/profile', { interval: 120000 })
  const active = Boolean(data?.active)
  return (
    <Section
      title="偏好"
      count={data ? (active ? '1 份画像' : '—') : '—'}
      tools={
        data ? (
          <span className="data-pref-state" data-off={!active || undefined}>
            {active ? '已生效' : '未启用'}
          </span>
        ) : null
      }
    >
      {error && data && (
        <p className="data-band" role="status">
          上一次刷新失败（{error}），下面是 {full(data.generated_at)} 的画像。
        </p>
      )}
      {error && !data ? (
        <Failed what="偏好画像" error={error} onRetry={reload} />
      ) : !data ? (
        <Loading>正在读取偏好画像…</Loading>
      ) : active ? (
        <ActiveProfile data={data} />
      ) : (
        <InactiveProfile data={data} />
      )}
    </Section>
  )
}

function InactiveProfile({ data }) {
  return (
    <>
      <PlateMissing>{data.reason || '还没有生成偏好画像。'}</PlateMissing>
      <div className="data-facts">
        <span>
          启用阈值 <b>{n(data.min_stars)}</b> 条收藏
        </span>
        <span>
          校准周期 <b>每 3 天</b>
        </span>
        <span>当前排序仍用通用 rank_score</span>
      </div>
    </>
  )
}

function ActiveProfile({ data }) {
  const model = data.model || {}
  const stats = data.stats || {}
  const metrics = data.metrics || {}
  const weights = model.weights || {}
  const priors = model.prior_weights || {}
  const deltas = data.weight_deltas || {}
  const weightRows = PREF_ORDER.filter((key) => weights[key] != null)
  const history = data.history || []

  // Older profiles predate the ranked convenience list; build the same shape
  // from the raw affinity map so the panel still has its categories.
  const affs = data.affinity_ranked?.length
    ? data.affinity_ranked.filter((a) => a.affinity != null)
    : Object.entries(model.affinity || {}).map(([category, affinity]) => ({
        category,
        affinity,
        rate: model.affinity_detail?.categories?.[category]?.rate ?? null,
      }))
  const positive = affs.filter((a) => a.affinity > 0).slice(0, 4)
  const negative = affs.filter((a) => a.affinity < 0).slice(-3).reverse()
  const shownAffs = [...positive, ...negative]
  const maxAbs = Math.max(0.01, ...shownAffs.map((a) => Math.abs(a.affinity)))

  // A profile written by an older API may not carry the ranked list; fall back
  // to the raw map so the panel does not lose a whole section.
  const sources = data.source_affinity_ranked?.length
    ? data.source_affinity_ranked
    : Object.entries(model.source_affinity || {}).map(([family, affinity]) => ({
        family,
        label: familyLabel(family),
        affinity,
        rate: null,
      }))

  return (
    <>
      <div className="data-facts data-pref-meta">
        <span>
          上次校准 <b>{full(data.generated_at)}</b>
        </span>
        <span>
          样本 <b>{n(stats.stars)}</b> 收藏 · <b>{n(stats.negatives)}</b> 未收藏 ·{' '}
          <b>{n(stats.skips)}</b> 取消
        </span>
        <span>
          上次重算 <b>{n(metrics.personal_scores_updated)}</b> 条
        </span>
        <span>
          收藏满 <b>{n(data.min_stars)}</b> 条启用
        </span>
      </div>

      <div className="data-split data-pref-split">
        <div className="data-split-a">
          <Figure name="六维权重" right="竖线为通用基线">
            {weightRows.length > 0 ? (
              <div className="data-pref-weights">
                <div className="data-pref-w data-pref-w-head" aria-hidden="true">
                  <span>维度</span>
                  <span />
                  <span>权重</span>
                  <span>Δ</span>
                </div>
                {weightRows.map((key) => (
                  <WeightRow
                    key={key}
                    label={PREF_LABEL[key] || key}
                    weight={weights[key]}
                    prior={priors[key]}
                    delta={deltas[key] ?? weights[key] - (priors[key] ?? weights[key])}
                  />
                ))}
              </div>
            ) : (
              <PlateMissing>画像里没有权重记录。</PlateMissing>
            )}
          </Figure>

          {history.length > 0 && (
            <Figure
              name="校准记录"
              right={'最近 ' + Math.min(history.length, 3) + ' 次'}
            >
              <div className="data-pref-runs">
                <div className="data-pref-run data-pref-run-head" aria-hidden="true">
                  <span>时间</span>
                  <span>状态</span>
                  <span>样本</span>
                  <span>AUC</span>
                </div>
                {history.slice(0, 3).map((h) => (
                  <div className="data-pref-run" key={h.at}>
                    <span className="data-pref-run-at num">{stamp(h.at)}</span>
                    <span className="data-pref-run-state" data-off={!h.applied || undefined}>
                      {h.applied ? '已采纳' : '未采纳'}
                    </span>
                    <span className="data-pref-run-stars num">{n(h.stars)}</span>
                    <span className="data-pref-run-auc num">{num3(h.cv_auc)}</span>
                  </div>
                ))}
              </div>
            </Figure>
          )}
        </div>

        <div className="data-split-b">
          <Figure name="类别偏好" right="值 ∈ [−1,1] · 收藏率">
            {shownAffs.length > 0 ? (
              <div className="data-pref-affs">
                <div className="data-pref-aff data-pref-aff-head" aria-hidden="true">
                  <span>类别</span>
                  <span />
                  <span>偏好</span>
                  <span>收藏率</span>
                </div>
                {positive.map((row) => (
                  <AffinityRow key={row.category} row={row} maxAbs={maxAbs} />
                ))}
                {negative.length > 0 && <div className="data-pref-aff-break">更不偏好</div>}
                {negative.map((row) => (
                  <AffinityRow key={row.category} row={row} maxAbs={maxAbs} />
                ))}
              </div>
            ) : (
              <PlateMissing>画像里没有类别偏好记录。</PlateMissing>
            )}

            {sources.length > 0 && (
              <div className="data-pref-src">
                <span className="data-pref-src-label">来源 · 只降不升</span>
                {sources.map((s) => (
                  <span className="data-pref-src-item" key={s.family}>
                    <span className="data-pref-src-name">
                      {s.label || familyLabel(s.family)}
                    </span>
                    <span className="data-pref-src-val num">{signed(s.affinity)}</span>
                    <span className="data-pref-src-rate num">{rateText(s.rate)}</span>
                  </span>
                ))}
              </div>
            )}
          </Figure>
        </div>
      </div>

      <div className="data-readout-line">
        <span>
          5 折验证 <b>{num3(metrics.cv_auc)}</b>
        </span>
        <span>
          通用基线 <b>{num3(metrics.baseline_auc)}</b>
        </span>
        <span>
          去掉主题项 <b>{num3(metrics.cv_auc_no_boost)}</b>
        </span>
        <span className="data-secondary">每 3 天自动校准</span>
      </div>
    </>
  )
}

function WeightRow({ label, weight, prior, delta }) {
  const p = Number(weight)
  const base = Number(prior)
  const d = Number(delta ?? 0)
  return (
    <div className="data-pref-w">
      <span className="data-pref-w-label">{label}</span>
      <span className="data-pref-w-track" aria-hidden="true">
        <span
          className="data-pref-w-fill"
          style={{ width: Math.min(1, p / PREF_WEIGHT_SCALE) * 100 + '%' }}
        />
        {Number.isFinite(base) && (
          <span
            className="data-pref-w-prior"
            style={{ left: Math.min(1, base / PREF_WEIGHT_SCALE) * 100 + '%' }}
          />
        )}
      </span>
      <span className="data-pref-w-value num">{pctInt(p)}%</span>
      <span className="data-pref-w-delta num" data-zero={Math.abs(d) < 0.0005 || undefined}>
        {d > 0 ? '+' : d < 0 ? '−' : ''}
        {Math.abs(d * 100).toFixed(1)}
      </span>
    </div>
  )
}

function AffinityRow({ row, maxAbs }) {
  const v = Number(row.affinity)
  const width = Math.min(50, (Math.abs(v) / maxAbs) * 50)
  return (
    <div className="data-pref-aff" data-sign={v >= 0 ? 'pos' : 'neg'}>
      <span className="data-pref-aff-name">{row.category}</span>
      <span className="data-pref-aff-track" aria-hidden="true">
        <span className="data-pref-aff-bar" style={{ width: width + '%' }} />
      </span>
      <span className="data-pref-aff-val num">{signed(v)}</span>
      <span className="data-pref-aff-rate num">{rateText(row.rate)}</span>
    </div>
  )
}

/** One labelled figure in the totals band under the intake plate. */
function Readout({ label, value, unit }) {
  return (
    <div className="data-readout">
      <span className="data-readout-label">{label}</span>
      <span className="data-readout-value num">
        {value}
        {unit && <span className="data-readout-unit">{unit}</span>}
      </span>
    </div>
  )
}
