import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { Link, useLocation } from 'react-router-dom'

/**
 * Shared primitives for the rundown sheet described in styles/base.css.
 *
 * Everything that appears on more than one route lives here: the page
 * head, the section rule, the time rail, the cue-numbered segment,
 * the audio player, the score meters and the states that say "nothing
 * here" or "this failed".
 */

/* ------------------------------------------------------------------ */
/* data                                                               */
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
      // Keep the status in the message so a caller can tell a deliberate
      // 404 (the resource is gone) from a real server failure.
      if (!r.ok) {
        let detail = ''
        try {
          const body = await r.json()
          detail = body?.detail?.code || body?.detail || body?.error || ''
        } catch {
          /* body is not JSON — fall back to the status line */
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
    if (!interval) return undefined
    const t = setInterval(load, interval)
    return () => clearInterval(t)
  }, [load, interval])

  return { data, error, loading, reload: load }
}

/* ------------------------------------------------------------------ */
/* irreversible actions                                               */
/* ------------------------------------------------------------------ */

/**
 * The Second Press, wired: a destructive action arms on the first press
 * and only executes on the second. Arming expires by itself, on Escape
 * and on blur, so a stray click can never become a deletion.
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
    if (!armed) return undefined
    const onKey = (e) => {
      if (e.key === 'Escape') disarm()
    }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [armed, disarm])

  return { armed, press, disarm }
}

/* ------------------------------------------------------------------ */
/* scroll memory                                                      */
/* ------------------------------------------------------------------ */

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

/**
 * Remember where the reader was in a long list. Keyed by URL so each
 * view keeps its own position; written while scrolling, because a route
 * change swaps the DOM before an unmount cleanup can read the offset.
 */
export function useScrollMemory(key, ready = true) {
  const restored = useRef(false)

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
    window.addEventListener('pagehide', flush)
    document.addEventListener('visibilitychange', onHide)
    return () => {
      window.removeEventListener('scroll', onScroll)
      window.removeEventListener('pagehide', flush)
      document.removeEventListener('visibilitychange', onHide)
      if (frame) cancelAnimationFrame(frame)
    }
  }, [key])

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
    for (const delay of [300, 900]) timers.push(setTimeout(apply, delay))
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
/* formatting                                                         */
/* ------------------------------------------------------------------ */

export const n = (v) => (v == null ? '—' : Number(v).toLocaleString('en-US'))

/** A score as a whole percentage, or null when it was never measured. */
export const pct = (v) => (v == null ? null : Math.round(Number(v) * 100))

export const QUOTA_KIND = {
  '5h': '5 小时窗口',
  weekly: '周窗口',
  plan: '套餐用量上限',
  rate_limit: '短时限速',
}

export const CURATION_REASON = {
  placeholder: '测试/占位行',
  llm_failed: '摘要就是错误信息',
  body_failed: '原文抓取 403/404',
  no_text: '没有任何文本',
  nav_only: '正文只有导航',
  manual: '手工标记',
}

export const SCORE_ROWS = [
  { key: 'attention_score', label: '关注度' },
  { key: 'novelty_signal', label: '新颖度' },
  { key: 'topic_heat', label: '热门度' },
  { key: 'recommendation', label: '综合推荐' },
  { key: 'usefulness', label: '实际可用' },
]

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

export const TIME_ZONE = 'Asia/Shanghai'

const toDate = (v) => {
  if (v == null || v === '') return null
  const d = v instanceof Date ? v : new Date(v)
  return Number.isNaN(d.getTime()) ? null : d
}

const fmt = (opts) => new Intl.DateTimeFormat('zh-CN', { timeZone: TIME_ZONE, ...opts })

const D_DAY = fmt({ year: 'numeric', month: '2-digit', day: '2-digit' })
const D_SHORT = fmt({
  month: '2-digit',
  day: '2-digit',
  hour: '2-digit',
  minute: '2-digit',
  hour12: false,
})
const D_FULL = fmt({
  year: 'numeric',
  month: '2-digit',
  day: '2-digit',
  hour: '2-digit',
  minute: '2-digit',
  hour12: false,
})

/** 2026-10-28 */
export const day = (v) => {
  const d = toDate(v)
  return d ? D_DAY.format(d).replace(/\//g, '-') : '—'
}

/** 10-28 22:49 */
export const stamp = (v) => {
  const d = toDate(v)
  return d ? D_SHORT.format(d).replace(/\//g, '-') : '—'
}

/** 2026-10-28 22:49 */
export const full = (v) => {
  const d = toDate(v)
  return d ? D_FULL.format(d).replace(/\//g, '-') : '—'
}

export const todayLabel = () => day(new Date())
export const nowStamp = () => full(new Date())

/** A timecode for the rail: HH:MM, Beijing time. */
export const hhmm = (v) => {
  const d = toDate(v)
  if (!d) return '—'
  return new Intl.DateTimeFormat('zh-CN', {
    timeZone: TIME_ZONE,
    hour: '2-digit',
    minute: '2-digit',
    hour12: false,
  }).format(d)
}

/** m:ss for audio durations and lengths. */
export const clock = (seconds) => {
  if (seconds == null || !Number.isFinite(seconds)) return '—'
  const s = Math.max(0, Math.round(seconds))
  return `${Math.floor(s / 60)}:${String(s % 60).padStart(2, '0')}`
}

/**
 * URL for one briefing mp3, versioned by its generation time. The API
 * serves the mp3 with a one-hour cache and the date is the only path
 * component, so re-running a date would otherwise keep stale bytes.
 */
export const briefingAudioSrc = (date, generatedAt) => {
  const base = `/api/briefing/audio?date=${date}`
  if (!generatedAt) return base
  return `${base}&v=${String(generatedAt).replace(/\D/g, '')}`
}

/**
 * Glue a hard-wrapped CJK paragraph back into one sentence. A space is
 * inserted only when both sides are ASCII alphanumerics, so Chinese
 * joins seamlessly and an English word never welds itself together.
 */
export const glueLines = (a, b) =>
  /[A-Za-z0-9]$/.test(a) && /^[A-Za-z0-9]/.test(b) ? `${a} ${b}` : a + b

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

/** Markdown headings leak into stored summaries; keep the prose. */
export const stripMd = (s) =>
  String(s || '')
    .replace(/^#{1,6}\s*/gm, '')
    .replace(/\s+/g, ' ')
    .trim()

/** One order of the visible list, carried to the detail page for 上一篇/下一篇. */
export const readingPeers = (items) =>
  (Array.isArray(items) ? items : [])
    .filter((x) => x && x.id != null)
    .map((x) => ({ id: x.id, title: x.title || '' }))

/**
 * One stable id per browser, stored in localStorage: the server
 * attributes views and stars to this device without a login. It must
 * outlive the tab, or stars appear to vanish when the phone reopens.
 */
const SESSION_KEY = 'radar-session'
let memorySession = ''

export function getSessionId() {
  if (typeof window === 'undefined') return memorySession
  if (memorySession) return memorySession
  const stored =
    storageGet('localStorage', SESSION_KEY) || storageGet('sessionStorage', SESSION_KEY)
  if (stored) {
    memorySession = stored
    storageSet('localStorage', SESSION_KEY, stored)
    return stored
  }
  memorySession =
    typeof crypto !== 'undefined' && crypto.randomUUID
      ? crypto.randomUUID()
      : `${Date.now().toString(36)}-${Math.random().toString(36).slice(2)}`
  storageSet('localStorage', SESSION_KEY, memorySession)
  return memorySession
}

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
/* structure                                                          */
/* ------------------------------------------------------------------ */

/**
 * The page head: the title at display scale with nothing above it, the
 * day's facts on the same baseline, and an optional mono meta line.
 */
export function PageHead({ title, meta, facts, lede, actions }) {
  return (
    <header className="page-head">
      <div>
        <h1 className="page-title display">{title}</h1>
        {meta && <div className="page-meta">{meta}</div>}
        {lede && <p className="page-lede">{lede}</p>}
      </div>
      {facts && facts.length > 0 && (
        <div className="page-facts">
          {facts.map((f, i) => (
            <span key={i} className={f.alert ? 'alert' : undefined}>
              {f.label} <b>{f.value}</b>
            </span>
          ))}
        </div>
      )}
      {actions && <div className="page-head-actions">{actions}</div>}
    </header>
  )
}

/**
 * A section opened by a single measured rule. The heading is the
 * section's name at broadcast-label size, with its count and any
 * right-hand tools on the same baseline.
 */
export function Section({ title, count, tools, children, note, className }) {
  return (
    <section className={`section${className ? ` ${className}` : ''}`}>
      <div className="section-head">
        <h2 className="section-title">{title}</h2>
        {count != null && <span className="section-count">{count}</span>}
        <span className="section-spacer" />
        {tools}
      </div>
      <div className="section-body">{children}</div>
      {note && <p className="section-note">{note}</p>}
    </section>
  )
}

/** A stat: one large number with its mono label. */
export function Stat({ value, label, note, alert }) {
  return (
    <div className="stat">
      <span className="stat-value display" data-state={alert ? 'alert' : undefined}>
        {value}
      </span>
      <span className="stat-label">{label}</span>
      {note && <span className="stat-note">{note}</span>}
    </div>
  )
}

/* ------------------------------------------------------------------ */
/* the time rail                                                      */
/* ------------------------------------------------------------------ */

/**
 * The signature move: a hairline time axis with marked moments.
 * state = past | live | now | due | next
 *
 * orientation="row" lays the same marks left-to-right on one horizontal
 * axis — the shift's beats read as a rundown rather than a stack. The
 * grammar (7px dots, hollow now ring, mono time) is identical on both.
 */
export function Rail({ marks, label, orientation = 'column' }) {
  return (
    <div
      className="rail"
      data-orientation={orientation === 'row' ? 'row' : undefined}
      role="list"
      aria-label={label || '时间轴'}
    >
      {marks.map((m, i) => (
        <div className="rail-mark" data-state={m.state} role="listitem" key={i}>
          <div className="rail-time">{m.time}</div>
          <div className="rail-note">
            {m.title}
            {m.note && <span className="muted"> · {m.note}</span>}
          </div>
        </div>
      ))}
    </div>
  )
}

/* ------------------------------------------------------------------ */
/* audio player                                                       */
/* ------------------------------------------------------------------ */

/**
 * The day's briefing, played from the page rather than inside a browser
 * chrome: one red play square, the timecode, a hairline track with the
 * playhead, and the transcript link. Duration comes from the audio
 * itself once metadata loads; the row shows "—" until then, never a
 * fabricated estimate.
 */
export function AudioPlayer({ src, label = '播放', note }) {
  const audioRef = useRef(null)
  const [playing, setPlaying] = useState(false)
  const [elapsed, setElapsed] = useState(0)
  const [duration, setDuration] = useState(null)
  const [failed, setFailed] = useState(false)

  const toggle = () => {
    const el = audioRef.current
    if (!el) return
    if (el.paused) {
      el.play().catch(() => setFailed(true))
    } else {
      el.pause()
    }
  }

  const progress = duration ? Math.min(100, (elapsed / duration) * 100) : 0

  return (
    <div className="player">
      <audio
        ref={audioRef}
        src={src}
        preload="metadata"
        onPlay={() => setPlaying(true)}
        onPause={() => setPlaying(false)}
        onEnded={() => {
          setPlaying(false)
          setElapsed(0)
        }}
        onTimeUpdate={(e) => setElapsed(e.currentTarget.currentTime || 0)}
        onLoadedMetadata={(e) => setDuration(e.currentTarget.duration || null)}
        onError={() => setFailed(true)}
      />
      <button
        type="button"
        className="player-btn"
        onClick={toggle}
        aria-label={playing ? '暂停' : label}
        disabled={failed}
      >
        <Icon name={playing ? 'pause' : 'play'} size={12} />
      </button>
      <span className="player-time num">
        {playing || elapsed > 0 ? (
          <>
            {clock(elapsed)}
            <span className="player-total"> / {clock(duration)}</span>
          </>
        ) : (
          clock(duration)
        )}
      </span>
      <span className="player-track" aria-hidden="true">
        <span className="player-fill" style={{ width: `${progress}%` }} />
      </span>
      <span className="player-note">{failed ? '音频不可用' : note}</span>
    </div>
  )
}

/* ------------------------------------------------------------------ */
/* scores                                                             */
/* ------------------------------------------------------------------ */

/**
 * The five axes, always five rows. A score that was never measured
 * says 未评估 and draws no bar — never a zero.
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

/** A single recommendation meter used under a segment. */
export function Meter({ value, label = '推荐度' }) {
  const p = pct(value)
  return (
    <div className="meter">
      <span className="meter-track" role="img" aria-label={`${label} ${p == null ? '未评估' : p}`}>
        <span
          className="meter-fill"
          data-empty={p == null}
          style={{ width: p == null ? 0 : `${p}%` }}
        />
      </span>
    </div>
  )
}

/* ------------------------------------------------------------------ */
/* the segment — one cue on the rundown                               */
/* ------------------------------------------------------------------ */

/**
 * One cue: mono index, source line, title, summary, tags, and the
 * recommendation meter. The same component on 今日, 阅读 and 往期 so an
 * article cannot look like two different things depending on where it
 * was met. Links into 阅读's detail route.
 */
export function Segment({ article: a, index, showSummary = true, peers, peersLabel, showMeter = true }) {
  const rec = pct(a.recommendation)
  const attn = pct(a.attention_score)
  const audience = Array.isArray(a.audience_tags) ? a.audience_tags.slice(0, 3) : []
  const body = stripMd(a.summary_zh || a.summary)
  const loc = useLocation()

  // Read state arrives on every list response when the caller passed a
  // session id. Absent keys mean "unknown", not "unread".
  const hasState = 'viewed' in a || 'starred' in a
  const viewed = hasState && a.viewed === true
  const starred = hasState && a.starred === true

  const linkState = { from: loc.pathname + loc.search }
  if (Array.isArray(peers) && peers.length > 1) {
    linkState.peers = peers
    if (peersLabel) linkState.peersLabel = peersLabel
  }

  return (
    <Link
      to={`/reading/${a.id}`}
      state={linkState}
      className="seg"
      data-live={starred ? 'true' : undefined}
      data-read={viewed || undefined}
    >
      <span className="seg-cue">{String(index).padStart(2, '0')}</span>
      <span className="seg-body">
        <span className="seg-micro">
          <span>{a.source}</span>
          {a.category && <span className="tag tag-plain">{a.category}</span>}
          <span>{day(a.pub_date)}</span>
          {starred && <span className="seg-state" data-state="hot">收藏</span>}
          {viewed && <span className="seg-state" data-state="read">已读</span>}
        </span>
        <h3 className="seg-title">{a.title}</h3>
        {showSummary && body && <p className="seg-summary">{body}</p>}
        {audience.length > 0 && (
          <span className="seg-micro" style={{ marginTop: 6 }}>
            {audience.map((t) => (
              <span key={t} className="tag">
                给 {t}
              </span>
            ))}
          </span>
        )}
        <span className="seg-foot">
          <span>
            关注度 {attn == null ? <span className="muted">未评估</span> : attn}
          </span>
          {a.cluster_hint && <span>同话题 {a.cluster_hint}</span>}
          {rec != null && <span className="right">推荐 {rec}</span>}
        </span>
        {showMeter && <Meter value={a.recommendation} />}
      </span>
      <span className="seg-state">{a.score_state || ''}</span>
    </Link>
  )
}

/* ------------------------------------------------------------------ */
/* states                                                             */
/* ------------------------------------------------------------------ */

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
          <button type="button" className="linklike" onClick={onRetry}>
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
/* icons — drawn, one stroke, never a glyph from a font               */
/* ------------------------------------------------------------------ */

const ICON_PATHS = {
  play: <path d="M5 3.2v9.6L12.2 8z" fill="currentColor" stroke="none" />,
  pause: <path d="M5 3.5v9M11 3.5v9" />,
  star: (
    <path d="M8 2.7l1.6 3.3 3.6.5-2.6 2.6.6 3.7L8 11.1l-3.2 1.7.6-3.7L2.8 6.5l3.6-.5z" />
  ),
  external: <path d="M6.5 3.5H3.5v9h9V9.5M9 2.5h4.5V7M13.5 2.5L7.5 8.5" />,
  chevron: <path d="M6 3.5L10.5 8 6 12.5" />,
  down: <path d="M3.5 6L8 10.5 12.5 6" />,
  refresh: (
    <>
      <path d="M13 8a5 5 0 1 1-1.6-3.7" />
      <path d="M13 2.8v2.9h-2.9" />
    </>
  ),
  alert: (
    <>
      <path d="M8 2.8v6.4" />
      <path d="M8 12.4v.4" />
    </>
  ),
  check: <path d="M3 8.2l3.2 3.2L13 4.6" />,
  x: <path d="M4 4l8 8M12 4l-8 8" />,
  /* 精读: corner marks over a line — "read this page closely". */
  scan: (
    <>
      <path d="M2.5 5.5V3.5h2M11.5 2.5h2v2M13.5 10.5v2h-2M5 13.5H3.5v-2" />
      <path d="M4.5 8h7" />
    </>
  ),
}

export function Icon({ name, size = 14 }) {
  const path = ICON_PATHS[name]
  if (!path) return null
  return (
    <svg
      width={size}
      height={size}
      viewBox="0 0 16 16"
      fill="none"
      stroke="currentColor"
      strokeWidth={1.5}
      strokeLinecap="round"
      strokeLinejoin="round"
      aria-hidden="true"
      focusable="false"
    >
      {path}
    </svg>
  )
}

/* ------------------------------------------------------------------ */
/* clipboard                                                          */
/* ------------------------------------------------------------------ */

/** Copy text with a short "copied" confirmation owned by the caller. */
export function useCopy(timeout = 1800) {
  const [copied, setCopied] = useState('')
  const timer = useRef(null)
  useEffect(() => () => clearTimeout(timer.current), [])
  const copy = useCallback(
    async (text, key = 'default') => {
      try {
        if (navigator.clipboard?.writeText) {
          await navigator.clipboard.writeText(text)
        } else {
          const ta = document.createElement('textarea')
          ta.value = text
          ta.setAttribute('readonly', '')
          ta.style.position = 'fixed'
          ta.style.opacity = '0'
          document.body.appendChild(ta)
          ta.select()
          document.execCommand('copy')
          document.body.removeChild(ta)
        }
        setCopied(key)
        clearTimeout(timer.current)
        timer.current = setTimeout(() => setCopied(''), timeout)
        return true
      } catch {
        setCopied('')
        return false
      }
    },
    [timeout],
  )
  return { copied, copy }
}

/** A stable memo of a session id for a page. */
export function useSession() {
  return useMemo(() => getSessionId(), [])
}
