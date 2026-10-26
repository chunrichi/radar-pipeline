import { useEffect, useRef, useState } from 'react'
import { Link } from 'react-router-dom'
import {
  Divider,
  Empty,
  Failed,
  Loading,
  PageHead,
  Pill,
  briefingAudioSrc,
  day,
  readingPeers,
  reflow,
  stamp,
  useApi,
  useScrollMemory,
} from '../ui'

/**
 * 往期早报 — every daily briefing the timer has ever produced, newest first.
 *
 * Each card is its own inline player: clicking "收听" opens the audio right
 * there, so the page never has to leave and come back. The /briefing route is
 * still the entry point for "today"; this is the timeline for everything else.
 *
 * A card opens in two more places: 查看全部 for the rest of the 选集 (a 12 条
 * briefing used to show 5 titles and hide the other 7 behind a count that
 * could never be reached), and 文稿 for what the mp3 actually says. Both are
 * per-card, so opening one date says nothing about the others.
 *
 * Cards are keyed by date, not by index, so audio toggling won't reshuffle
 * rows on a rerender.
 */
const PREVIEW_N = 5

export default function BriefingArchive() {
  const list = useApi('/api/briefing/archive')

  const items = Array.isArray(list.data?.items) ? list.data.items : []
  const today = list.data?.today

  useScrollMemory('briefing-archive', items.length > 0)

  return (
    <>
      <PageHead
        title="往期早报"
        facts={[
          { label: '往期', value: `${items.length} 期` },
          ...(today
            ? [{ label: '今日', value: <Link className="divider-link" to="/briefing">收听 →</Link> }]
            : []),
        ]}
        lede="按日期倒序。每天 07:05（北京时间）由定时任务合成 mp3，落地后才会出现在这里。"
        phoneLean
      />

      <section className="section">
        <Divider name="日更播报" count={items.length}>
          <Link className="divider-link" to="/briefing">
            ← 回到今日
          </Link>
        </Divider>

        {list.error ? (
          <Failed what="往期列表" error={list.error} onRetry={list.reload} />
        ) : list.loading && !list.data ? (
          <Loading />
        ) : items.length === 0 ? (
          <Empty hint="每天 07:05 后这里会自动出现一期；本地没有也是正常，第一次还没到点。">
            还没有往期早报可显示。
          </Empty>
        ) : (
          <div className="rows">
            {items.map((it) => (
              <ArchiveCard key={it.date} item={it} isToday={it.date === today} />
            ))}
          </div>
        )}
      </section>
    </>
  )
}

/**
 * One date's briefing: a row that carries the facts and an inline audio
 * reveal. Each card owns its own open state, so opening one does not
 * collapse the others.
 */
function ArchiveCard({ item, isToday }) {
  const detail = useApi(`/api/briefing/archive/${item.date}`)
  const [open, setOpen] = useState(false)
  const [showAll, setShowAll] = useState(false)
  const [showScript, setShowScript] = useState(false)
  // 文稿按需取：一期两千字，不为每个折叠的卡片先付这笔请求。
  const script = useApi(showScript ? `/api/briefing/script?date=${item.date}` : null)
  const audioRef = useRef(null)

  // Inline-play behavior: the user already knows today's 早报 semantics —
  // they expect the play to start the moment they tap. Waiting one render
  // is intentional (the <audio> element only mounts on expand).
  useEffect(() => {
    if (open && audioRef.current) {
      audioRef.current.play().catch(() => {})
    }
    if (!open && audioRef.current) {
      audioRef.current.pause()
    }
  }, [open])

  const items = Array.isArray(detail.data?.feed_items) ? detail.data.feed_items : []
  const shown = showAll ? items : items.slice(0, PREVIEW_N)
  // 这一期的选集顺序：点开任一标题后，详情页可以顺着这一期翻下去。
  const peers = readingPeers(items)
  const totalChars = detail.data?.host_script_chars ?? 0
  const duration = detail.data?.duration_seconds ?? item.duration_seconds ?? 0
  // feed_count 来自 meta，items 来自 articles 表 —— 条目被删过时两者会不等，
  // 按钮上的数字必须跟着真能列出来的那份走。
  const listed = items.length

  return (
    <article className="archive-card" data-open={open} data-expanded={showAll}>
      <div className="archive-head">
        <div className="archive-head-main">
          <div className="archive-date num">
            {day(item.date)}
            {isToday && (
              <span className="archive-today-pill">
                <Pill kind="audience">今日</Pill>
              </span>
            )}
          </div>
          <div className="archive-meta">
            {stamp(item.generated_at) !== '—' && (
              <span>合成于 {stamp(item.generated_at)}</span>
            )}
            {item.feed_count > 0 && <span>· {item.feed_count} 条</span>}
            {duration > 0 && <span>· 约 {Math.max(1, Math.round(duration / 60))} 分钟</span>}
            <span className="hide-sm">· {item.model || 'LLM'}</span>
            <span className="hide-sm">· {item.voice_id || '语音'}</span>
          </div>
        </div>

        <button
          className="listen"
          type="button"
          onClick={() => setOpen((v) => !v)}
          aria-expanded={open}
          aria-controls={`archive-audio-${item.date}`}
        >
          {open ? '收起' : '收听'}
          <span style={{ color: 'var(--ink-3)' }}>
            {(item.audio_bytes / 1024 / 1024).toFixed(1)} MB
          </span>
        </button>
      </div>

      {shown.length > 0 ? (
        <ol className="archive-preview" id={`archive-list-${item.date}`}>
          {shown.map((p, i) => (
            <li key={p.id ?? i}>
              <span className="archive-preview-num">{String(i + 1).padStart(2, '0')}</span>
              <Link
                to={`/articles/${p.id}`}
                className="archive-preview-title"
                state={{
                  from: '/briefing/archive',
                  ...(peers.length > 1
                    ? { peers, peersLabel: `${day(item.date)} 早报` }
                    : {}),
                }}
              >
                {p.title}
              </Link>
              {p.category && <Pill kind="cat">{p.category}</Pill>}
            </li>
          ))}
        </ol>
      ) : detail.data && detail.data.feed_count > 0 ? (
        <div className="archive-preview archive-preview-loading">
          加载本次精选标题…
        </div>
      ) : null}

      {detail.error && (
        <Failed what="本期详情" error={detail.error} onRetry={detail.reload} />
      )}

      {(listed > 0 || detail.data) && (
        <div className="archive-actions">
          {listed > PREVIEW_N && (
            <button
              className="archive-more"
              type="button"
              onClick={() => setShowAll((v) => !v)}
              aria-expanded={showAll}
              aria-controls={`archive-list-${item.date}`}
            >
              {showAll ? '收起清单' : `查看全部 ${listed} 条`}
            </button>
          )}
          <button
            className="archive-more"
            type="button"
            onClick={() => setShowScript((v) => !v)}
            aria-expanded={showScript}
            aria-controls={`archive-script-${item.date}`}
          >
            {showScript ? '收起文稿' : '文稿'}
            {!showScript && totalChars > 0 && (
              <span className="archive-more-note">{totalChars} 字</span>
            )}
          </button>
        </div>
      )}

      {showScript && (
        <div className="archive-script" id={`archive-script-${item.date}`}>
          <div className="archive-script-head">
            主持稿 —— 音频逐字念的就是这一段
          </div>
          {script.error ? (
            <Failed what="文稿" error={script.error} onRetry={script.reload} />
          ) : script.loading && !script.data ? (
            <div className="archive-script-empty">读取中…</div>
          ) : script.data?.available === false ? (
            <div className="archive-script-empty">
              这一期没有留下文稿（音频仍可收听）。
            </div>
          ) : (
            <div className="archive-script-body">
              {reflow(script.data?.text || '').map((para, i) => (
                <p key={i}>{para}</p>
              ))}
            </div>
          )}
        </div>
      )}

      {open && (
        <div className="brief-player" id={`archive-audio-${item.date}`}>
          <audio
            ref={audioRef}
            controls
            preload="metadata"
            src={briefingAudioSrc(item.date, item.generated_at)}
            style={{ width: '100%' }}
          />
          <div className="brief-player-meta">
            <span>{item.date}</span>
            <span>·</span>
            <span>{item.feed_count} 条</span>
            <span>·</span>
            <span>
              {(item.audio_bytes / 1024).toFixed(0)} KB
            </span>
            <span>·</span>
            <span>{item.voice_id}</span>
            {totalChars > 0 && (
              <>
                <span>·</span>
                <span>主持稿 {totalChars} 字</span>
              </>
            )}
          </div>
        </div>
      )}
    </article>
  )
}
