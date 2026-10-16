import { NavLink, Outlet, Link, useLocation } from 'react-router-dom'
import { useEffect, useState } from 'react'
import { useApi, n, QUOTA_KIND } from './ui'

/**
 * The shell: one prussian band carrying the navigation and the
 * pipeline's live state, over one measured column.
 *
 * Every route renders inside it — there is no separate shell for
 * reading and no separate app for the phone. The band is the
 * navigation at every width; on a phone it folds into two rows and
 * drops the facts that do not fit.
 */

const NAV = [
  { to: '/dashboard', label: '全局' },
  { to: '/stats', label: '统计' },
  { to: '/jobs', label: '任务' },
  { to: '/articles', label: '阅读' },
  { to: '/briefing', label: '早报' },
]

export default function Layout() {
  const location = useLocation()
  const sidebar = useApi('/api/sidebar', { interval: 15000 })
  const backfill = useApi('/api/backfill', { interval: 10000 })
  const quota = useApi('/api/quota', { interval: 30000 })
  // band 同时关心在跑的 + 最近一次失败，所以拉一个混合的列表。
  // 真正的「任务页」 会另起一个更详细的请求。
  const tasks = useApi('/api/tasks?limit=20', { interval: 8000 })

  const summary = sidebar.data?.summary || {}
  const taskList = Array.isArray(tasks.data) ? tasks.data : []
  const running = taskList.filter((t) => t.status === 'running')
  const bf = backfill.data
  const remainingTotal = Object.values(bf?.remaining || {}).reduce((s, v) => s + v, 0)

  // 读不到就是不知道：显示 —，不要写成「已停止」或「正常」。
  const summaryUnknown = sidebar.data == null
  const bfUnknown = bf == null
  const quotaUnknown = quota.data == null

  /**
   * 加载中与读取失败必须分开说：失败之后一直挂在「…」上，等于什么都没说。
   * 前者是 transient 的「…」，后者是诚实的「—」加一个红色状态。
   */
  const liveValue = (api, unknown, value) =>
    api.loading && !api.data ? '…' : unknown ? '—' : value
  // 求值的三个参数是立即求值，所以 bf = null 时 bf.running 仍会先 TypeError。
  // liveText 改成 thunk：调用方只在"已知"分支里调它。
  const liveText = (api, unknown, build) =>
    api.loading && !api.data ? '…' : unknown ? '—' : build()
  const liveState = (unknown, alive) => (unknown ? 'alert' : alive ? 'alive' : 'quiet')
  const liveTitle = (api, unknown) =>
    unknown && !(api.loading && !api.data) ? `读取失败：${api.error || '未知原因'}` : undefined

  /**
   * 「建议动作」 —— 根据当前状态挑出"今天最值得做的一件事"。
   * 优先级：0 紧急（额度耗尽），1 待积压够大，2 回填停了还有余量，
   * 3 跑得动但近 30 分钟刚失败过一次，null = 正常（不渲染）。静默比噪音好。
   */
  const suggest = (() => {
    if (quota.data?.exhausted) {
      return {
        to: '/jobs',
        cta: '我已充值',
        reason: 'Token Plan 额度已耗尽，新任务会被直接拒绝',
        kind: 'quota',
      }
    }
    const pending = summary.total_unclassified
    if (pending != null && pending >= 100) {
      return {
        to: '/jobs',
        cta: '触发一次分类',
        reason: `待分类 ${n(pending)} 篇，按当前规则可能滞后`,
        kind: 'pending',
      }
    }
    if (!bfUnknown && !bf.running && remainingTotal > 0) {
      return {
        to: '/jobs',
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
            to: '/jobs',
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
    if (/^\/articles\//.test(p)) return '文章'
    if (p.startsWith('/briefing/archive')) return '往期早报'
    const hit = NAV.find((x) => p.startsWith(x.to))
    return hit ? hit.label : 'Radar Pipeline'
  })()

  // 手机上滚过 band 后，一条 32px 的粘顶 ticker 代替它：页面名 + 待分类。
  // 点它回顶部，完整 band（导航 + 全部事实）就在那里。
  const [scrolled, setScrolled] = useState(false)
  useEffect(() => {
    const onScroll = () => {
      const next = window.scrollY > 140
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

      <header className="band">
        <div className="band-inner">
          <div className="band-top">
            <Link to="/dashboard" className="brand">
              Radar Pipeline
            </Link>
          </div>

          <nav className="nav" aria-label="主导航">
            {NAV.map((item) => (
              <NavLink key={item.to} to={item.to} className="nav-link">
                {item.label}
              </NavLink>
            ))}
          </nav>

          {/* 全站同一时刻只有一处告警：已在本页（如 /jobs 的额度详情）时
              不再由 band 复述一遍，行动细节就地可见。 */}
          {suggest && suggest.to !== location.pathname && (
            <Link
              to={suggest.to}
              className={`band-suggest ${suggest.kind === 'quota' ? 'band-suggest-quota' : ''}`}
              title={suggest.reason}
              role="status"
            >
              <span>{suggest.reason}</span>
              <span className="band-suggest-cta">{suggest.cta} →</span>
            </Link>
          )}

          <div className="live" role="group" aria-label="管线状态">
            <span className="live-item hide-sm">
              <span className="live-label">收录</span>
              <span
                className="live-value"
                data-state={summaryUnknown ? 'alert' : undefined}
                title={liveTitle(sidebar, summaryUnknown)}
              >
                {liveValue(sidebar, summaryUnknown, n(summary.total_articles))}
              </span>
            </span>

            <span className="live-item">
              <span className="live-label">待分类</span>
              <span
                className="live-value"
                data-state={liveState(summaryUnknown, summary.total_unclassified > 0)}
                title={liveTitle(sidebar, summaryUnknown)}
              >
                {liveValue(sidebar, summaryUnknown, n(summary.total_unclassified))}
              </span>
            </span>

            {running.length > 0 && (
              <span className="live-item">
                <span className="dot" data-alive="true" />
                <span className="live-label">在跑</span>
                <span className="live-value" data-state="alive">
                  {running.length}
                </span>
              </span>
            )}

            <span className="live-item">
              <span className="live-label">回填</span>
              <span
                className="live-value"
                data-state={liveState(bfUnknown, bf?.running)}
                title={liveTitle(backfill, bfUnknown)}
              >
                {liveText(backfill, bfUnknown, () =>
                  bf.running ? `运行中 ${bf.pid}` : '已停止',
                )}
              </span>
            </span>

            {/* Only worth the space when it is bad news — and not when the
                band-suggest cell is already shouting the same thing in
                urgent-red. The two would compete for the same row. */}
            <span
              className={`live-item ${quota.data?.exhausted && suggest?.kind !== 'quota' ? '' : 'hide-sm'}`}
            >
              <span className="live-label">Token Plan</span>
              <span
                className="live-value"
                data-state={liveState(quotaUnknown, quota.data?.exhausted)}
                title={liveTitle(quota, quotaUnknown)}
              >
                {liveText(
                  quota,
                  quotaUnknown,
                  () =>
                    quota.data?.exhausted
                      ? `已耗尽 · ${QUOTA_KIND[quota.data?.state?.kind] || quota.data?.state?.kind || '未知'}`
                      : '正常',
                )}
              </span>
            </span>
          </div>
        </div>
      </header>

      {sidebar.error && (
        <div className="band-error">
          顶部状态读取失败（{sidebar.error}）——页面其余部分仍可用。
        </div>
      )}

      {/* 粘顶 ticker：只在手机、只在滚过 band 后存在，点它回顶部。 */}
      {scrolled && (
        <button
          className="ticker"
          type="button"
          onClick={() => window.scrollTo({ top: 0, behavior: 'smooth' })}
          aria-label={`回到页面顶部 · 当前是「${pageLabel}」`}
        >
          <span className="ticker-page">{pageLabel}</span>
          <span className="ticker-facts">
            {running.length > 0 && <span className="dot" data-alive="true" aria-hidden="true" />}
            <span>
              待分类{' '}
              {summary.total_unclassified == null ? '—' : n(summary.total_unclassified)}
            </span>
          </span>
        </button>
      )}

      <main id="main" className="column" tabIndex={-1}>
        <Outlet />
      </main>
    </>
  )
}
