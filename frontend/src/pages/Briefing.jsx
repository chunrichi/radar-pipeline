import { useEffect, useMemo, useRef, useState } from 'react'
import { Link, useLocation, useSearchParams } from 'react-router-dom'
import {
  Divider,
  Empty,
  Entry,
  Failed,
  Loading,
  PageHead,
  briefingAudioSrc,
  getSessionId,
  readingPeers,
  reflow,
  todayLabel,
  useApi,
  useScrollMemory,
} from '../ui'

/**
 * 今日早报 — the day's picks, read end to end.
 *
 * No tabs: a briefing is read, not browsed. The one filter — 只看未读 — only
 * hides entries this device has already opened; it never re-picks or
 * reorders the day's selection. It is the same entry component as 阅读 so an
 * article cannot look like two different things depending on where it was met.
 *
 * The list comes from /api/briefing/feed, which runs the *same* selection
 * the audio uses (过去 24h 新入库 + 未播报过的兜底) — the page and the
 * mp3 must never be two different briefings.
 */
export default function Briefing() {
  const [params, setParams] = useSearchParams()
  const location = useLocation()
  // 本设备身份：服务端据此把 viewed / starred 打在条目上。没有它响应里
  // 就没有这些字段，页面自动退回「无已读态」的旧行为（见 hasReadState）。
  const session = useMemo(() => getSessionId(), [])
  const feed = useApi(
    `/api/briefing/feed?limit=12&session=${encodeURIComponent(session)}`,
  )
  const stats = useApi('/api/stats')
  const audio = useApi('/api/briefing/audio/status')
  const script = useApi('/api/briefing/script')
  const [playerOpen, setPlayerOpen] = useState(false)
  const audioRef = useRef(null)

  // 「今日精选」的全部条目。下面的 items 可能被「只看未读」过滤过，
  // 所以页面上描述选集规模的数字一律用 allItems.length，避免同一个
  // 页面在开关前后对「多少条」给出互相矛盾的说法。
  const allItems = feed.data?.items || []
  // 只有服务端按 session 标注过，`viewed` 才是已知事实；缺字段＝未知，
  // 不冒充「未读」（老服务端 / 无 session 时开关整个不出现）。
  const hasReadState = allItems.length > 0 && allItems.every((a) => 'viewed' in a)
  const unreadOnly = hasReadState && params.get('unread') === '1'
  const items = unreadOnly ? allItems.filter((a) => a.viewed !== true) : allItems
  const readCount = allItems.filter((a) => a.viewed === true).length
  // 早报是「从第一条读到第十二条」的阅读顺序：把这份顺序交给详情页翻页，
  // 与「只看未读」过滤后的可见顺序保持一致。
  const peers = useMemo(() => readingPeers(items), [items])

  // 开关只改 URL（replace，不往历史里堆记录）：刷新/回退后状态不变，
  // 也不重新请求 —— feed 始终是那 12 条，过滤只在客户端发生。
  const toggleUnread = () => {
    const next = new URLSearchParams(params)
    if (unreadOnly) next.delete('unread')
    else next.set('unread', '1')
    setParams(next, { replace: true })
  }

  // 位置记忆按完整 URL（含 unread）分隔，开关前后各记各的滚动位置。
  useScrollMemory(
    `radar-scroll:${location.pathname}${location.search}`,
    allItems.length > 0,
  )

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
          { label: '精选', value: feed.data == null ? '—' : `${allItems.length} 条` },
          {
            label: '已分类',
            value: stats.data == null ? '—' : classified.toLocaleString('en-US'),
          },
        ]}
        lede={`${allItems.length} 条选集 · 每日 07:05 合成音频，与今晨 mp3 同源`}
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
          {allItems.length > 0
            ? `读完早报大约需要 ${Math.max(1, Math.round(allItems.length * 0.6))} 分钟。`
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

        {hasReadState && (
          <div className="section-tools">
            <span className="page-lede flush">
              已读 {readCount} / {allItems.length}
            </span>
            <button
              type="button"
              className="quiet toggle-unread"
              aria-pressed={unreadOnly}
              onClick={toggleUnread}
            >
              {unreadOnly ? '显示全部' : '只看未读'}
            </button>
          </div>
        )}

        {feed.error ? (
          <Failed what="今日精选" error={feed.error} onRetry={feed.reload} />
        ) : feed.loading && !feed.data ? (
          <Loading />
        ) : items.length === 0 ? (
          unreadOnly ? (
            <Empty
              hint={
                <>
                  读过的条目仍留在今天的选集里。
                  {' '}
                  <button type="button" className="linklike" onClick={toggleUnread}>
                    显示全部
                  </button>
                </>
              }
            >
              今天的条目都读过了。
            </Empty>
          ) : (
            <Empty hint="早报每天 07:05 生成；也可以去「任务」页触发一次分类。">
              过去 24 小时还没有新入库且已分类的条目。
            </Empty>
          )
        ) : (
          <div className="rows">
            {items.map((a, i) => (
              <Entry
                key={a.id}
                article={a}
                index={i + 1}
                peers={peers}
                peersLabel="今日早报"
              />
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