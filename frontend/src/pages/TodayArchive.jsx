import { useState } from 'react'
import { Link } from 'react-router-dom'
import {
  AudioPlayer,
  Empty,
  Failed,
  Loading,
  PageHead,
  Section,
  briefingAudioSrc,
  clock,
  day,
  readingPeers,
  reflow,
  stamp,
  useApi,
  useScrollMemory,
} from '../ui'

/**
 * 往期早报 — every daily briefing the timer has produced, newest first.
 *
 * Each row is its own inline player, so the page never has to leave and
 * come back. A row opens in three places: 收听 (the mp3), 查看全部 (the
 * rest of that issue's selection — a 12-item briefing used to show 5
 * titles and hide the rest behind a count nobody could reach), and 文稿
 * (what the mp3 actually says). Each row owns its own state.
 */
const PREVIEW_N = 5

export default function TodayArchive() {
  const list = useApi('/api/briefing/archive')
  const items = Array.isArray(list.data?.items) ? list.data.items : []
  const today = list.data?.today

  useScrollMemory('today-archive', items.length > 0)

  return (
    <div className="wrap wrap-read">
      <PageHead
        title="往期早报"
        meta="ARCHIVE · 每天 07:05 合成 · 按日期倒序"
        facts={[
          { label: '往期', value: `${items.length} 期` },
          { label: '今日', value: <Link to="/today">收听 →</Link> },
        ]}
        lede="每天 07:05（北京时间）由定时任务合成 mp3；音频落地后这一期才出现在这里。"
      />

      <Section
        title="日更播报"
        count={items.length > 0 ? `${items.length} 期` : undefined}
        tools={
          <Link className="linklike" to="/today">
            ← 回到今日
          </Link>
        }
      >
        {list.error ? (
          <Failed what="往期列表" error={list.error} onRetry={list.reload} />
        ) : list.loading && !list.data ? (
          <Loading />
        ) : items.length === 0 ? (
          <Empty hint="每天 07:05 后这里会自动出现一期；本地没有也是正常，第一次还没到点。">
            还没有往期早报可显示。
          </Empty>
        ) : (
          items.map((it) => (
            <ArchiveRow key={it.date} item={it} isToday={it.date === today} />
          ))
        )}
      </Section>
    </div>
  )
}

function ArchiveRow({ item, isToday }) {
  const detail = useApi(`/api/briefing/archive/${item.date}`)
  const [open, setOpen] = useState(false)
  const [showAll, setShowAll] = useState(false)
  const [showScript, setShowScript] = useState(false)
  // 文稿按需取：一期两千字，不为每条折叠的行先付这笔请求。
  const script = useApi(showScript ? `/api/briefing/script?date=${item.date}` : null)

  const feedItems = Array.isArray(detail.data?.feed_items) ? detail.data.feed_items : []
  const shown = showAll ? feedItems : feedItems.slice(0, PREVIEW_N)
  const peers = readingPeers(feedItems)
  const totalChars = detail.data?.host_script_chars ?? 0
  const duration = detail.data?.duration_seconds ?? item.duration_seconds ?? 0
  const listed = feedItems.length
  const mb = (item.audio_bytes / 1024 / 1024).toFixed(1)

  return (
    <article className="archive-row" data-open={open}>
      <div className="archive-head">
        <div className="archive-head-main">
          <span className="archive-date display">{day(item.date)}</span>
          {isToday && <span className="tag tag-hot">今日</span>}
          <span className="archive-meta mono">
            {stamp(item.generated_at) !== '—' && <>合成于 {stamp(item.generated_at)} · </>}
            {item.feed_count > 0 && <>{item.feed_count} 条 · </>}
            {duration > 0 && <>约 {Math.max(1, Math.round(duration / 60))} 分钟 · </>}
            {item.model || 'LLM'} · {item.voice_id || '语音'}
          </span>
        </div>
        <button
          className={`btn btn-sm${open ? '' : ' btn-primary'}`}
          type="button"
          onClick={() => setOpen((v) => !v)}
          aria-expanded={open}
          aria-controls={`archive-audio-${item.date}`}
        >
          {open ? '收起' : `收听 ${mb} MB`}
        </button>
      </div>

      {shown.length > 0 ? (
        <ol className="archive-list" id={`archive-list-${item.date}`}>
          {shown.map((p, i) => (
            <li key={p.id ?? i}>
              <span className="archive-num">{String(i + 1).padStart(2, '0')}</span>
              <Link
                to={`/reading/${p.id}`}
                className="archive-title display"
                state={{
                  from: '/today/archive',
                  ...(peers.length > 1
                    ? { peers, peersLabel: `${day(item.date)} 早报` }
                    : {}),
                }}
              >
                {p.title}
              </Link>
              {p.category && <span className="tag">{p.category}</span>}
            </li>
          ))}
        </ol>
      ) : detail.data && detail.data.feed_count > 0 ? (
        <p className="archive-loading">加载本期精选标题…</p>
      ) : null}

      {detail.error && (
        <Failed what="本期详情" error={detail.error} onRetry={detail.reload} />
      )}

      {(listed > 0 || detail.data) && (
        <div className="archive-actions">
          {listed > PREVIEW_N && (
            <button
              className="btn btn-sm btn-quiet"
              type="button"
              onClick={() => setShowAll((v) => !v)}
              aria-expanded={showAll}
              aria-controls={`archive-list-${item.date}`}
            >
              {showAll ? '收起清单' : `查看全部 ${listed} 条`}
            </button>
          )}
          <button
            className="btn btn-sm btn-quiet"
            type="button"
            onClick={() => setShowScript((v) => !v)}
            aria-expanded={showScript}
            aria-controls={`archive-script-${item.date}`}
          >
            {showScript ? '收起文稿' : `文稿${totalChars > 0 ? ` ${totalChars} 字` : ''}`}
          </button>
        </div>
      )}

      {showScript && (
        <div className="archive-script" id={`archive-script-${item.date}`}>
          <p className="micro">主持稿 —— 音频逐字念的就是这一段</p>
          {script.error ? (
            <Failed what="文稿" error={script.error} onRetry={script.reload} />
          ) : script.loading && !script.data ? (
            <p className="archive-loading">读取中…</p>
          ) : script.data?.available === false ? (
            <p className="archive-loading">这一期没有留下文稿（音频仍可收听）。</p>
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
        <div className="archive-player" id={`archive-audio-${item.date}`}>
          <AudioPlayer
            src={briefingAudioSrc(item.date, item.generated_at)}
            label="收听这一期"
            note={`${item.date} · ${item.feed_count} 条 · ${(item.audio_bytes / 1024).toFixed(0)} KB${
              totalChars > 0 ? ` · 主持稿 ${totalChars} 字` : ''
            }`}
          />
        </div>
      )}
    </article>
  )
}
