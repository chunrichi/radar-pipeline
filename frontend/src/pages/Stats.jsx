import { Link } from 'react-router-dom'
import {
  CURATION_REASON,
  Divider,
  Empty,
  Failed,
  Loading,
  PageHead,
  SCORE_ROWS,
  day,
  full,
  n,
  useApi,
} from '../ui'
import { Bars, Bins, Columns, Figure, InkMatrix, shareText } from '../charts'

/**
 * 统计 — the corpus and the machine that fills it, drawn.
 *
 * Six groups, read in the order the pipeline works: what came in, from where,
 * how it was classified, how it was scored, how the runs behind it went, and
 * what was taken back out. Every figure is counted from the two real stores —
 * MySQL for the corpus, SQLite for the task log — and each one states what it
 * excludes rather than quietly leaving it out.
 *
 * The world is the same one every other route lives in: one 760px measure,
 * hairlines, three inks, prussian structure, and chrome yellow only where
 * something is alive. A chart here is a printed plate, so its numbers are
 * written on it: a value that only exists in a tooltip does not exist.
 */

const BIN_EDGES = ['0–20', '20–40', '40–60', '60–80', '80–100']

/** 0–1 as the integer the rest of the app shows, or null when unmeasured. */
const pctInt = (v) => (v == null ? null : Math.round(Number(v) * 100))
const num = (v) => (v == null ? '—' : n(v))
const md = (iso) => (iso ? String(iso).slice(5) : '—')

/**
 * At most three ticks on a column plate — the first day, the peak and today —
 * and never two touching: the peak's date is dropped when the peak sits right
 * beside today's column, where the two labels would collide into one word.
 */
const tickAt = (i, days, peakDay) => {
  const last = days.length - 1
  if (i === last) return '今天'
  if (i === 0) return md(days[i].day)
  return days[i].day === peakDay && i < last - 1 ? md(days[i].day) : ''
}

export default function Stats() {
  const { data, error, loading, reload } = useApi('/api/analytics?days=30', { interval: 120000 })

  if (error && !data) {
    return (
      <>
        <PageHead title="统计" />
        <Failed what="统计" error={error} onRetry={reload} />
      </>
    )
  }
  if (loading && !data) {
    return (
      <>
        <PageHead title="统计" />
        <Loading />
      </>
    )
  }

  const c = data.corpus
  const intake = data.intake
  const sources = data.sources
  const categories = data.categories
  // `(unclassified)` is the absence of a category, not a fifteenth one: it is
  // drawn (rows sit in it right now) but it is never counted as a 类, or the
  // page head and the section band would disagree about the same corpus.
  const namedCategories = (categories || []).filter((x) => x.category !== '(unclassified)')
  const matrix = data.matrix
  const scores = data.scores
  const signals = data.signals
  const clusters = data.clusters
  const curation = data.curation
  const tasks = data.tasks
  const err = data.errors || {}

  // A block that failed says so where its figure would be; the rest of the
  // page still reads. `data` is a live corpus, so "unknown" is a real state.
  const blockError = (name, what) =>
    err[name] ? <Failed what={what} error={err[name]} onRetry={reload} /> : null

  // ---- intake: 30 columns, the peak and today labelled ------------------
  const intakeDays = intake?.days || []
  const winPeak = intakeDays.reduce(
    (a, b) => (b.count > a.count ? b : a),
    intakeDays[0] || { day: '', count: 0 },
  )
  const intakePoints = intakeDays.map((d, i) => ({
    key: d.day,
    tick: tickAt(i, intakeDays, winPeak.day),
    value: d.count,
    now: i === intakeDays.length - 1,
    marked: d.day === winPeak.day || i === intakeDays.length - 1,
  }))

  // ---- runs: 14 columns, completion in ink and failure in vermilion -----
  const taskDays = (tasks?.days || []).slice(-14)
  const runPeak = taskDays.reduce(
    (a, b) => {
      const t = b.done + b.failed
      return t > a.total ? { day: b.day, total: t } : a
    },
    { day: '', total: 0 },
  )
  const taskPoints = taskDays.map((d, i) => ({
    key: d.day,
    tick: tickAt(i, taskDays, runPeak.day),
    value: d.done,
    failed: d.failed,
    now: i === taskDays.length - 1,
    marked: d.day === runPeak.day,
  }))

  return (
    <>
      <PageHead
        title="统计"
        facts={[
          { label: '收录', value: num(c?.total) },
          { label: '分类', value: c ? `${n(c.categories)} 类` : '—' },
          {
            label: '正文',
            value: c?.body_ok == null ? '—' : `${Math.round((c.body_ok / c.total) * 100)}%`,
          },
          { label: '运行', value: num(tasks?.total) },
        ]}
        lede={`截至 ${full(data.generated_at)} · 语料来自 MySQL，运行记录来自 SQLite 任务表；两边各自计数，不做外推。`}
      />

      {/* 1 ── what came in */}
      <section className="section">
        <Divider
          name="收录"
          count={c ? `${n(c.total)} 条` : '—'}
          scale={
            c && c.dated != null
              ? { value: c.dated, total: c.total, label: `发布日期 ${n(c.dated)}` }
              : null
          }
        />
        {blockError('corpus', '语料') || blockError('intake', '入库时间') || (
          <>
            <Figure
              name="近 30 天入库"
              facts={[
                { label: '近 7 天', value: num(intake.last7) },
                { label: '窗口内', value: num(intake.window_total) },
                { label: '窗口峰值', value: `${n(winPeak.count)}（${md(winPeak.day)}）` },
                {
                  label: '历史单日峰值',
                  value: intake.day_peak
                    ? `${n(intake.day_peak.count)}（${day(intake.day_peak.day)}）`
                    : '—',
                },
              ]}
              note="按 created_at（写进库的时刻）计数，不是发布日期。空列是真实的一天：那天没有条目入库；最右一列是今天，还在往里写。"
            >
              <Columns
                points={intakePoints}
                label={`近 30 天入库，共 ${n(intake.window_total)} 条，峰值 ${n(winPeak.count)} 条`}
              />
            </Figure>

            <div className="fig fig-plain">
              <div className="page-facts fig-facts">
                <span>
                  全库 <b>{num(c.total)}</b>
                </span>
                <span>
                  有发布日期 <b>{num(c.dated)}</b>
                </span>
                <span>
                  发布日期缺失 <b>{num(c.undated)}</b>
                </span>
                <span>
                  发布日期跨度{' '}
                  <b>{c.first_pub ? `${day(c.first_pub)} → ${day(c.last_pub)}` : '—'}</b>
                </span>
              </div>
              <p className="fig-note">
                {c.undated > 0
                  ? `${n(c.undated)} 条没有发布日期（${Math.round((c.undated / c.total) * 100)}%），它们不进任何按天的图。`
                  : '每一条都有发布日期，按天的图覆盖全库。'}{' '}
                发布日期来自源站，入库时间来自我们自己的写入。两者不是一回事，所以这一节分开说。
              </p>
            </div>
          </>
        )}
      </section>

      {/* 2 ── where it came from */}
      <section className="section">
        <Divider
          name="来源"
          count={sources ? `${sources.length} 个` : '—'}
          scale={
            sources && sources.length > 0 && c
              ? {
                  value: sources[0].total,
                  total: c.total,
                  label: `${sources[0].source} ${shareText(sources[0].total / c.total)}`,
                }
              : null
          }
        />
        {blockError('sources', '来源') || (
          <>
            <Figure
              name="来源构成"
              note="条形按本图最大的来源等比；数字是条数，百分比是占全库的份额。"
            >
              <Bars
                items={sources.map((s) => ({ name: s.source, value: s.total }))}
                label={`来源构成，共 ${n(c?.total)} 条`}
              />
            </Figure>

            {sources.length > 0 && (
              <Figure
                name="五维均分"
                note="均分只对已评估的条目求平均；某一维从未评估过，那里就是「未评估」，不是 0。"
              >
                <table className="ruled">
                  <thead>
                    <tr>
                      <th>来源</th>
                      <th className="num">收录</th>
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
                        <td data-label="来源">{s.source}</td>
                        <td className="num" data-label="收录">
                          {n(s.total)}
                        </td>
                        {SCORE_ROWS.map((r) => {
                          const v = pctInt(s.avg?.[r.key])
                          return (
                            <td
                              className="num"
                              key={r.key}
                              data-label={r.label}
                              data-state={v == null ? 'absent' : undefined}
                            >
                              {v == null ? <span className="absent">未评估</span> : v}
                            </td>
                          )
                        })}
                      </tr>
                    ))}
                  </tbody>
                </table>
              </Figure>
            )}
          </>
        )}
      </section>

      {/* 3 ── how it was classified */}
      <section className="section">
        <Divider
          name="分类"
          count={categories ? `${namedCategories.length} 类` : '—'}
          scale={
            c && c.unclassified != null
              ? {
                  value: c.total - c.unclassified,
                  total: c.total,
                  label: c.unclassified > 0 ? `待分类 ${n(c.unclassified)}` : '全部已分类',
                }
              : null
          }
        />
        {blockError('categories', '分类') || (
          <>
            <Figure name="分类分布" note="条形按最大的分类等比；百分比是占全库的份额。">
              <Bars
                items={categories.map((x) => ({ name: x.category, value: x.count }))}
                label={`分类分布，共 ${n(c?.total)} 条、${namedCategories.length} 类`}
              />
            </Figure>
          </>
        )}

        {blockError("matrix", "分类 × 来源 矩阵") || (
          <Figure
            name="分类 × 来源"
            note={
              <>
                墨色深浅是这一格占全图最重一格的比例：印上去的密度，数字仍然写着；0
                就是这个来源确实没有这一类。{' '}
                <span className="only-sm">窄屏上这张表可以左右滑动，看完六个来源。</span>
              </>
            }
          >
            <InkMatrix
              rows={matrix.rows}
              cols={matrix.cols}
              values={matrix.values}
              label="分类 × 来源 条数矩阵"
            />
          </Figure>
        )}

        {clusters && Object.keys(clusters).length > 0 && (
          <div className="fig fig-plain">
            <div className="page-facts fig-facts">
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
            <p className="fig-note">
              同话题簇是逐字聚类的结果：{n(clusters.grouped)} 个簇装着两条以上条目，
              {n(clusters.singles)} 个簇只有它自己。库里大多数条目是独一份。
            </p>
          </div>
        )}
      </section>

      {/* 4 ── how it was scored */}
      <section className="section">
        <Divider
          name="分数"
          count={scores ? `${scores.length} 项` : '—'}
          scale={
            scores?.length > 0 && c
              ? {
                  value: scores[0].measured,
                  total: c.total,
                  label:
                    scores[0].missing > 0 ? `未评估 ${n(scores[0].missing)}` : '全部已评估',
                }
              : null
          }
        />
        {blockError('scores', '分数') || (
          scores.length > 0 && (
            <Figure
              name="五维分布"
              note="五档各占 20%；五行共用同一条高度标尺，行与行可以比。均值与中位是 0–1 的原始分数，卡片与列表里显示的是它的整数百分比。"
            >
              <Bins
                rows={scores.map((s) => ({ ...s, label: SCORE_LABEL[s.key] || s.key }))}
                edges={BIN_EDGES}
                label={`五维分数分布，共 ${n(scores[0].measured)} 条已评估`}
              />
            </Figure>
          )
        )}

        {signals && (
          <div className="fig fig-plain">
            <div className="page-facts fig-facts">
              <span>
                读者事件 <b>{n(signals.total)} 次</b>
              </span>
              {signals.events.map((e) => (
                <span key={e.event}>
                  {EVENT_LABEL[e.event] || e.event} <b>{n(e.count)}</b>
                </span>
              ))}
              <span>
                覆盖条目 <b>{n(signals.articles)}</b>
              </span>
              <span>
                有读者分 <b>{n(signals.scored)}</b>（{shareText(signals.coverage)}）
              </span>
            </div>
            <p className="fig-note">
              读者分只有你打开、停留或收藏过之后才存在，所以 {n(signals.corpus)} 条里只有{' '}
              {n(signals.scored)} 条有：它不是质量评价，缺失是正常的。最早一次事件在{' '}
              {full(signals.first)}。
            </p>
          </div>
        )}
      </section>

      {/* 5 ── the runs behind it */}
      <section className="section">
        <Divider
          name="管线"
          count={tasks ? `${n(tasks.total)} 次运行` : '—'}
          scale={
            tasks
              ? {
                  value: tasks.done,
                  total: tasks.total,
                  label: tasks.failed > 0 ? `失败 ${n(tasks.failed)}` : '没有失败',
                }
              : null
          }
        />
        {blockError('tasks', '运行记录') || (
          <>
            <Figure
              name="近 14 天运行"
              facts={[
                { label: '窗口内', value: num(tasks.window_total) },
                { label: '失败', value: `${n(tasks.failed)}（${shareText(tasks.failure_share)}）` },
                { label: '峰值', value: `${n(runPeak.total)}（${md(runPeak.day)}）` },
                {
                  label: '记录起点',
                  value: tasks.first ? full(tasks.first) : '—',
                },
              ]}
              note="墨色是完成的运行，朱红是失败的，同一列里上下相接。任务表随 v3 重建，从记录起点那天起才有行，左边的空列是「没有记录」，不是「没有跑」。"
            >
              <Columns
                points={taskPoints}
                height={110}
                label={`近 14 天运行，共 ${n(tasks.window_total)} 次`}
              />
            </Figure>

            <Figure name="按类型" note="条形按最大的类型等比；均耗时只对两端时间戳都正常的运行求平均，行下写着记不出时长的次数。">
              <Bars
                items={tasks.by_kind.map((k) => ({
                  name: k.kind,
                  value: k.total,
                  failed: k.failed,
                  // The row states its own gap rather than averaging over the
                  // runs whose end stamp is missing.
                  sub:
                    k.avg_seconds == null
                      ? `${n(k.untimed)} 次无可用时长`
                      : `均 ${k.avg_seconds}s${k.untimed > 0 ? ` · ${n(k.untimed)} 次无时长` : ''}`,
                }))}
                unit="次"
                label={`按类型运行，共 ${n(tasks.total)} 次`}
              />
            </Figure>
            <div className="fig fig-plain">
              <div className="page-facts fig-facts">
                <span>
                  完成 <b>{n(tasks.done)}</b>
                </span>
                <span>
                  失败 <b>{n(tasks.failed)}</b>
                </span>
                <span>
                  失败率 <b>{shareText(tasks.failure_share)}</b>
                </span>
                <span>
                  在跑 <b>{n(tasks.open)}</b>
                </span>
                <Link className="fact-link" to="/jobs">
                  去任务页 →
                </Link>
              </div>
            </div>
          </>
        )}
      </section>

      {/* 6 ── what was taken back out */}
      <section className="section">
        <Divider
          name="清洗"
          count={curation ? `${n(curation.deleted)} 条下架` : '—'}
          scale={
            curation && c && curation.has_content != null
              ? { value: curation.has_content, total: c.total, label: `正文 ${n(curation.has_content)}` }
              : null
          }
        />
        {blockError('curation', '内容整理') || (
          <>
            <Figure
              name="下架原因"
              note="下架是软删除：行还在库里，七天内可以恢复；这里只是原因分布。"
            >
              <Bars
                items={Object.entries(curation.by_reason || {}).map(([reason, count]) => ({
                  name: CURATION_REASON[reason] || reason,
                  value: count,
                }))}
                label={`下架 ${n(curation.deleted)} 条，按原因`}
              />
            </Figure>
            <div className="fig fig-plain">
              <div className="page-facts fig-facts">
                <span>
                  正文 <b>{num(curation.has_content)}</b>（
                  {c ? shareText(curation.has_content / c.total) : '—'}）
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
              {c?.body_ok != null && (
                <p className="fig-note">
                  正文状态：ok {n(c.body_ok)}
                  {c.body_gone != null ? ` · 源站已删 ${n(c.body_gone)}` : ''}
                  {c.body_untracked != null ? ` · 未记录 ${n(c.body_untracked)}` : ''}
                  {c.body_error ? ` · 抓取出错 ${n(c.body_error)}` : ''}
                  {c.body_nav_only ? ` · 只有导航 ${n(c.body_nav_only)}` : ''}。已经下架的行不计入全库，
                  所以它们也不在上面这串数字里。
                </p>
              )}
            </div>
          </>
        )}
      </section>

      {!c && !tasks && !sources && (
        <Empty hint="API 没有返回任何一块数据；等一次抓取或分类跑完再看。">
          这一页还没有可统计的内容。
        </Empty>
      )}
    </>
  )
}

const SCORE_LABEL = Object.fromEntries(SCORE_ROWS.map((r) => [r.key, r.label]))

const EVENT_LABEL = {
  view: '浏览',
  open: '打开',
  star: '收藏',
  dwell: '停留',
  skip: '跳过',
}
