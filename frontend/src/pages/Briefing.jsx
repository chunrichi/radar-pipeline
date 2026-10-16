import { useEffect, useRef, useState } from 'react'
import { Link } from 'react-router-dom'
import {
  Divider,
  Empty,
  Entry,
  Failed,
  Loading,
  PageHead,
  briefingAudioSrc,
  reflow,
  todayLabel,
  useApi,
} from '../ui'

/**
 * 今日早报 — the day's picks, read end to end.
 *
 * No tabs and no filters: a briefing is read, not browsed. It is the
 * same entry component as 阅读 so an article cannot look like two
 * different things depending on where it was met.
 *
 * The list comes from /api/briefing/feed, which runs the *same* selection
 * the audio uses (过去 24h 新入库 + 未播报过的兜底) — the page and the
 * mp3 must never be two different briefings.
 */
export default function Briefing() {
  const feed = useApi('/api/briefing/feed?limit=12')
  const stats = useApi('/api/stats')
  const audio = useApi('/api/briefing/audio/status')
  const script = useApi('/api/briefing/script')
  const [playerOpen, setPlayerOpen] = useState(false)
  const audioRef = useRef(null)

  const items = feed.data?.items || []
  const classified = (stats.data?.by_category || [])
    .filter((c) => c.c !== '(unclassified)' && c.c !== '')
    .reduce((s, c) => s + c.n, 0)

  // audio.status 三态：loading / unavailable / available
  const audioAvailable = audio.data?.available === true
  const audioMeta = audioAvailable ? audio.data : null

  // <audio> 只在展开后挂载，所以播放要等它挂上再触发 —— 在 click handler
  // 里直接 play() 时 ref 还是 null，用户以为"点了没反应"。
  useEffect(() => {
    if (playerOpen && audioRef.current) {
      audioRef.current.play().catch(() => {
        /* 浏览器拒绝自动播放时，用户仍可用 controls 的播放键 */
      })
    }
    if (!playerOpen && audioRef.current) {
      audioRef.current.pause()
    }
  }, [playerOpen])

  return (
    <>
      {/* 一行事实，不是说明书：页面与 mp3 共用同一份选集，这个承诺放在这里。 */}
      <PageHead
        title="今日早报"
        facts={[
          { label: '精选', value: feed.data == null ? '—' : `${items.length} 条` },
          {
            label: '已分类',
            value: stats.data == null ? '—' : classified.toLocaleString('en-US'),
          },
        ]}
        lede={`${items.length} 条选集 · 每日 07:05 合成音频，与今晨 mp3 同源`}
        phoneLean
      />

      {/* 音频可用时听是第一动作；不可用时它降级为状态行——
          一个永远点不了的按钮不该占据页面的动作位。 */}
      <div className="actions mt-18">
        {audioAvailable ? (
          <button
            className="listen"
            type="button"
            onClick={() => setPlayerOpen((v) => !v)}
            aria-expanded={playerOpen}
          >
            听早报
            <span className="listen-note">
              {playerOpen ? '收起播放器' : '点击收听'}
            </span>
          </button>
        ) : audio.loading ? null : (
          <p className="page-lede flush" role="status">
            早报音频{audio.error ? '状态查询失败' : '尚未生成——每日 07:05 自动合成'}
            {audio.error ? `（${audio.error}），请稍后重试` : '。'}
          </p>
        )}
        <span className="page-lede flush">
          {items.length > 0
            ? `读完早报大约需要 ${Math.max(1, Math.round(items.length * 0.6))} 分钟。`
            : '早报按已分类条目生成。'}
        </span>
      </div>

      {playerOpen && audioMeta && (
        <div className="brief-player">
          <audio
            ref={audioRef}
            controls
            preload="metadata"
            src={briefingAudioSrc(audioMeta.date, audioMeta.generated_at)}
            className="audio-wide"
          />
          <div className="brief-player-meta">
            <span>{audioMeta.date}</span>
            <span>·</span>
            <span>{audioMeta.feed_count} 条</span>
          </div>
        </div>
      )}

      {/* 文稿：音频是念出来的，文本在这里可以逐字核对 —— 中文。 */}
      {script.data?.available && (
        <details className="source-block brief-script">
          <summary>播报文稿（中文 · {script.data.chars} 字）</summary>
          <div className="archive-script-body">
            {reflow(script.data.text).map((para, i) => (
              <p key={i}>{para}</p>
            ))}
          </div>
        </details>
      )}

      <section className="section">
        <Divider name="今日精选" count={todayLabel()}>
          <Link className="divider-link" to="/briefing/archive">
            往期 →
          </Link>
          <Link className="divider-link" to="/articles?tab=all">
            全部条目 →
          </Link>
        </Divider>

        {feed.error ? (
          <Failed what="今日精选" error={feed.error} onRetry={feed.reload} />
        ) : feed.loading && !feed.data ? (
          <Loading />
        ) : items.length === 0 ? (
          <Empty hint="早报每天 07:05 生成；也可以去「任务」页触发一次分类。">
            过去 24 小时还没有新入库且已分类的条目。
          </Empty>
        ) : (
          <div className="rows">
            {items.map((a, i) => (
              <Entry key={a.id} article={a} index={i + 1} />
            ))}
          </div>
        )}
      </section>

      {items.length > 0 && (
        <p className="brief-note">
          {feed.data?.source === 'audio'
            ? '这一页就是今天 mp3 里播的那几条 —— 页面与音频是同一份选集。'
            : '今天的音频还没生成（每天 07:05），下面是按同一规则现算的选集。'}
          {' '}
          {feed.data?.source === 'live' && 'mp3 出炉后会自动切换到与音频同源的快照。'}
          {feed.data?.sources_warn && (
            <>
              {' '}<span className="brief-note-warn">{feed.data.sources_warn}</span>
            </>
          )}
        </p>
      )}
    </>
  )
}