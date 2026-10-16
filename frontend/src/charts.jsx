import { n } from './ui'

/**
 * The ruled figures of the 统计 page.
 *
 * A chart in this world is a plate in an abstracting journal: a measured
 * figure printed on paper, separated by hairlines, with its numbers written
 * out. So every figure here carries three parts —
 *
 *     fig-name   what is measured
 *     the plate  bars / columns / bins / an inked table
 *     fig-facts  the figures a reader would otherwise have to estimate
 *     fig-note   how it was counted, and what is not in it
 *
 * — and every plate is `role="img"` with a text label, the way the band's own
 * scale already is. Nothing is colour-only, nothing hides its value in a
 * tooltip, and nothing draws a bar for something that was never measured.
 */

/** One plate: its name, the drawing, the figures, and the method. */
export function Figure({ name, facts, note, children }) {
  return (
    <figure className="fig">
      <figcaption className="fig-name">{name}</figcaption>
      {children}
      {facts && facts.length > 0 && (
        <div className="page-facts fig-facts">
          {facts.map((f, i) => (
            <span key={i}>
              {f.label} <b>{f.value}</b>
            </span>
          ))}
        </div>
      )}
      {note && <p className="fig-note">{note}</p>}
    </figure>
  )
}

/** Absence, in the plate's own voice. Used where a whole block is unknown. */
export function PlateMissing({ children }) {
  return <p className="fig-note fig-missing">{children}</p>
}

/* ------------------------------------------------------------------ */
/* ranked bars — the journal's list of measured quantities             */
/* ------------------------------------------------------------------ */

/**
 * items: [{ name, value, failed?, sub? }]
 *
 * The bar is proportional to the largest item in the figure, because a bar
 * relative to the whole corpus would leave every category at 17% of a track
 * and the figure unreadable. The printed numbers carry the absolute truth:
 * the count, its share of the figure's total, and the failures when the
 * figure is about runs.
 */
/** A share of a total, never rounded away: 0.04% is not 0.0%. */
export const shareText = (s) =>
  s == null ? '—' : s > 0 && s < 0.001 ? '<0.1%' : `${(s * 100).toFixed(1)}%`

export function Bars({ items, unit = '条', label }) {
  const total = items.reduce((s, it) => s + it.value, 0)
  const max = Math.max(1, ...items.map((it) => it.value))
  const hasFail = items.some((it) => it.failed != null)
  const hasSub = items.some((it) => it.sub)

  return (
    <div
      className="bars"
      data-fail={hasFail || undefined}
      data-sub={hasSub || undefined}
      role="img"
      aria-label={label}
    >
      {items.map((it) => {
        const share = total > 0 ? it.value / total : null
        const failShare = it.failed && it.value > 0 ? Math.min(1, it.failed / it.value) : 0
        return (
          <div className="bar-row" key={it.name}>
            <span className="bar-name">
              {it.name}
              {it.sub && <span className="row-sub">{it.sub}</span>}
            </span>
            <span className="bar-track">
              {it.value > 0 && (
                <span className="bar-fill" style={{ width: `${(it.value / max) * 100}%` }}>
                  {failShare > 0 && (
                    <span className="bar-fail" style={{ width: `${failShare * 100}%` }} />
                  )}
                </span>
              )}
            </span>
            <span className="bar-num num">
              {n(it.value)}
              <span className="bar-unit">{unit}</span>
            </span>
            {hasFail && (
              // A run that did not fail is a measured zero, not an unknown:
              // 「—」 would read as "nobody knows".
              <span className="bar-fail-num num" data-state={it.failed > 0 ? 'alert' : 'absent'}>
                {n(it.failed)}
                <span className="bar-unit">失败</span>
              </span>
            )}
            <span className="bar-share num">{shareText(share)}</span>
          </div>
        )
      })}
    </div>
  )
}

/* ------------------------------------------------------------------ */
/* columns — a quantity per day, on a ruled baseline                   */
/* ------------------------------------------------------------------ */

/**
 * points: [{ key, tick?, value, failed?, now?, marked? }]
 *
 * `marked` prints the value on top of that column; a figure labels its peak
 * and its open column rather than all thirty, and the facts underneath carry
 * the totals. `now` fills the column in chrome yellow: it is still filling.
 * A day with a measured zero draws nothing — the baseline and the axis say
 * the day was counted.
 */
export function Columns({ points, height = 132, label }) {
  const max = Math.max(1, ...points.map((p) => p.value + (p.failed || 0)))
  return (
    <div className="cols" role="img" aria-label={label}>
      <div className="cols-plot" style={{ height: `${height + 18}px` }}>
        {points.map((p) => {
          const total = p.value + (p.failed || 0)
          const h = total === 0 ? 0 : Math.max(2, Math.round((total / max) * height))
          return (
            <div className="col" key={p.key} style={{ '--h': `${h}px` }} data-now={p.now || undefined}>
              <span className="col-bar">
                {p.failed > 0 && (
                  <span className="col-fail" style={{ height: `${(p.failed / total) * 100}%` }} />
                )}
              </span>
              {p.marked && <b className="col-num num">{n(total)}</b>}
            </div>
          )
        })}
      </div>
      <div className="cols-axis">
        {points.map((p) => (
          <span className="col-tick" key={p.key}>
            {p.tick || ''}
          </span>
        ))}
      </div>
    </div>
  )
}

/* ------------------------------------------------------------------ */
/* bins — the shape of one score                                       */
/* ------------------------------------------------------------------ */

/**
 * rows: [{ key, label, bins: [5], mean, median, measured, missing }]
 *
 * Five bins of 20% for each of the five scored axes, on one shared scale so
 * the rows can be compared with each other. A score that was never measured
 * has no bins at all and says so, instead of a row of zeros.
 */
export function Bins({ rows, edges, label }) {
  const max = Math.max(1, ...rows.flatMap((r) => r.bins || []))
  return (
    <div className="dist" role="img" aria-label={label}>
      {rows.map((r) => (
        <div className="dist-row" key={r.key}>
          <span className="dist-name">{r.label}</span>
          <div className="dist-bins">
            {(r.bins || []).map((v, i) => (
              <span className="bin" key={i} style={{ '--h': `${Math.round((v / max) * 56)}px` }}>
                <b className="bin-num num">{n(v)}</b>
                <span className="bin-bar" />
              </span>
            ))}
          </div>
          <span className="dist-stat">
            <span>
              均值 <b className="num">{r.mean == null ? '未评估' : r.mean.toFixed(2)}</b>
            </span>
            <span>
              中位 <b className="num">{r.median == null ? '未评估' : r.median.toFixed(2)}</b>
            </span>
          </span>
        </div>
      ))}
      {edges && (
        <div className="dist-row dist-axis">
          <span className="dist-name" />
          <div className="dist-bins">
            {edges.map((e) => (
              <span className="bin bin-edge" key={e}>
                {e}
              </span>
            ))}
          </div>
          <span className="dist-stat">分数区间</span>
        </div>
      )}
    </div>
  )
}

/* ------------------------------------------------------------------ */
/* the ink matrix — a cross-tab printed as density                     */
/* ------------------------------------------------------------------ */

/**
 * A table stays a table, so this is one: 14 categories down, 6 sources across,
 * with the marginal sums on the edges. `values[i][j]` is row i against column
 * j — the payload carries that orientation explicitly (analytics.cross_tab),
 * because the reverse draws a plausible figure with every cell misplaced.
 *
 * What makes it a plate rather than a grid of numbers is the ink: each cell is
 * printed in prussian whose density is that cell's share of the heaviest cell
 * in the figure — letterpress density for a count, the same way the band's
 * scale fills for a proportion. The number is printed on every cell, and dense
 * cells reverse to white so the figure is never colour-only.
 *
 * The ramp skips the middle band of densities on purpose: below half, the
 * plate stays light enough for black ink (>= 4.9:1); above half it jumps to
 * dark and the figure reverses to white (>= 5.5:1). A density ramp that walked
 * straight through would spend its middle at ~3:1 either way.
 */
export function InkMatrix({ rows, cols, values, label }) {
  const max = Math.max(1, ...values.flat())
  const rowTotals = values.map((row) => row.reduce((a, b) => a + b, 0))
  const colTotals = cols.map((_, c) => values.reduce((s, row) => s + row[c], 0))
  const grand = rowTotals.reduce((a, b) => a + b, 0)

  const density = (v) => {
    const share = v / max
    return share > 0.5 ? 0.7 + 0.2 * ((share - 0.5) / 0.5) : 0.06 + 0.44 * (share / 0.5)
  }

  return (
    <div className="matrix-wrap">
      <table className="matrix" aria-label={label}>
        <caption className="sr-only">{label}</caption>
        <thead>
          <tr>
            <th scope="col">分类 ＼ 来源</th>
            {cols.map((s) => (
              <th scope="col" key={s}>
                {s}
              </th>
            ))}
            <th scope="col" className="matrix-sum">
              合计
            </th>
          </tr>
        </thead>
        <tbody>
          {rows.map((cat, i) => (
            <tr key={cat}>
              <th scope="row">{cat}</th>
              {cols.map((s, j) => {
                const v = values[i][j]
                const dense = v / max > 0.5
                return (
                  <td
                    key={s}
                    className="ink"
                    data-dense={dense || undefined}
                    data-zero={v === 0 || undefined}
                    style={{ '--density': density(v).toFixed(3) }}
                  >
                    {n(v)}
                  </td>
                )
              })}
              <td className="matrix-sum num">{n(rowTotals[i])}</td>
            </tr>
          ))}
        </tbody>
        <tfoot>
          <tr>
            <th scope="row">合计</th>
            {colTotals.map((t, c) => (
              <td key={cols[c]} className="matrix-sum num">
                {n(t)}
              </td>
            ))}
            <td className="matrix-sum num">{n(grand)}</td>
          </tr>
        </tfoot>
      </table>
    </div>
  )
}
