import { useCallback, useEffect, useRef, useState } from 'react'
import { Link, useLocation } from 'react-router-dom'

/**
 * Shared primitives for the world described in styles.css.
 *
 * Everything that appears on more than one route lives here: the
 * section divider band (the signature move), the scale that sits at
 * its right end, the score block, the reading entry, and the states
 * that say "nothing here" or "this failed".
 */

/* ------------------------------------------------------------------ */
/* data                                                                */
/* ------------------------------------------------------------------ */

/** Fetch a JSON endpoint, optionally re-polling it. */
export function useApi(path, { interval = 0 } = {}) {
  const [data, setData] = useState(null)
  const [error, setError] = useState(null)
  const [loading, setLoading] = useState(true)
  const alive = useRef(true)

  const load = useCallback(async () => {
    if (!path) return
    try {
      const r = await fetch(path)
      // 把 status 留在 message 里，下游能据此把「故意 404（资源不存在）」
      // 和真服务器故障分开显示。
      if (!r.ok) {
        let detail = ''
        try {
          const body = await r.json()
          detail = body?.detail?.code || body?.detail || body?.error || ''
        } catch {
          /* body 不是 JSON，按纯文本处理 */
        }
        const msg = detail ? `HTTP ${r.status} · ${detail}` : `HTTP ${r.status}`
        throw Object.assign(new Error(msg), { status: r.status, detail })
      }
      const json = await r.json()
      if (alive.current) {
        setData(json)
        setError(null)
      }
    } catch (e) {
      if (alive.current) setError(e.message || String(e))
    } finally {
      if (alive.current) setLoading(false)
    }
  }, [path])

  useEffect(() => {
    alive.current = true
    setLoading(true)
    load()
    return () => {
      alive.current = false
    }
  }, [load])

  useEffect(() => {
    if (!interval) return
    const t = setInterval(load, interval)
    return () => clearInterval(t)
  }, [load, interval])

  return { data, error, loading, reload: load }
}

/* ------------------------------------------------------------------ */
/* irreversible actions                                                */
/* ------------------------------------------------------------------ */

/**
 * The Second Press, wired: a destructive action arms on the first press
 * and only executes on the second. Arming expires on its own, on blur and
 * on Escape, so a stray click can never become a deletion.
 *
 * `guard` ignores a second press that lands within a double-click's reach:
 * an impatient double-click must not read as confirmation. `actionRef`
 * keeps `press` stable when the caller passes a new closure each render.
 */
export function useArmedAction(action, { timeout = 4000, guard = 300 } = {}) {
  const [armed, setArmed] = useState(false)
  const armedAt = useRef(0)
  const timer = useRef(null)
  const actionRef = useRef(action)
  actionRef.current = action

  const disarm = useCallback(() => {
    clearTimeout(timer.current)
    setArmed(false)
  }, [])

  const press = useCallback(() => {
    const t = Date.now()
    if (!armed) {
      setArmed(true)
      armedAt.current = t
      clearTimeout(timer.current)
      timer.current = setTimeout(() => setArmed(false), timeout)
      return
    }
    if (t - armedAt.current < guard) return
    clearTimeout(timer.current)
    setArmed(false)
    actionRef.current()
  }, [armed, guard, timeout])

  useEffect(() => () => clearTimeout(timer.current), [])

  useEffect(() => {
    if (!armed) return
    const onKey = (e) => {
      if (e.key === 'Escape') disarm()
    }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [armed, disarm])

  return { armed, press, disarm }
}

/* ------------------------------------------------------------------ */
/* place                                                               */
/* ------------------------------------------------------------------ */

/**
 * Remember where the reader was. The list is long and it is left by opening
 * an entry; returning to the top loses the reader's place. Keyed by URL, so
 * each view keeps its own position, and only starts once the list has
 * actually rendered (an empty page is too short to scroll).
 *
 * Why the position is written *while scrolling*, not when the page unmounts:
 * a route change swaps in the next route's DOM first, and the browser clamps
 * `window.scrollY` to the (short) loading page before React runs the passive
 * unmount cleanup. The old implementation read the position there and always
 * saved `0` — the list really did come back to the top. The `scroll` event
 * fires while the list is still on screen, so its last value is the true one.
 *
 * The browser's own restoration is switched off for the same reason: it
 * fires before the SPA has grown the list back, so it can only clamp to 0.
 */
const scrollMemory = new Map()

function readScroll(key) {
  let raw = scrollMemory.get(key) ?? null
  try {
    const stored = window.sessionStorage.getItem(key)
    if (stored != null) raw = stored
  } catch {
    /* private mode: the in-memory copy still covers this tab */
  }
  if (raw == null || raw === '') return null
  const y = Number(raw)
  return Number.isFinite(y) ? y : null
}

function writeScroll(key, y) {
  const value = String(Math.max(0, Math.round(y)))
  scrollMemory.set(key, value)
  try {
    window.sessionStorage.setItem(key, value)
  } catch {
    /* the in-memory copy already keeps this tab's places */
  }
}

if (typeof window !== 'undefined' && 'scrollRestoration' in window.history) {
  try {
    window.history.scrollRestoration = 'manual'
  } catch {
    /* older browsers: the list still restores once it is tall enough */
  }
}

export function useScrollMemory(key, ready = true) {
  const restored = useRef(false)

  // A new key is a new place: allow exactly one restore for it.
  useEffect(() => {
    restored.current = false
  }, [key])

  useEffect(() => {
    if (typeof window === 'undefined') return undefined
    let frame = 0
    const remember = () => {
      frame = 0
      writeScroll(key, window.scrollY)
    }
    const onScroll = () => {
      if (!frame) frame = requestAnimationFrame(remember)
    }
    const flush = () => {
      if (frame) cancelAnimationFrame(frame)
      remember()
    }
    const onHide = () => {
      if (document.visibilityState === 'hidden') flush()
    }
    window.addEventListener('scroll', onScroll, { passive: true })
    // A tab that is closed / backgrounded never gets an unmount: keep these
    // two as the last chance to record the position (they still see the list
    // in place, unlike a route-change cleanup).
    window.addEventListener('pagehide', flush)
    document.addEventListener('visibilitychange', onHide)
    return () => {
      window.removeEventListener('scroll', onScroll)
      window.removeEventListener('pagehide', flush)
      document.removeEventListener('visibilitychange', onHide)
      // Deliberately no write here — the DOM may already be the next route.
      if (frame) cancelAnimationFrame(frame)
    }
  }, [key])

  // Restore once the list is actually tall enough to hold the position: a
  // short page would clamp the scroll and lose it again. Two frames let the
  // commit land and the browser lay the rows out; a couple of later passes
  // cover the shell's status requests, whose late reflow above the list would
  // otherwise let the browser's scroll anchoring carry the reader away from
  // the saved offset. Manual scrolling cancels the remaining passes.
  useEffect(() => {
    if (!ready || restored.current) return undefined
    restored.current = true
    const saved = readScroll(key)
    const target = saved && saved > 0 ? saved : 0
    let cancelled = false
    let touched = false
    const timers = []
    const onTouch = () => {
      touched = true
    }
    const touchOpts = { passive: true }
    window.addEventListener('wheel', onTouch, touchOpts)
    window.addEventListener('touchstart', onTouch, touchOpts)
    window.addEventListener('keydown', onTouch)
    window.addEventListener('pointerdown', onTouch)
    const apply = () => {
      if (cancelled || touched) return
      window.scrollTo(0, target)
    }
    requestAnimationFrame(() => requestAnimationFrame(apply))
    for (const delay of [300, 900]) {
      timers.push(setTimeout(apply, delay))
    }
    return () => {
      cancelled = true
      timers.forEach(clearTimeout)
      window.removeEventListener('wheel', onTouch)
      window.removeEventListener('touchstart', onTouch)
      window.removeEventListener('keydown', onTouch)
      window.removeEventListener('pointerdown', onTouch)
    }
  }, [key, ready])
}

/* ------------------------------------------------------------------ */
/* formatting                                                          */
/* ------------------------------------------------------------------ */

export const n = (v) => (v == null ? '—' : Number(v).toLocaleString('en-US'))

/** A score as a whole percentage, or null when it was never measured. */
export const pct = (v) => (v == null ? null : Math.round(Number(v) * 100))

/** Quota kinds come from the classifier's error detection; say them in Chinese. */
export const QUOTA_KIND = {
  '5h': '5 小时窗口',
  weekly: '周窗口',
  plan: '套餐用量上限',
  rate_limit: '短时限速',
}

/**
 * The curation reasons a row can carry in `delete_reason` (curation.py).
 * One map for the whole app: 任务 shows them in the cleanup panel and 统计
 * shows the same words over the same rows, so they cannot drift apart.
 */
export const CURATION_REASON = {
  placeholder: '测试/占位行',
  llm_failed: '摘要就是错误信息',
  body_failed: '原文抓取 403/404',
  no_text: '没有任何文本',
  nav_only: '正文只有导航',
  manual: '手工标记',
}

/**
 * The five scored axes, in reading order, with the one set of labels the
 * whole app uses (条目、详情、统计). `key` is the MySQL column.
 */
export const SCORE_ROWS = [
  { key: 'attention_score', label: '关注度' },
  { key: 'novelty_signal', label: '新颖度' },
  { key: 'topic_heat', label: '热门度' },
  { key: 'recommendation', label: '综合推荐' },
  { key: 'usefulness', label: '实际可用' },
]

/**
 * The 14-name category enum the classifier is asked for.
 * The corpus also carries historical drift, so this is a suggestion list,
 * not a constraint — the filter stays free text.
 */
export const CATEGORY_ENUM = [
  'AI-Agent',
  'LLM-Foundation',
  'RAG-Knowledge',
  'Integration',
  'SAP-AI',
  'SAP-ERP',
  'SAP-Platform',
  'Vibe-Coding',
  'Tutorial',
  'Best-Practice',
  'News-Update',
  'Analysis',
  'Career-Development',
  'Other',
]

/* ------------------------------------------------------------------ */
/* time — everything the user sees is 北京时间 (Asia/Shanghai)          */
/* ------------------------------------------------------------------ */

export const TIME_ZONE = 'Asia/Shanghai'

const toDate = (v) => {
  if (v == null || v === '') return null
  const d = v instanceof Date ? v : new Date(v)
  return Number.isNaN(d.getTime()) ? null : d
}

const fmt = (opts) => new Intl.DateTimeFormat('zh-CN', { timeZone: TIME_ZONE, ...opts })

const D_DAY = fmt({ year: 'numeric', month: '2-digit', day: '2-digit' })
const D_SHORT = fmt({ month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', hour12: false })
const D_FULL = fmt({
  year: 'numeric', month: '2-digit', day: '2-digit',
  hour: '2-digit', minute: '2-digit', hour12: false,
})

/** 2026-10-10 */
export const day = (v) => {
  const d = toDate(v)
  return d ? D_DAY.format(d).replace(/\//g, '-') : '—'
}

/** 10-10 22:49 */
export const stamp = (v) => {
  const d = toDate(v)
  return d ? D_SHORT.format(d).replace(/\//g, '-') : '—'
}

/** 2026-10-10 22:49 */
export const full = (v) => {
  const d = toDate(v)
  return d ? D_FULL.format(d).replace(/\//g, '-') : '—'
}

/** 期刊 dateline 全站只有一种：2026-10-15。 */
export function todayLabel() {
  return day(new Date())
}

/** Now, in Beijing time, as 2026-10-10 22:49 — never the browser's own zone. */
export const nowStamp = () => full(new Date())

/**
 * URL for one briefing mp3, versioned by its generation time.
 *
 * The API serves the mp3 with `Cache-Control: max-age=3600`, and the date is
 * the only path component — so re-running a date (manual --force, or the
 * timer regenerating today's) would keep the browser on the stale bytes, and
 * a media element that gets a mismatched cached range gives
 * "MEDIA_ELEMENT_ERROR: Format error" with no server-side cause. Folding
 * `generated_at` into the query makes each build a distinct URL.
 */
export const briefingAudioSrc = (date, generatedAt) => {
  const base = `/api/briefing/audio?date=${date}`
  if (!generatedAt) return base
  return `${base}&v=${String(generatedAt).replace(/\D/g, '')}`
}

/**
 * Glue a hard-wrapped CJK paragraph back into one sentence.
 *
 * The script comes out of the model wrapped at a fixed column, and CJK has
 * no spaces to fall back on: keeping the newlines verbatim would show a
 * paragraph chopped into ragged 34-character lines. A space is inserted
 * only when both sides are ASCII alphanumerics ("…with Claude" +
 * "Code…"), so a Chinese line joins seamlessly and an English word never
 * welds itself together.
 */
export const glueLines = (a, b) =>
  /[A-Za-z0-9]$/.test(a) && /^[A-Za-z0-9]/.test(b) ? `${a} ${b}` : a + b

/** Re-flow a model-emitted script into readable paragraphs. */
export const reflow = (text) =>
  (text || '')
    .split(/\n\s*\n/)
    .map((para) =>
      para
        .split('\n')
        .map((l) => l.trim())
        .filter(Boolean)
        .reduce((acc, line) => (acc ? glueLines(acc, line) : line), ''),
    )
    .filter(Boolean)

/**
 * One stable id per browser, stored in localStorage. Shared by every
 * reading-related API call so the server can attribute views / stars to
 * "this device" without a login. Different tabs share it (good — the user
 * really is the same person), different browsers / private windows get
 * their own (acceptable — they look like different devices to the server).
 *
 * It must outlive the tab. Storing this in sessionStorage meant that
 * closing the page — or opening the app from a bookmark / home-screen
 * icon, which is how a phone browser usually comes back — minted a brand
 * new identity, and every earlier view and star instantly belonged to
 * nobody. 收藏 is the one signal the user sets on purpose, so losing it
 * read as "the star was never saved". The server contract in
 * backend/radar/signals.py has always said localStorage; this now matches.
 *
 * A tab-scoped value written by the previous build is adopted once, so an
 * already-open tab keeps its reading history across this change.
 */
const SESSION_KEY = 'radar-session'
let memorySession = ''   // fallback when storage is unavailable (private mode)

export function getSessionId() {
  if (typeof window === 'undefined') return memorySession
  if (memorySession) return memorySession
  const stored = storageGet('localStorage', SESSION_KEY)
    || storageGet('sessionStorage', SESSION_KEY)
  if (stored) {
    memorySession = stored
    storageSet('localStorage', SESSION_KEY, stored)
    return stored
  }
  memorySession = (typeof crypto !== 'undefined' && crypto.randomUUID)
    ? crypto.randomUUID()
    : `${Date.now().toString(36)}-${Math.random().toString(36).slice(2)}`
  storageSet('localStorage', SESSION_KEY, memorySession)
  return memorySession
}

/** Storage that never throws — private mode and blocked cookies do. */
function storageGet(kind, key) {
  try {
    return window[kind].getItem(key) || ''
  } catch {
    return ''
  }
}

function storageSet(kind, key, value) {
  try {
    window[kind].setItem(key, value)
  } catch {
    /* the in-memory id still keeps this page's signals together */
  }
}

/* ------------------------------------------------------------------ */
/* structure                                                           */
/* ------------------------------------------------------------------ */

/**
 * The signature move: a full-bleed band naming a group and its count,
 * whose right end doubles as a ruled progress scale when there is
 * progress to show.
 *
 * scale = { value, total, label }  — label overrides the default
 * "done / total" readout, e.g. for a backlog.
 */
export function Divider({ name, count, scale, children }) {
  return (
    <div className="divider">
      <h2 className="divider-name">{name}</h2>
      {count != null && <span className="divider-count">{count}</span>}
      <span className="divider-spacer" />
      {children}
      {scale && <Scale {...scale} />}
    </div>
  )
}

/** The ruled scale at a band's right end. */
export function Scale({ value, total, label }) {
  const p = total > 0 ? Math.max(0, Math.min(100, (value / total) * 100)) : 0
  return (
    <span className="divider-scale">
      <span
        className="scale-track"
        role="img"
        aria-label={label ? label : `${value} / ${total}`}
      >
        <span className="scale-fill" style={{ width: `${p}%` }} />
      </span>
      <span className="scale-num">
        {label || (
          <>
            {n(value)} <strong>已分类</strong> / {n(total)}
          </>
        )}
      </span>
    </span>
  )
}

/**
 * A page heading carrying the day's facts on its baseline. Phone-lean
 * reading routes (阅读/早报) hide the facts and lede under 760px so the
 * first entry reaches the first screen — the facts stay in the DOM and
 * keep being read by screen readers via CSS hiding only.
 */
export function PageHead({ title, facts, lede, phoneLean }) {
  return (
    <header className={phoneLean ? 'page-lean' : undefined}>
      <div className="page-head">
        <h1 className="page-title">{title}</h1>
        {facts && facts.length > 0 && (
          <div className="page-facts">
            {facts.map((f, i) => (
              <span key={i}>
                {f.label} <b>{f.value}</b>
              </span>
            ))}
          </div>
        )}
      </div>
      {lede && <p className="page-lede">{lede}</p>}
    </header>
  )
}

/* ------------------------------------------------------------------ */
/* scores                                                              */
/* ------------------------------------------------------------------ */

/**
 * The five scores, always five rows. A score that was never measured
 * says 未评估 and draws no bar — it never renders as a zero.
 */
export function Scores({ article }) {
  return (
    <div className="scores">
      {SCORE_ROWS.map((r) => {
        const p = pct(article?.[r.key])
        const empty = p == null
        return (
          <div className="score" key={r.key}>
            <span className="score-label">{r.label}</span>
            <span className="score-track">
              <span
                className="score-fill"
                data-empty={empty}
                style={{ width: empty ? 0 : `${p}%` }}
              />
            </span>
            <span className="score-num" data-empty={empty}>
              {empty ? '未评估' : p}
            </span>
          </div>
        )
      })}
    </div>
  )
}

/* ------------------------------------------------------------------ */
/* entries                                                             */
/* ------------------------------------------------------------------ */

/**
 * The ordered neighbours of one entry, in the shape a detail page needs to
 * flip through the list it came from. Titles ride along so the pager can say
 * 「下一篇：《…》」 without a second request; ids alone would have made every
 * flip fetch the neighbour just to label a button.
 */
export const readingPeers = (items) =>
  (Array.isArray(items) ? items : [])
    .filter((x) => x && x.id != null)
    .map((x) => ({ id: x.id, title: x.title || '' }))

/**
 * One reading entry: number, source line, title, summary, audience,
 * and a recommendation strip. Used by 阅读, 全局状态 and 今日早报 so
 * an article looks the same wherever it is met.
 *
 * `peers` is the whole *visible* list this entry belongs to, in order. It is
 * carried in router state (not the URL) so the detail page can offer
 * 上一篇/下一篇: reading is a loop, and every trip back to the list to find the
 * next row breaks it. Omitted when a list has nothing to flip between.
 */
export function Entry({ article: a, index, showSummary = true, peers, peersLabel }) {
  const rec = pct(a.recommendation)
  const attn = pct(a.attention_score)
  const audience = Array.isArray(a.audience_tags) ? a.audience_tags.slice(0, 3) : []
  const body = a.summary_zh || a.summary
  const loc = useLocation()
  // Read state arrives on every list/feed/search response when the caller
  // passed a session id. Absent keys are treated as "unknown" rather than
  // "unread" — a server that ignored the session should not dim its results.
  const hasState = 'viewed' in a || 'starred' in a
  const viewed = hasState && a.viewed
  const starred = hasState && a.starred

  const linkState = { from: loc.pathname + loc.search }
  if (Array.isArray(peers) && peers.length > 1) {
    linkState.peers = peers
    if (peersLabel) linkState.peersLabel = peersLabel
  }

  return (
    <Link
      to={`/articles/${a.id}`}
      state={linkState}
      className="entry"
      data-read={viewed || undefined}
    >
      <div className="entry-num num">{String(index).padStart(2, '0')}</div>
      <div className="entry-body">
        <div className="entry-micro">
          <span className="src">{a.source}</span>
          {a.category && <Pill kind="cat">{a.category}</Pill>}
          <span>{day(a.pub_date)}</span>
          {starred && (
            <span className="entry-flag entry-flag-star" title="已收藏">
              <Icon name="star" /> 已收藏
            </span>
          )}
          {viewed && (
            <span className="entry-flag entry-flag-read" title="已在本设备打开过">
              已读
            </span>
          )}
        </div>

        <h3 className="entry-title">{a.title}</h3>

        {showSummary && body && <p className="entry-summary">{stripMd(body)}</p>}

        {audience.length > 0 && (
          <div className="entry-meta">
            {audience.map((t) => (
              <Pill key={t} kind="audience">
                给 {t}
              </Pill>
            ))}
          </div>
        )}

        <div className="entry-meta">
          <span>
            关注度{' '}
            {attn == null ? (
              <span className="absent">
                未评估
                <span className="sr-only">（关注度还没有评估过这一条）</span>
              </span>
            ) : (
              attn
            )}
          </span>
          {a.cluster_hint && <span title="同话题标识">同话题 {a.cluster_hint}</span>}
        </div>

        <div className="attn" data-empty={rec == null} title={rec == null ? '未评分' : `推荐度 ${rec}`}>
          <span style={{ width: rec == null ? 0 : `${rec}%` }} />
        </div>
        <div className="attn-legend">
          <span>推荐度</span>
          <span>{rec == null ? '未评估' : `${rec} / 100`}</span>
        </div>
      </div>
    </Link>
  )
}

/** Markdown headings leak into the stored summaries; keep the prose. */
function stripMd(s) {
  return String(s).replace(/^#{1,6}\s*/gm, '').replace(/\s+/g, ' ').trim()
}

export function Pill({ kind = 'cat', children, ...rest }) {
  return (
    <span className={`pill pill-${kind}`} {...rest}>
      {children}
    </span>
  )
}

/* ------------------------------------------------------------------ */
/* states                                                              */
/* ------------------------------------------------------------------ */

/** Absence, said plainly, with the one action that would fill it. */
export function Empty({ children, hint }) {
  return (
    <div className="state">
      {children}
      {hint && <span className="state-hint">{hint}</span>}
    </div>
  )
}

export function Failed({ what, error, onRetry }) {
  return (
    <div className="state state-alert">
      <strong>{what}读取失败。</strong> {error}
      {onRetry && (
        <>
          {' '}
          <button className="quiet ml-8" onClick={onRetry}>
            重试
          </button>
        </>
      )}
    </div>
  )
}

export function Loading({ children = '读取中…' }) {
  return <div className="state">{children}</div>
}

/* ------------------------------------------------------------------ */
/* icons — drawn, never a glyph from a font                            */
/* ------------------------------------------------------------------ */

export function Icon({ name, size = 14 }) {
  const common = {
    width: size,
    height: size,
    viewBox: '0 0 16 16',
    fill: 'none',
    stroke: 'currentColor',
    strokeWidth: 1.5,
    strokeLinecap: 'round',
    strokeLinejoin: 'round',
    'aria-hidden': true,
    focusable: false,
  }
  if (name === 'star') {
    return (
      <svg {...common}>
        <path d="M8 2.5l1.7 3.6 3.8.5-2.8 2.7.7 3.9L8 11.4 4.6 13.2l.7-3.9L2.5 6.6l3.8-.5z" />
      </svg>
    )
  }
  return null
}
