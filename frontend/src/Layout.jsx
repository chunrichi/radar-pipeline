import { NavLink, Outlet, Link, useLocation } from 'react-router-dom'
import { useEffect, useState } from 'react'
import { useApi, n, QUOTA_KIND } from './ui'

/**
 * The shell: one masthead carrying the station's identity, its four
 * work areas and the live signal strip. Every route renders inside it —
 * there is no second shell for the phone.
 */

const NAV = [
  { to: '/today', label: '今日' },
  { to: '/reading', label: '阅读' },
  { to: '/pipeline', label: '管线' },
  { to: '/data', label: '数据' },
]

export default function Layout() {
  const location = useLocation()
  const sidebar = useApi('/api/sidebar', { interval: 15000 })
  const backfill = useApi('/api/backfill', { interval: 10000 })
  const quota = useApi('/api/quota', { interval: 30000 })
  const tasks = useApi('/api/tasks?limit=20', { interval: 8000 })

  const summary = sidebar.data?.summary || {}
  const taskList = Array.isArray(tasks.data) ? tasks.data : []
  const running = taskList.filter((t) => t.status === 'running')
  const bf = backfill.data
  const remainingTotal = Object.values(bf?.remaining || {}).reduce((s, v) => s + v, 0)

  // A failed read is "unknown", never "stopped" or "normal".
  const summaryUnknown = sidebar.data == null
  const bfUnknown = bf == null
  const quotaUnknown = quota.data == null

  const liveValue = (api, unknown, value) =>
    api.loading && !api.data ? '…' : unknown ? '—' : value

  const liveText = (api, unknown, build) =>
    api.loading && !api.data ? '…' : unknown ? '—' : build()

  const liveState = (unknown, alive) => (unknown ? 'alert' : alive ? 'alive' : 'quiet')

  const liveTitle = (api, unknown) =>
    unknown && !(api.loading && !api.data)
      ? `读取失败：${api.error || '未知原因'}`
      : undefined

  /**
   * The one thing worth doing next. Priority: quota exhausted, a large
   * backlog, a stopped backfill with remaining bodies, a fresh failure.
   * Silence is better than noise, so nothing renders when all is well.
   */
  const suggest = (() => {
    if (quota.data?.exhausted) {
      return {
        to: '/pipeline',
        cta: '我已充值',
        reason: '额度已耗尽，新任务会被直接拒绝',
        kind: 'quota',
      }
    }
    const pending = summary.total_unclassified
    if (pending != null && pending >= 100) {
      return {
        to: '/pipeline',
        cta: '触发一次分类',
        reason: `待分类 ${n(pending)} 篇，按当前规则可能滞后`,
        kind: 'pending',
      }
    }
    if (!bfUnknown && !bf.running && remainingTotal > 0) {
      return {
        to: '/pipeline',
        cta: '开始回填',
        reason: `回填已停止，还有 ${n(remainingTotal)} 篇没追过正文`,
        kind: 'backfill',
      }
    }
    if (running.length === 0 && taskList.length > 0) {
      const lastErr = taskList.find((t) => t.status === 'error')
      if (lastErr) {
        const idleMs = Date.now() - new Date(lastErr.started_at || 0).getTime()
        if (Number.isFinite(idleMs) && idleMs < 30 * 60_000) {
          return {
            to: '/pipeline',
            cta: '查看最近一次失败',
            reason: `任务 #${lastErr.id}（${lastErr.kind}）刚失败`,
            kind: 'failed',
          }
        }
      }
    }
    return null
  })()

  const pageLabel = (() => {
    const p = location.pathname
    if (/^\/reading\//.test(p)) return '文章'
    if (p.startsWith('/today/archive')) return '往期'
    const hit = NAV.find((x) => p.startsWith(x.to))
    if (hit) return hit.label
    if (p.startsWith('/access')) return '接入'
    return '今日'
  })()

  // On the phone a 34px ticker replaces the masthead once it scrolls away.
  const [scrolled, setScrolled] = useState(false)
  useEffect(() => {
    const onScroll = () => {
      const next = window.scrollY > 160
      setScrolled((prev) => (prev === next ? prev : next))
    }
    onScroll()
    window.addEventListener('scroll', onScroll, { passive: true })
    return () => window.removeEventListener('scroll', onScroll)
  }, [])

  return (
    <>
      <a className="skip" href="#main">
        跳到正文
      </a>

      <header className="mast">
        <div className="mast-inner">
          <Link to="/today" className="brand" aria-label="Radar Pipeline · 今日">
            <span className="brand-mark" aria-hidden="true" />
            <span className="brand-name">Radar Pipeline</span>
          </Link>

          <nav className="nav" aria-label="主导航">
            {NAV.map((item) => (
              <NavLink key={item.to} to={item.to} className="nav-link">
                {item.label}
              </NavLink>
            ))}
            {/* 接入 is a utility on desktop (right of the live strip); the
                masthead utility is hidden on the phone, so it joins the nav
                row there instead of becoming unreachable. */}
            <NavLink to="/access" className="nav-link nav-access">
              接入
            </NavLink>
          </nav>

          <div className="mast-live" role="group" aria-label="管线状态">
            <span className="live-item" data-keep="true">
              <span className="live-label">待分类</span>
              <span
                className="live-value"
                data-label="待分类"
                data-state={liveState(summaryUnknown, summary.total_unclassified > 0)}
                title={liveTitle(sidebar, summaryUnknown)}
              >
                {liveValue(sidebar, summaryUnknown, n(summary.total_unclassified))}
              </span>
            </span>

            {running.length > 0 && (
              <span className="live-item" data-keep="true">
                <span className="live-dot" aria-hidden="true" />
                <span className="live-label">在跑</span>
                <span className="live-value num" data-label="在跑">
                  {running.length}
                </span>
              </span>
            )}

            <span className="live-item">
              <span className="live-label">回填</span>
              <span
                className="live-value"
                data-label="回填"
                data-state={liveState(bfUnknown, bf?.running)}
                title={liveTitle(backfill, bfUnknown)}
              >
                {liveText(backfill, bfUnknown, () =>
                  bf.running ? `运行中 ${bf.pid}` : '已停止',
                )}
              </span>
            </span>

            {quota.data?.exhausted && (
              <span className="live-item">
                <span className="live-label">额度</span>
                <span className="live-value" data-state="alert" data-label="额度">
                  已耗尽 ·{' '}
                  {QUOTA_KIND[quota.data?.state?.kind] || quota.data?.state?.kind || '未知'}
                </span>
              </span>
            )}
          </div>

          <Link to="/access" className="mast-utility">
            接入
          </Link>
        </div>
      </header>

      {sidebar.error && (
        <div className="band-error" role="status">
          <div className="band-error-inner">
            顶部状态读取失败（{sidebar.error}）—— 页面其余部分仍可用。
          </div>
        </div>
      )}

      {suggest && suggest.to !== location.pathname && (
        <div className="suggest" role="status">
          <div className="suggest-inner">
            <span className="suggest-bar" aria-hidden="true" />
            <span className="suggest-text">{suggest.reason}</span>
            <Link to={suggest.to} className="suggest-cta">
              {suggest.cta} →
            </Link>
          </div>
        </div>
      )}

      {scrolled && (
        <button
          className="ticker"
          type="button"
          onClick={() => window.scrollTo({ top: 0, behavior: 'smooth' })}
          aria-label={`回到页面顶部 · 当前是「${pageLabel}」`}
        >
          <span className="ticker-page">{pageLabel}</span>
          <span className="ticker-facts">
            {running.length > 0 && <span className="live-dot" aria-hidden="true" />}
            <span>
              待分类{' '}
              {summary.total_unclassified == null ? '—' : n(summary.total_unclassified)}
            </span>
          </span>
        </button>
      )}

      <main id="main" className="main" tabIndex={-1}>
        <Outlet />
      </main>
    </>
  )
}
