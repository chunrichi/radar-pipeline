import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { createPortal } from 'react-dom'
import { Icon, day, n, stamp, useArmedAction, useCopy } from './ui'

/**
 * 精读 — a close reading of one article, kept beside the text it talks about.
 *
 * The panel is a work surface, not a chat: it shows what the agent is doing
 * (read / search / write), keeps the sources it actually received, and turns
 * the validated report into a page the reader can scan in five minutes. The
 * report is cached server-side; opening again is instant, and 重新精读 is the
 * one action that spends a fresh run.
 */

const PHASES = [
  { key: 'read', label: '读全文' },
  { key: 'search', label: '按需检索' },
  { key: 'write', label: '组织成文' },
]

const VERDICTS = {
  must_read: { word: '必读', tone: 'signal', hint: '值得现在读完' },
  skim: { word: '快读', tone: 'ink', hint: '看结构就够' },
  skip: { word: '略过', tone: 'quiet', hint: '不必花时间' },
}

const STALE_REASON = {
  body_changed: '原文更新过，这份精读是旧版本。',
  prompt_changed: '精读规则升级过，这份报告用的是旧规则。',
  model_changed: '生成这份报告的模型已经换了。',
  expired: '这份精读已经过期。',
}

const ERROR_COPY = {
  quota_exhausted: {
    title: '模型额度用完了。',
    hint: '等额度窗口恢复后再来；现在仍可以读原文或先搜资料。',
  },
  llm_not_configured: {
    title: '服务器还没配模型密钥。',
    hint: '在 backend/.env 填 LLM_API_KEY，重启 radar-api 后再试。',
  },
  deepread_disabled: {
    title: '精读没有开启。',
    hint: '把 DEEPREAD_ENABLED 设为 1，重启 radar-api。',
  },
  timeout: {
    title: '精读超时了。',
    hint: '文章很长或模型正忙；重试通常会好。',
  },
  agent_failed: {
    title: '这次没读成。',
    hint: '模型返回中断；可以直接重试。',
  },
  network: {
    title: '连不上精读服务。',
    hint: '检查后端是否在运行，然后重试。',
  },
}

function hostOf(url) {
  try {
    return new URL(url).hostname.replace(/^www\./, '')
  } catch {
    return ''
  }
}

function readSSE(response, onEvent, signal) {
  if (!response.body) return Promise.reject(new Error('这个浏览器不支持流式响应。'))
  return (async () => {
    const reader = response.body.getReader()
    const decoder = new TextDecoder()
    let buffer = ''
    try {
      for (;;) {
        const { done, value } = await reader.read()
        if (done) break
        buffer += decoder.decode(value, { stream: true })
        buffer = buffer.replace(/\r\n/g, '\n')
        let cut
        while ((cut = buffer.indexOf('\n\n')) >= 0) {
          const block = buffer.slice(0, cut)
          buffer = buffer.slice(cut + 2)
          let event = 'message'
          const dataLines = []
          for (const line of block.split('\n')) {
            if (line.startsWith('event:')) event = line.slice(6).trim()
            else if (line.startsWith('data:')) dataLines.push(line.slice(5).trimStart())
          }
          if (!dataLines.length) continue
          let payload
          try {
            payload = JSON.parse(dataLines.join('\n'))
          } catch {
            continue
          }
          onEvent(event, payload)
        }
      }
    } finally {
      try {
        reader.releaseLock()
      } catch {
        /* already released by the abort */
      }
    }
  })()
}

function reportText(report, article) {
  const verdict = VERDICTS[report.verdict] || { word: report.verdict || '未判断' }
  const lines = [
    article?.title || '',
    [article?.source, article?.pub_date].filter(Boolean).join(' · '),
    '',
    `【判断】${verdict.word}${report.verdict_reason ? ` — ${report.verdict_reason}` : ''}`,
    `【一句话】${report.one_liner || ''}`,
    '',
    `【为什么读】${report.why_read || ''}`,
  ]
  if (report.outline?.length) {
    lines.push('', '【结构】')
    report.outline.forEach((item, i) => lines.push(`${String(i + 1).padStart(2, '0')} ${item.heading}：${item.summary}`))
  }
  if (report.key_points?.length) {
    lines.push('', '【核心观点】')
    report.key_points.forEach((point, i) => {
      lines.push(`${String(i + 1).padStart(2, '0')} ${point.claim}`)
      if (point.evidence) lines.push(`   原文：${point.evidence}`)
      if (point.note) lines.push(`   解读：${point.note}`)
    })
  }
  if (report.terms?.length) {
    lines.push('', '【术语】')
    report.terms.forEach((term) => lines.push(`- ${term.term}：${term.gloss}`))
  }
  if (report.caveats?.length) {
    lines.push('', '【要注意】')
    report.caveats.forEach((text) => lines.push(`- ${text}`))
  }
  if (report.actions?.length) {
    lines.push('', '【可以立即做】')
    report.actions.forEach((text, i) => lines.push(`${i + 1}. ${text}`))
  }
  if (report.questions?.length) {
    lines.push('', '【继续追问】')
    report.questions.forEach((text) => lines.push(`- ${text}`))
  }
  if (report.related?.length) {
    lines.push('', '【延伸阅读】')
    report.related.forEach((item) => lines.push(`- ${item.title} ${item.url}`))
  }
  if (report.limitations?.length) {
    lines.push('', '【这次精读的局限】')
    report.limitations.forEach((text) => lines.push(`- ${text}`))
  }
  return lines.join('\n')
}

export default function DeepReadPanel({ article, open, onClose }) {
  const [status, setStatus] = useState(null)
  const [mode, setMode] = useState('boot')
  const [report, setReport] = useState(null)
  const [meta, setMeta] = useState(null)
  const [searches, setSearches] = useState([])
  const [phase, setPhase] = useState('read')
  const [phaseLabel, setPhaseLabel] = useState('正在通读全文')
  const [readProgress, setReadProgress] = useState(null)
  const [liveSearches, setLiveSearches] = useState([])
  const [error, setError] = useState(null)
  const [busy, setBusy] = useState(false)
  const [searchQ, setSearchQ] = useState('')
  const [searchBusy, setSearchBusy] = useState(false)
  const [searchResults, setSearchResults] = useState(null)
  const [searchError, setSearchError] = useState(null)

  const abortRef = useRef(null)
  const panelRef = useRef(null)
  const closeRef = useRef(null)
  const searchInputRef = useRef(null)
  const openRef = useRef(open)
  openRef.current = open

  const { copied, copy } = useCopy()

  // Load the cached report and capability block whenever the panel opens.
  useEffect(() => {
    if (!open || !article?.id) return undefined
    let alive = true
    const id = article.id
    setMode('boot')
    setReport(null)
    setSearches([])
    setMeta(null)
    setError(null)
    setBusy(false)
    setPhase('read')
    setPhaseLabel('正在通读全文')
    setReadProgress(null)
    setLiveSearches([])
    setSearchQ('')
    setSearchResults(null)
    setSearchError(null)

    const loadCached = async () => {
      const r = await fetch(`/api/articles/${id}/deepread`)
      if (r.status === 404) return null
      if (!r.ok) throw new Error(`HTTP ${r.status}`)
      return r.json()
    }

    Promise.all([
      fetch('/api/deepread/status')
        .then((r) => (r.ok ? r.json() : null))
        .catch(() => null),
      loadCached().catch(() => null),
    ]).then(([capability, cached]) => {
      if (!alive) return
      setStatus(capability)
      if (cached?.report) {
        setReport(cached.report)
        setSearches(Array.isArray(cached.searches) ? cached.searches : [])
        setMeta(cached.meta || null)
        setMode('report')
      } else {
        setMode('idle')
      }
    })

    return () => {
      alive = false
      abortRef.current?.abort()
      abortRef.current = null
    }
  }, [open, article?.id])

  // Scroll lock while the sheet is open.
  useEffect(() => {
    if (!open) return undefined
    const previous = document.body.style.overflow
    document.body.style.overflow = 'hidden'
    return () => {
      document.body.style.overflow = previous
    }
  }, [open])

  // Focus the close button on open and hand focus back on close.
  useEffect(() => {
    if (!open) return undefined
    const previous = document.activeElement
    const timer = setTimeout(() => panelRef.current?.focus(), 30)
    return () => {
      clearTimeout(timer)
      if (previous && typeof previous.focus === 'function') previous.focus()
    }
  }, [open])

  // Esc closes; Tab stays inside the sheet.
  useEffect(() => {
    if (!open) return undefined
    const onKey = (e) => {
      if (e.key === 'Escape') {
        e.preventDefault()
        onClose()
        return
      }
      if (e.key !== 'Tab' || !panelRef.current) return
      const nodes = panelRef.current.querySelectorAll(
        'a[href], button:not([disabled]), input:not([disabled]), select, textarea, [tabindex]:not([tabindex="-1"])',
      )
      if (!nodes.length) return
      const first = nodes[0]
      const last = nodes[nodes.length - 1]
      if (e.shiftKey && document.activeElement === first) {
        e.preventDefault()
        last.focus()
      } else if (!e.shiftKey && document.activeElement === last) {
        e.preventDefault()
        first.focus()
      }
    }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [open, onClose])

  const start = useCallback(
    async (force = false) => {
      if (!article?.id || busy) return
      abortRef.current?.abort()
      const controller = new AbortController()
      abortRef.current = controller
      setBusy(true)
      setMode('running')
      setError(null)
      setReport(null)
      setSearches([])
      setMeta(null)
      setPhase('read')
      setPhaseLabel('正在通读全文')
      setReadProgress(null)
      setLiveSearches([])
      let terminal = false

      try {
        const response = await fetch(`/api/articles/${article.id}/deepread/stream`, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json', Accept: 'text/event-stream' },
          body: JSON.stringify({ force: Boolean(force) }),
          signal: controller.signal,
        })
        if (!response.ok) {
          const body = await response.json().catch(() => null)
          const detail = body?.detail
          throw Object.assign(
            new Error(
              typeof detail === 'string'
                ? detail
                : detail?.message || `HTTP ${response.status}`,
            ),
            { code: detail?.code || 'network', status: response.status },
          )
        }

        await readSSE(
          response,
          (event, data) => {
            if (event === 'meta') {
              setMeta((prev) => ({ ...(prev || {}), ...data }))
              return
            }
            if (event === 'phase') {
              setPhase(data.key || 'read')
              setPhaseLabel(data.label || '')
              return
            }
            if (event === 'tool') {
              if (data.name === 'search_web' && data.query) {
                setLiveSearches((prev) => [
                  ...prev,
                  {
                    query: data.query,
                    reason: data.reason || '',
                    status: 'running',
                    results: [],
                    error: null,
                  },
                ])
              }
              return
            }
            if (event === 'read') {
              setReadProgress(data)
              return
            }
            if (event === 'search') {
              setLiveSearches((prev) => {
                const next = prev.slice()
                let index = -1
                for (let i = next.length - 1; i >= 0; i -= 1) {
                  if (next[i].query === data.query && next[i].status === 'running') {
                    index = i
                    break
                  }
                }
                const item = {
                  query: data.query,
                  reason: data.reason || '',
                  status: data.error ? 'error' : 'done',
                  results: data.results || [],
                  error: data.error,
                  message: data.message,
                }
                if (index >= 0) next[index] = item
                else next.push(item)
                return next
              })
              return
            }
            if (event === 'report') {
              terminal = true
              setReport(data.report)
              setSearches(Array.isArray(data.searches) ? data.searches : [])
              setMeta((prev) => ({
                ...(prev || {}),
                ...(data.meta || {}),
                usage: data.usage || null,
                elapsed_ms: data.elapsed_ms || 0,
                cached: Boolean(data.cached),
              }))
              setMode('report')
              setBusy(false)
              return
            }
            if (event === 'done') {
              terminal = true
              setMeta((prev) => ({ ...(prev || {}), ...data }))
              setBusy(false)
              return
            }
            if (event === 'error') {
              terminal = true
              setError(data)
              setMode('error')
              setBusy(false)
            }
          },
          controller.signal,
        )

        if (!terminal && openRef.current) {
          setError({ code: 'network', message: '精读连接中断了。' })
          setMode('error')
          setBusy(false)
        }
      } catch (err) {
        if (err?.name === 'AbortError') return
        setError({
          code: err?.code || 'network',
          message: err?.message || '精读请求失败。',
        })
        setMode('error')
        setBusy(false)
      } finally {
        if (abortRef.current === controller) abortRef.current = null
      }
    },
    [article?.id, busy],
  )

  const stop = useCallback(() => {
    abortRef.current?.abort()
    abortRef.current = null
    setBusy(false)
    setMode(report ? 'report' : 'idle')
  }, [report])

  const rerun = useArmedAction(() => start(true), { timeout: 5000 })

  const runSearch = useCallback(
    async (e) => {
      e?.preventDefault()
      const query = searchQ.trim()
      if (!query || searchBusy) return
      setSearchBusy(true)
      setSearchError(null)
      setSearchResults(null)
      try {
        const response = await fetch('/api/deepread/search', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ query }),
        })
        const body = await response.json().catch(() => null)
        if (!response.ok) {
          const detail = body?.detail
          throw new Error(
            typeof detail === 'string' ? detail : detail?.message || `HTTP ${response.status}`,
          )
        }
        setSearchResults(Array.isArray(body?.results) ? body.results : [])
      } catch (err) {
        setSearchError(err?.message || '搜索失败，稍后再试。')
      } finally {
        setSearchBusy(false)
      }
    },
    [searchQ, searchBusy],
  )

  const suggestions = useMemo(() => {
    const seen = new Set()
    const out = []
    for (const item of searches) {
      const query = String(item?.query || '').trim()
      if (query && !seen.has(query)) {
        seen.add(query)
        out.push(query)
      }
      if (out.length >= 3) break
    }
    return out
  }, [searches])

  const copyText = useMemo(
    () => (report ? reportText(report, article) : ''),
    [report, article],
  )

  if (!open) return null

  const searchConfigured = status?.search_configured !== false
  const headerModel = meta?.model || status?.model || 'MiniMax'

  return createPortal(
    <div className="dr-layer">
      <div
        className="dr-scrim"
        onClick={(e) => {
          if (e.target === e.currentTarget) onClose()
        }}
        aria-hidden="true"
      />
      <aside
        className="dr-panel"
        role="dialog"
        aria-modal="true"
        aria-labelledby="dr-heading"
        tabIndex={-1}
        ref={panelRef}
      >
        <header className="dr-head">
          <div className="dr-heading">
            <h2 className="dr-title" id="dr-heading">
              精读
            </h2>
            <p className="dr-subtitle">{article?.title}</p>
            <p className="dr-byline">
              <span>{article?.source}</span>
              {article?.pub_date ? <span> · {day(article.pub_date)}</span> : null}
              <span className="dr-byline-model">
                {` · ${headerModel}`}
                {meta?.cached ? ' · 缓存' : ''}
              </span>
            </p>
          </div>
          <button
            type="button"
            className="dr-close"
            onClick={onClose}
            aria-label="关闭精读"
            ref={closeRef}
          >
            <Icon name="x" size={16} />
          </button>
        </header>

        <div className="dr-body">
          {mode === 'boot' && <p className="dr-boot">正在读取…</p>}

          {mode === 'idle' && (
            <Idle article={article} status={status} onStart={() => start(false)} />
          )}

          {mode === 'running' && (
            <Running
              phase={phase}
              phaseLabel={phaseLabel}
              readProgress={readProgress}
              liveSearches={liveSearches}
              article={article}
              onStop={stop}
            />
          )}

          {mode === 'report' && report && (
            <ReportView
              report={report}
              meta={meta}
              searches={searches}
              rerun={rerun}
              busy={busy}
              status={status}
              article={article}
            />
          )}

          {mode === 'error' && (
            <ErrorView
              error={error}
              onRetry={() => start(true)}
              onClose={onClose}
            />
          )}

          {(mode === 'idle' || mode === 'report') && (
            <SearchBlock
              configured={searchConfigured}
              query={searchQ}
              setQuery={setSearchQ}
              onSubmit={runSearch}
              busy={searchBusy}
              results={searchResults}
              error={searchError}
              suggestions={suggestions}
              inputRef={searchInputRef}
              article={article}
            />
          )}
        </div>

        {mode === 'report' && report && (
          <footer className="dr-foot">
            <FooterMeta meta={meta} searches={searches} />
            <div className="dr-foot-actions">
              <button
                type="button"
                className="btn btn-quiet btn-sm"
                onClick={rerun.press}
                aria-pressed={rerun.armed}
                disabled={busy}
                title={rerun.armed ? '再按一次确认重新精读（会消耗额度）' : '重新精读并覆盖缓存'}
              >
                {rerun.armed ? '再按一次确认' : '重新精读'}
              </button>
              <button type="button" className="btn btn-quiet btn-sm" onClick={() => copy(copyText, 'report')}>
                {copied === 'report' ? '已复制' : '复制全文'}
              </button>
            </div>
          </footer>
        )}
      </aside>
    </div>,
    document.body,
  )
}

/* ------------------------------------------------------------------ */

function FooterMeta({ meta, searches }) {
  if (!meta) return <p className="dr-foot-meta">精读报告</p>
  const tokens =
    meta?.usage?.input_tokens != null
      ? Number(meta.usage.input_tokens || 0) + Number(meta.usage.output_tokens || 0)
      : Number(meta.input_tokens || 0) + Number(meta.output_tokens || 0)
  const seconds = meta.elapsed_ms ? (Number(meta.elapsed_ms) / 1000).toFixed(1) : null
  const shortTokens = tokens > 1000 ? `${(tokens / 1000).toFixed(1)}k tok` : tokens ? `${tokens} tok` : null
  return (
    <p className="dr-foot-meta" title={meta.generated_at ? `生成于 ${stamp(meta.generated_at)}` : undefined}>
      <span>{meta.model || 'MiniMax'}</span>
      {shortTokens && <span>{shortTokens}</span>}
      {seconds && <span>{seconds}s</span>}
      {meta.cached && <span>缓存</span>}
      {meta.generated_at && <span className="dr-foot-extra">{stamp(meta.generated_at)}</span>}
      {searches?.length ? <span className="dr-foot-extra">检索 {searches.length} 次</span> : null}
    </p>
  )
}

function Idle({ article, status, onStart }) {
  const chars = article?.markdown_len ?? article?.content?.length ?? null
  const unavailable = status && status.available === false
  const disabled = status && status.enabled === false
  return (
    <div className="dr-intro">
      <h3 className="dr-intro-title">
        先读全文，
        <br />
        再决定要不要读。
      </h3>
      <p className="dr-intro-text">
        精读会先分块读完正文；只有原文说不清、或内容值得扩展时，才去联网检索补证。再由 MiniMax 写成一份带引用的结构化笔记。大约 30 到 90 秒。
      </p>
      <dl className="dr-facts">
        <div>
          <dt>正文</dt>
          <dd>{chars ? `${n(chars)} 字` : '未抓取'}</dd>
        </div>
        <div>
          <dt>检索</dt>
          <dd>按需 · ≤{status?.max_searches ?? 4} 次</dd>
        </div>
        <div>
          <dt>缓存</dt>
          <dd>{status?.cache_days ?? 90} 天</dd>
        </div>
      </dl>
      {unavailable && (
        <p className="dr-callout">精读运行时没有安装：服务器需要 pydantic-ai。</p>
      )}
      {disabled && (
        <p className="dr-callout">精读功能已关闭（DEEPREAD_ENABLED=0）。</p>
      )}
      {!disabled && status?.quota && (
        <p className="dr-callout">
          {status.quota.message || '模型额度已用完'}
          {status.quota.reset_at ? ` · ${stamp(status.quota.reset_at)} 后恢复` : ''}
        </p>
      )}
      {status?.search_configured === false && (
        <p className="dr-callout">未配置 DeepSeek 搜索，本次精读只基于原文。</p>
      )}
      <div className="dr-intro-actions">
        <button
          type="button"
          className="btn btn-primary btn-lg"
          onClick={onStart}
          disabled={!article || unavailable || disabled}
        >
          开始精读
        </button>
      </div>
      <p className="dr-idle-note">同一篇再打开会直接读缓存；只有「重新精读」才会再花一次额度。</p>
    </div>
  )
}

function PhaseRail({ phase, searched }) {
  // Search is optional: only add its cell once the run actually reaches it.
  const phases = PHASES.filter(
    (item) => item.key !== 'search' || searched || phase === 'search',
  )
  const active = Math.max(0, phases.findIndex((item) => item.key === phase))
  return (
    <ol className="dr-phases" aria-label="精读进度">
      {phases.map((item, index) => {
        const state = index < active ? 'done' : index === active ? 'active' : 'pending'
        return (
          <li key={item.key} data-state={state}>
            <span className="dr-phase-dot" aria-hidden="true" />
            <span>{item.label}</span>
          </li>
        )
      })}
    </ol>
  )
}

function Running({ phase, phaseLabel, readProgress, liveSearches, article, onStop }) {
  const percent =
    readProgress && readProgress.total
      ? Math.min(100, Math.round((Number(readProgress.end || 0) / Number(readProgress.total)) * 100))
      : 0
  return (
    <div className="dr-run">
      <PhaseRail phase={phase} searched={liveSearches.length > 0} />
      <p className="dr-run-label" role="status" aria-live="polite">
        <span className="dr-caret" aria-hidden="true" />
        {phaseLabel || '正在工作'}
      </p>
      <p className="dr-run-sub">{article?.title}</p>

      {readProgress && (
        <div className="dr-progress">
          <span className="dr-progress-line" aria-hidden="true">
            <span className="dr-progress-fill" style={{ width: `${percent}%` }} />
          </span>
          <span className="dr-progress-meta">
            <span>
              已读 {n(readProgress.end)} / {n(readProgress.total)} 字
            </span>
            <span>{percent}%</span>
          </span>
        </div>
      )}

      {liveSearches.length > 0 && (
        <div className="dr-live">
          <h3 className="dr-live-heading">检索</h3>
          <ol>
            {liveSearches.map((item, index) => (
              <li className="dr-live-item" key={`${item.query}-${index}`}>
                <span className="dr-live-query">
                  {item.status === 'running' ? '检索中' : item.status === 'error' ? '失败' : `${item.results.length} 条`}
                  {' · '}
                  {item.query}
                </span>
                {item.reason && <span className="dr-live-reason">{item.reason}</span>}
                {item.status === 'error' && (
                  <span className="dr-live-error">{item.message || '搜索失败，跳过这一步。'}</span>
                )}
                {item.results.slice(0, 3).map((hit) => (
                  <span className="dr-live-hit" key={hit.url || hit.title}>
                    {hit.title}
                  </span>
                ))}
              </li>
            ))}
          </ol>
        </div>
      )}

      <button type="button" className="btn btn-quiet dr-stop" onClick={onStop}>
        停止
      </button>
      <p className="dr-run-note">
        完成后会在下方展开判断、结构、核心观点与延伸阅读。
      </p>
    </div>
  )
}

function ReportView({ report, meta, searches, rerun, busy, status, article }) {
  const verdict = VERDICTS[report.verdict] || { word: report.verdict || '未判断', tone: 'ink', hint: '' }
  const stale = meta && meta.fresh === false
  return (
    <div className="dr-report">
      {stale && (
        <div className="dr-stale" role="status">
          <span>{STALE_REASON[meta.stale_reason] || '这份精读基于旧版本。'}</span>
          <button type="button" className="linklike" onClick={rerun.press} disabled={busy}>
            {rerun.armed ? '再按一次确认' : '重新精读'}
          </button>
        </div>
      )}

      <div className="dr-verdict" data-tone={verdict.tone}>
        <span className="dr-verdict-word">{verdict.word}</span>
        <p className="dr-verdict-reason">
          {report.verdict_reason}
          {verdict.hint && <span className="dr-verdict-hint">{verdict.hint}</span>}
        </p>
      </div>

      <p className="dr-oneliner">{report.one_liner}</p>

      {report.why_read && (
        <DrSection title="为什么读" id="dr-why">
          <p className="dr-prose">{report.why_read}</p>
        </DrSection>
      )}

      {report.outline?.length > 0 && (
        <DrSection title="结构" count={`${report.outline.length} 节`} id="dr-outline">
          <ol className="dr-outline">
            {report.outline.map((item, index) => (
              <li className="dr-outline-row" key={`${item.heading}-${index}`}>
                <span className="dr-num">{String(index + 1).padStart(2, '0')}</span>
                <span className="dr-outline-text">
                  <strong>{item.heading}</strong>
                  {item.summary && <span>{item.summary}</span>}
                </span>
              </li>
            ))}
          </ol>
        </DrSection>
      )}

      {report.key_points?.length > 0 && (
        <DrSection title="核心观点" count={`${report.key_points.length} 条`} id="dr-points">
          <ol className="dr-points">
            {report.key_points.map((point, index) => (
              <li key={`${point.claim}-${index}`}>
                <div className="dr-point-claim">
                  <span className="dr-num">{String(index + 1).padStart(2, '0')}</span>
                  <p>{point.claim}</p>
                </div>
                {point.evidence && <blockquote className="dr-quote">「{point.evidence}」</blockquote>}
                {point.note && <p className="dr-point-note">{point.note}</p>}
              </li>
            ))}
          </ol>
        </DrSection>
      )}

      {report.terms?.length > 0 && (
        <DrSection title="术语" count={`${report.terms.length} 个`} id="dr-terms">
          <dl className="dr-terms">
            {report.terms.map((term, index) => (
              <div className="dr-term" key={`${term.term}-${index}`}>
                <dt>{term.term}</dt>
                <dd>{term.gloss}</dd>
              </div>
            ))}
          </dl>
        </DrSection>
      )}

      {report.caveats?.length > 0 && (
        <DrSection title="要注意" count={`${report.caveats.length} 条`} id="dr-caveats">
          <ul className="dr-caveats">
            {report.caveats.map((text, index) => (
              <li key={`${text}-${index}`}>
                <span className="dr-mark" aria-hidden="true" />
                <span>{text}</span>
              </li>
            ))}
          </ul>
        </DrSection>
      )}

      {report.actions?.length > 0 && (
        <DrSection title="可以立即做" count={`${report.actions.length} 条`} id="dr-actions">
          <ol className="dr-actions">
            {report.actions.map((text, index) => (
              <li key={`${text}-${index}`}>
                <span className="dr-num">{String(index + 1).padStart(2, '0')}</span>
                <span>{text}</span>
              </li>
            ))}
          </ol>
        </DrSection>
      )}

      {report.questions?.length > 0 && (
        <DrSection title="继续追问" count={`${report.questions.length} 条`} id="dr-questions">
          <ul className="dr-questions">
            {report.questions.map((text, index) => (
              <li key={`${text}-${index}`}>{text}</li>
            ))}
          </ul>
        </DrSection>
      )}

      {report.related?.length > 0 && (
        <DrSection title="延伸阅读" count={`${report.related.length} 篇`} id="dr-related">
          <div className="dr-related-list">
            {report.related.map((item, index) => (
              <a
                className="dr-related"
                href={item.url}
                target="_blank"
                rel="noreferrer"
                key={`${item.url}-${index}`}
              >
                <span className="dr-related-top">
                  <span>{item.site || hostOf(item.url)}</span>
                  {item.date && <span>{day(item.date)}</span>}
                </span>
                <span className="dr-related-title">
                  {item.title}
                  <Icon name="external" size={12} />
                </span>
                {item.why && <span className="dr-related-why">{item.why}</span>}
              </a>
            ))}
          </div>
        </DrSection>
      )}

      <VisualSection
        key={meta?.generated_at || 'visual'}
        article={article}
        report={report}
        available={status?.visual_available}
      />

      {report.limitations?.length > 0 && (
        <DrSection title="这次精读的局限" count={`${report.limitations.length} 条`} id="dr-limits">
          <ul className="dr-limits">
            {report.limitations.map((text, index) => (
              <li key={`${text}-${index}`}>{text}</li>
            ))}
          </ul>
        </DrSection>
      )}

      {searches?.length > 0 && <SearchLog searches={searches} />}
    </div>
  )
}

function VisualSection({ article, report, available }) {
  const [busy, setBusy] = useState(false)
  const [url, setUrl] = useState('')
  const [note, setNote] = useState('')
  const [error, setError] = useState('')
  const worth = (report?.outline?.length || 0) >= 3 || (report?.key_points?.length || 0) >= 3

  if (!available || !worth || !article?.id) return null

  const generate = async () => {
    if (busy) return
    // Open the tab inside the click gesture; point it at the file after render.
    const tab = window.open('about:blank', '_blank')
    setBusy(true)
    setError('')
    setNote('')
    try {
      const response = await fetch(`/api/articles/${article.id}/deepread/visual`, {
        method: 'POST',
      })
      const body = await response.json().catch(() => null)
      if (!response.ok) {
        const detail = body?.detail
        throw new Error(
          typeof detail === 'string' ? detail : detail?.message || `HTTP ${response.status}`,
        )
      }
      const next = body?.url
      if (!next) throw new Error('服务器没有返回图解链接。')
      setUrl(next)
      setNote(body.cached ? '已复用上次生成的图解版。' : '已从这份精读生成，没有额外调用模型。')
      if (tab) tab.location.href = next
    } catch (err) {
      if (tab) tab.close()
      setError(err?.message || '图解版生成失败，稍后再试。')
    } finally {
      setBusy(false)
    }
  }

  return (
    <DrSection title="图解版" count="Archify" id="dr-visual">
      <p className="dr-visual-copy">
        把这份精读排成一张可交互的视觉笔记，判断、结构、观点和行动都在一页里。只在你要看图时生成，不额外调用模型。
      </p>
      <div className="dr-visual-actions">
        {url ? (
          <a className="btn btn-quiet btn-sm" href={url} target="_blank" rel="noreferrer">
            打开图解版 <Icon name="external" size={12} />
          </a>
        ) : (
          <button type="button" className="btn btn-quiet btn-sm" onClick={generate} disabled={busy}>
            {busy ? '正在生成…' : '生成图解版'}
          </button>
        )}
      </div>
      {note && <p className="dr-search-note">{note}</p>}
      {error && (
        <p className="dr-error-inline" role="alert">
          {error}
        </p>
      )}
    </DrSection>
  )
}


function DrSection({ title, count, id, children }) {
  return (
    <section className="dr-section" aria-labelledby={id}>
      <div className="dr-section-head">
        <h3 className="dr-section-title" id={id}>
          {title}
        </h3>
        {count && <span className="dr-section-count">{count}</span>}
      </div>
      {children}
    </section>
  )
}

function SearchLog({ searches }) {
  return (
    <details className="dr-log">
      <summary>
        <span>检索记录</span>
        <span className="dr-log-tail">
          <span className="dr-section-count">{searches.length} 次</span>
          <Icon name="down" size={12} />
        </span>
      </summary>
      <ol>
        {searches.map((item, index) => (
          <li key={`${item.query}-${index}`}>
            <span className="dr-log-query">{item.query}</span>
            <span className="dr-log-count">
              {item.error ? item.error : `${item.count ?? item.hits?.length ?? 0} 条`}
            </span>
            {item.reason && <span className="dr-log-reason">{item.reason}</span>}
          </li>
        ))}
      </ol>
    </details>
  )
}

function SearchBlock({
  configured,
  query,
  setQuery,
  onSubmit,
  busy,
  results,
  error,
  suggestions,
  inputRef,
  article,
}) {
  const placeholder = article?.title
    ? `搜「${article.title.slice(0, 16)}…」相关`
    : '输入关键词，搜索网上相关内容'

  if (!configured) {
    return (
      <section className="dr-search-block" aria-labelledby="dr-search-heading">
        <div className="dr-section-head">
          <h3 className="dr-section-title" id="dr-search-heading">
            需要时再搜
          </h3>
          <span className="dr-section-count">DeepSeek</span>
        </div>
        <p className="dr-search-note">搜索需要 DEEPSEEK_API_KEY；精读仍可只基于原文。</p>
      </section>
    )
  }

  return (
    <section className="dr-search-block" aria-labelledby="dr-search-heading">
      <div className="dr-section-head">
        <h3 className="dr-section-title" id="dr-search-heading">
          需要时再搜
        </h3>
        <span className="dr-section-count">DeepSeek</span>
      </div>
      <form className="dr-search" onSubmit={onSubmit}>
        <input
          ref={inputRef}
          className="input dr-search-input"
          value={query}
          onChange={(e) => setQuery(e.target.value)}
          placeholder={placeholder}
          aria-label="搜索网上相关内容"
        />
        <button type="submit" className="btn" disabled={busy || !query.trim()}>
          {busy ? '搜索中…' : '搜索'}
        </button>
      </form>
      {!results && !error && (
        <p className="dr-search-note">
          精读本身会先读原文；这里只用来自己补查一个具体问题，结果在新标签页打开。
        </p>
      )}
      {suggestions?.length > 0 && !results && (
        <div className="dr-chips" aria-label="用精读里的检索词再搜一次">
          {suggestions.map((item) => (
            <button type="button" className="dr-chip" key={item} onClick={() => setQuery(item)}>
              {item}
            </button>
          ))}
        </div>
      )}
      {error && (
        <p className="dr-error-inline" role="alert">
          {error}
        </p>
      )}
      {results && results.length === 0 && (
        <p className="dr-empty">没有找到结果，换个更具体的词。</p>
      )}
      {results?.length > 0 && (
        <ol className="dr-search-results">
          {results.map((hit, index) => (
            <li key={`${hit.url}-${index}`}>
              <a className="dr-search-result" href={hit.url} target="_blank" rel="noreferrer">
                <span className="dr-related-top">
                  <span>{hit.site || hostOf(hit.url)}</span>
                  {hit.date && <span>{day(hit.date)}</span>}
                  {hit.authority >= 3 && <span className="dr-authority">高权威</span>}
                </span>
                <span className="dr-related-title">
                  {hit.title}
                  <Icon name="external" size={12} />
                </span>
                {hit.snippet && <span className="dr-search-snippet">{hit.snippet}</span>}
              </a>
            </li>
          ))}
        </ol>
      )}
    </section>
  )
}

function ErrorView({ error, onRetry, onClose }) {
  const copy = ERROR_COPY[error?.code] || { title: '精读没有完成。', hint: '可以直接重试。' }
  const reset = error?.reset_at ? stamp(error.reset_at) : null
  return (
    <div className="dr-error" role="alert">
      <h3 className="dr-error-title">{copy.title}</h3>
      <p className="dr-error-text">{error?.message || copy.hint}</p>
      <p className="dr-error-hint">
        {copy.hint}
        {reset && ` 额度大约 ${reset} 后恢复。`}
      </p>
      <div className="dr-error-actions">
        <button type="button" className="btn btn-primary" onClick={onRetry}>
          重试
        </button>
        <button type="button" className="btn btn-quiet" onClick={onClose}>
          回去读原文
        </button>
      </div>
    </div>
  )
}
