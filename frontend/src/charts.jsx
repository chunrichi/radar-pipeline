import { n } from './ui'

/**
 * The ruled plates of the 数据 page — the station log's printed figures.
 *
 * A chart in this world is a plate in a station ledger: a measured figure
 * printed on the same paper, separated by hairlines, with its numbers written
 * out. Every figure carries three parts —
 *
 *     head   what is measured
 *     plate  bars / columns / bins / an inked cross-tab
 *     facts  the figures a reader would otherwise have to estimate
 *
 * Ink is the only material. Where a plate needs two tones it varies the
 * density of the same ink; the signal red appears only where a value is
 * live (today) or abnormal (failed), and is always a fill or a rule, never
 * body text. Nothing hides its value in a tooltip, and nothing draws a bar
 * for something that was never measured.
 */

/** A share of a total, never rounded away: 0.04% is not 0.0%. */
export const shareText = (s) =>
  s == null ? '—' : s > 0 && s < 0.001 ? '<0.1%' : `${(s * 100).toFixed(1)}%`

/* ------------------------------------------------------------------ */
/* the plate frame                                                    */
/* ------------------------------------------------------------------ */

/** One plate: its name, the drawing and the figures. */
export function Figure({ name, right, facts, label, children }) {
  return (
    <figure className="data-fig">
      <div className="data-fig-head">
        <figcaption className="data-fig-name">{name}</figcaption>
        {right != null && <span className="data-fig-right">{right}</span>}
      </div>
      <div className="data-fig-plot" role={label ? 'img' : undefined} aria-label={label}>
        {children}
      </div>
      {facts && facts.length > 0 && (
        <div className="data-facts">
          {facts.map((f, i) => (
            <span key={i} className={f.alert ? 'data-fact-alert' : undefined}>
              {f.label} <b>{f.value}</b>
            </span>
          ))}
        </div>
      )}
    </figure>
  )
}

/** Absence, in the plate's own voice. Used where a whole block is unknown. */
export function PlateMissing({ children }) {
  return <p className="data-missing">{children}</p>
}

/* ------------------------------------------------------------------ */
/* ranked bars — a measured quantity per row                          */
/* ------------------------------------------------------------------ */

/**
 * items: [{ name, value, failed?, sub? }]
 *
 * The bar is proportional to the largest item in the figure, because a bar
 * relative to the whole corpus would leave every category at a sliver of a
 * track. The printed numbers carry the absolute truth: the count, its share
 * of the figure's total, and — where the figure is about runs — the failures,
 * which are the only value drawn in the signal red.
 */
export function Bars({ items, unit = '条', label }) {
  const total = items.reduce((s, it) => s + (it.value || 0), 0)
  const max = Math.max(1, ...items.map((it) => it.value || 0))
  const hasFail = items.some((it) => it.failed != null)
  const hasSub = items.some((it) => it.sub)

  return (
    <div className="data-bars" data-fail={hasFail || undefined} role="img" aria-label={label}>
      {items.map((it) => {
        const share = total > 0 ? it.value / total : null
        const failShare = it.failed != null && it.value > 0 ? Math.min(1, it.failed / it.value) : 0
        return (
          <div className="data-bar" key={it.name}>
            <span className="data-bar-name">
              <span className="data-bar-label">{it.name}</span>
              {it.sub && <span className="data-bar-sub">{it.sub}</span>}
            </span>
            <span className="data-bar-track">
              {it.value > 0 && (
                <span className="data-bar-fill" style={{ width: `${(it.value / max) * 100}%` }}>
                  {failShare > 0 && (
                    <span className="data-bar-fail" style={{ width: `${failShare * 100}%` }} />
                  )}
                </span>
              )}
            </span>
            <span className="data-bar-num num">
              {n(it.value)}
              <span className="data-bar-unit">{unit}</span>
            </span>
            {hasFail && (
              // A run that did not fail is a measured zero, not an unknown:
              // 「—」 would read as "nobody knows".
              <span className="data-bar-failnum num" data-alert={it.failed > 0 || undefined}>
                {n(it.failed)}
                <span className="data-bar-unit">失败</span>
              </span>
            )}
            <span className="data-bar-share num">{shareText(share)}</span>
          </div>
        )
      })}
    </div>
  )
}

/* ------------------------------------------------------------------ */
/* columns — a quantity per day on a ruled baseline                   */
/* ------------------------------------------------------------------ */

/**
 * points: [{ key, tick?, value, failed?, now?, marked? }]
 *
 * `marked` prints the value above that column; a figure labels its peak and
 * its open column rather than all thirty, and the facts underneath carry the
 * totals. ink is completion, the signal red is failure — stacked in the same
 * column. A day with a measured zero draws nothing: the baseline and the axis
 * say the day was counted.
 *
 * Today is either the one live fill (`today="fill"`, a plate with no red in
 * its bars) or the 2px now-rule under the column (`today="rule"`, a plate
 * where red already means failure) — so a live column and a failed one can
 * always be told apart.
 */
export function Columns({ points, height = 132, label, today = 'fill' }) {
  const max = Math.max(1, ...points.map((p) => (p.value || 0) + (p.failed || 0)))
  return (
    <div className="data-cols" role="img" aria-label={label}>
      <div className="data-cols-plot" style={{ height: `${height + 20}px` }}>
        {points.map((p) => {
          const total = (p.value || 0) + (p.failed || 0)
          const h = total === 0 ? 0 : Math.max(2, Math.round((total / max) * height))
          return (
            <div className="data-col" key={p.key} data-today={p.now ? today : undefined}>
              {p.marked && (
                <b className="data-col-num num" data-today={p.now ? today : undefined}>
                  {n(total)}
                </b>
              )}
              <span className="data-col-bar" style={{ height: h }}>
                {p.failed > 0 && total > 0 && (
                  <span
                    className="data-col-fail"
                    style={{ height: `${(p.failed / total) * 100}%` }}
                  />
                )}
              </span>
            </div>
          )
        })}
      </div>
      <div className="data-cols-axis">
        {points.map((p) => (
          <span className="data-col-tick" key={p.key} data-today={p.now ? today : undefined}>
            {p.tick || ''}
          </span>
        ))}
      </div>
    </div>
  )
}

/* ------------------------------------------------------------------ */
/* bins — the shape of one score on five fixed bands                  */
/* ------------------------------------------------------------------ */

/**
 * rows: [{ key, label, bins: [5], mean, median, measured, missing }]
 *
 * Five bands of 20% for each scored axis, on one shared scale so the rows can
 * be compared with each other. A score that was never measured has no bins at
 * all and says 未评估, instead of a row of zeros.
 */
export function Bins({ rows, edges, label }) {
  const max = Math.max(1, ...rows.flatMap((r) => r.bins || []))
  return (
    <div className="data-bins" role="img" aria-label={label}>
      {rows.map((r) => {
        const absent = r.mean == null
        return (
          <div className="data-bins-row" key={r.key} data-absent={absent || undefined}>
            <span className="data-bins-name">{r.label}</span>
            {absent ? (
              <span className="data-bins-missing">未评估</span>
            ) : (
              <span className="data-bins-plot">
                {(r.bins || []).map((v, i) => (
                  <span
                    className="data-bin"
                    key={i}
                    style={{ '--h': `${Math.round((v / max) * 52)}px` }}
                  >
                    <b className="data-bin-num num">{n(v)}</b>
                    <span className="data-bin-bar" />
                  </span>
                ))}
              </span>
            )}
            <span className="data-bins-stats">
              <span>
                均 <b className="num">{absent ? '—' : r.mean.toFixed(2)}</b>
              </span>
              <span>
                中 <b className="num">{absent ? '—' : r.median.toFixed(2)}</b>
              </span>
            </span>
          </div>
        )
      })}
      {edges && (
        <div className="data-bins-row data-bins-axis">
          <span className="data-bins-name" />
          <span className="data-bins-plot">
            {edges.map((e) => (
              <span className="data-bin-edge" key={e}>
                {e}
              </span>
            ))}
          </span>
          <span className="data-bins-stats">分数区间</span>
        </div>
      )}
    </div>
  )
}

/* ------------------------------------------------------------------ */
/* the ink matrix — a cross-tab printed as density                    */
/* ------------------------------------------------------------------ */

/**
 * A table stays a table, so this is one: categories down, sources across,
 * with the marginal sums on the edges. `values[i][j]` is row i against
 * column j — the payload carries that orientation explicitly (analytics
 * cross_tab), because the reverse draws a plausible figure with every cell
 * misplaced.
 *
 * What makes it a plate rather than a grid of numbers is the ink: each cell is
 * printed in the same black whose density is that cell's share of the heaviest
 * cell in the figure — letterpress density for a count. The number is printed
 * on every cell, and dense cells reverse to paper white so the figure is never
 * colour-only.
 *
 * The ramp skips the middle band of densities on purpose: below half the plate
 * stays light enough for ink text; above half it jumps to dark and reverses to
 * paper (both ends clear 4.5:1). A ramp that walked straight through would
 * spend its middle at unreadable contrast.
 */
export function InkMatrix({ rows, cols, values, label, hint }) {
  const max = Math.max(1, ...values.flat())
  const rowTotals = values.map((row) => row.reduce((a, b) => a + b, 0))
  const colTotals = cols.map((_, c) => values.reduce((s, row) => s + row[c], 0))
  const grand = rowTotals.reduce((a, b) => a + b, 0)

  const density = (v) => {
    const share = v / max
    return share > 0.5 ? 0.64 + 0.24 * ((share - 0.5) / 0.5) : 0.05 + 0.2 * (share / 0.5)
  }

  return (
    <div className="data-matrix-wrap">
      {hint && <p className="data-scroll-hint">{hint}</p>}
      <div
        className="data-matrix-scroll"
        tabIndex={0}
        role="region"
        aria-label={`${label}，可横向滚动`}
      >
        <table className="data-matrix">
          <caption className="sr-only">{label}</caption>
          <thead>
            <tr>
              <th scope="col">分类 ＼ 来源</th>
              {cols.map((s) => (
                <th scope="col" key={s}>
                  {s}
                </th>
              ))}
              <th scope="col" className="data-matrix-sum">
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
                      data-dense={dense || undefined}
                      data-zero={v === 0 || undefined}
                      style={{ '--density': density(v).toFixed(3) }}
                    >
                      {n(v)}
                    </td>
                  )
                })}
                <td className="data-matrix-sum num">{n(rowTotals[i])}</td>
              </tr>
            ))}
          </tbody>
          <tfoot>
            <tr>
              <th scope="row">合计</th>
              {colTotals.map((t, c) => (
                <td key={cols[c]} className="data-matrix-sum num">
                  {n(t)}
                </td>
              ))}
              <td className="data-matrix-sum num">{n(grand)}</td>
            </tr>
          </tfoot>
        </table>
      </div>
    </div>
  )
}
