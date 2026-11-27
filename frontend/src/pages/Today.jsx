import { useEffect, useMemo, useState } from 'react'
import { Link, useLocation, useSearchParams } from 'react-router-dom'
import {
  AudioPlayer,
  Empty,
  Failed,
  Loading,
  PageHead,
  Rail,
  Section,
  Segment,
  briefingAudioSrc,
  hhmm,
  n,
  readingPeers,
  reflow,
  todayLabel,
  useApi,
  useScrollMemory,
  useSession,
} from '../ui'

/**
 * 今日播出单 — the day's programme, read end to end.
 *
 * The audio briefing and this list are the same selection: the feed
 * endpoint runs the same rule the mp3 was cut from, so the page and the
 * recording cannot drift apart. No tabs; a briefing is read, not
 * browsed. The single filter only hides entries this device has already
 * opened — it never re-picks or re-orders the day.
 */
export default function Today() {
  const [params, setParams] = useSearchParams()
  const location = useLocation()
  const session = useSession()
  const feed = useApi(
    `/api/briefing/feed?limit=12&session=${encodeURIComponent(session)}`,
  )
  const audio = useApi('/api/briefing/audio/status')
  const script = useApi('/api/briefing/script')
  const health = useApi('/api/health/pipeline', { interval: 20000 })
  const tasks = useApi('/api/tasks?limit=20', { interval: 8000 })
  const backfill = useApi('/api/backfill', { interval: 10000 })
  const quota = useApi('/api/quota', { interval: 30000 })
  const sidebar = useApi('/api/sidebar', { interval: 15000 })

  const allItems = feed.data?.items || []
  const hasReadState = allItems.length > 0 && allItems.every((a) => 'viewed' in a)
  const unreadOnly = hasReadState && params.get('unread') === '1'
  const items = unreadOnly ? allItems.filter((a) => a.viewed !== true) : allItems
  const readCount = allItems.filter((a) => a.viewed === true).length
  const unreadCount = allItems.length - readCount
  const peers = useMemo(() => readingPeers(items), [items])

  const toggleUnread = () => {
    const next = new URLSearchParams(params)
    if (unreadOnly) next.delete('unread')
    else next.set('unread', '1')
    setParams(next, { replace: true })
  }

  useScrollMemory(
    `radar-scroll:${location.pathname}${location.search}`,
    allItems.length > 0,
  )

  const audioAvailable = audio.data?.available === true
  const audioMeta = audioAvailable ? audio.data : null

  // A minute tick keeps the "现在" mark honest without re-fetching.
  const [now, setNow] = useState(() => new Date())
  useEffect(() => {
    const t = setInterval(() => setNow(new Date()), 60_000)
    return () => clearInterval(t)
  }, [])

  const taskList = Array.isArray(tasks.data) ? tasks.data : []
  const running = taskList.filter((t) => t.status === 'running')
  const failed = taskList.filter((t) => t.status === 'error')
  const summary = sidebar.data?.summary || {}
  const bf = backfill.data
  const quotaExhausted = quota.data?.exhausted === true

  const stages = health.data?.stages || {}
  const fetchStage = stages.fetch
  const classifyStage = stages.classify

  const nextFetch = (() => {
    if (!fetchStage?.latest || !fetchStage?.interval_min) return null
    const at = new Date(fetchStage.latest).getTime() + fetchStage.interval_min * 60_000
    return Number.isFinite(at) ? new Date(at) : null
  })()

  const railMarks = [
    {
      time: audioMeta?.generated_at ? hhmm(audioMeta.generated_at) : '07:05',
      title: '早报',
      note: audioMeta ? '已播出' : '未生成',
      state: audioMeta ? 'past' : 'next',
    },
    {
      time: classifyStage?.latest ? hhmm(classifyStage.latest) : '—',
      title: '分编',
      note: classifyStage ? '最近一次' : '读取中',
      state: classifyStage ? 'past' : 'next',
    },
    {
      time: hhmm(now),
      title: '现在',
      note: running.length > 0 ? `${running.length} 个任务在跑` : '本班次空档',
      state: 'now',
    },
    {
      time: nextFetch ? hhmm(nextFetch) : '—',
      title: '抓取',
      note: nextFetch ? '下次' : '待定',
      state: 'next',
    },
  ]

  const mb = audioMeta ? (audioMeta.audio_bytes / 1024 / 1024).toFixed(1) : null

  return (
    <div className="wrap">
      <PageHead
        title="今日播出单"
        meta={`第 018 期 · ${todayLabel()} · 音频 07:05 播出`}
        facts={[
          { label: '选集', value: feed.data ? `${allItems.length} 条` : '—' },
          {
            label: '已读',
            value: hasReadState ? `${readCount} / ${allItems.length}` : '—',
          },
          { label: '待读', value: hasReadState ? String(unreadCount) : '—' },
        ]}
      />

      <div className="today-hero">
        <div className="today-player-row">
          <div className="today-programme">
            {audioAvailable ? (
              <AudioPlayer
                src={briefingAudioSrc(audioMeta.date, audioMeta.generated_at)}
                label="收听早报"
              />
            ) : audio.loading ? (
              <p className="today-audio-state">音频状态读取中…</p>
            ) : (
              <p className="today-audio-state">
                早报音频{audio.error ? '状态查询失败' : '尚未生成——每日 07:05 自动合成'}
                {audio.error ? `（${audio.error}）` : '。'}
              </p>
            )}
          </div>
          <div className="today-programme-meta">
            <span className="mono">
              {audioMeta
                ? `${audioMeta.feed_count} 条选集 · ${audioMeta.chunk_count} 段 · ${mb} MB`
                : audio.loading
                  ? '音频读取中…'
                  : '音频未生成'}
            </span>
            <span className="today-sep" aria-hidden="true" />
            <span className="mono">
              {hasReadState ? `已读 ${readCount} / ${allItems.length} 条` : '读状态未标注'}
            </span>
            <span className="today-sep" aria-hidden="true" />
            <Link to="/today/archive">往期 →</Link>
            <span className="today-sep" aria-hidden="true" />
            <Link to="/reading?tab=all">全部条目 →</Link>
          </div>
        </div>

        {script.data?.available && (
          <details className="today-script">
            <summary>
              播报文稿 <span className="mono">（中文 · {script.data.chars} 字）</span>
            </summary>
            <div className="today-script-body">
              {reflow(script.data.text).map((para, i) => (
                <p key={i}>{para}</p>
              ))}
            </div>
          </details>
        )}
      </div>

      <div className="today-body">
        <div className="today-main">
          <Section
            title="今日选段"
            count={allItems.length > 0 ? `${allItems.length} 条` : undefined}
            tools={
              hasReadState ? (
                <button
                  type="button"
                  className="chip"
                  aria-pressed={unreadOnly}
                  onClick={toggleUnread}
                >
                  {unreadOnly ? '显示全部' : '只看未读'}
                </button>
              ) : null
            }
          >
            {feed.error ? (
              <Failed what="今日选段" error={feed.error} onRetry={feed.reload} />
            ) : feed.loading && !feed.data ? (
              <Loading />
            ) : items.length === 0 ? (
              unreadOnly ? (
                <Empty
                  hint={
                    <>
                      读过的条目仍留在今天的选集里。{' '}
                      <button type="button" className="linklike" onClick={toggleUnread}>
                        显示全部
                      </button>
                    </>
                  }
                >
                  今天的条目都读过了。
                </Empty>
              ) : (
                <Empty hint="早报每天 07:05 生成；也可以去「管线」页触发一次分类。">
                  过去 24 小时还没有新入库且已分类的条目。
                </Empty>
              )
            ) : (
              items.map((a, i) => (
                <Segment
                  key={a.id}
                  article={a}
                  index={i + 1}
                  peers={peers}
                  peersLabel="今日播出单"
                />
              ))
            )}
          </Section>

          {items.length > 0 && (
            <p className="today-note">
              {feed.data?.source === 'audio'
                ? '这一页就是今天 mp3 里播的那几条 —— 页面与音频是同一份选集。'
                : '今天的音频还没生成（每天 07:05），下面是按同一规则现算的选集。'}
              {feed.data?.source === 'live' &&
                ' mp3 出炉后会自动切换到与音频同源的快照。'}
              {feed.data?.sources_warn && (
                <>
                  {' '}
                  <span className="today-note-warn">{feed.data.sources_warn}</span>
                </>
              )}
            </p>
          )}
        </div>

        <div className="today-side">
          <section className="today-rail-section" aria-label="本班次时间轴">
            <Section title="时间轴" count={hhmm(now)}>
              <Rail marks={railMarks} label="本班次时间轴" />
            </Section>
          </section>

          <aside className="today-aside">
            <Section title="播出安全" count={hhmm(now)}>
            <div className="readings">
              <div className="reading">
                <span>在跑</span>
                <b data-state={running.length > 0 ? 'alert' : undefined}>
                  {tasks.data ? running.length : '—'}
                </b>
              </div>
              <div className="reading">
                <span>待分类</span>
                <b>{n(summary.total_unclassified)}</b>
              </div>
              <div className="reading">
                <span>回填</span>
                <b>{bf ? (bf.running ? `运行中 ${bf.pid}` : '已停止') : '—'}</b>
              </div>
              <div className="reading">
                <span>失败 · 最近 20</span>
                <b data-state={failed.length > 0 ? 'alert' : undefined}>
                  {tasks.data ? failed.length : '—'}
                </b>
              </div>
              <div className="reading">
                <span>下次抓取</span>
                <b>{nextFetch ? hhmm(nextFetch) : '—'}</b>
              </div>
              {quotaExhausted && (
                <div className="reading">
                  <span>额度</span>
                  <b data-state="alert">已耗尽</b>
                </div>
              )}
            </div>
            <p className="today-aside-note">
              完整状态与操作见 <Link to="/pipeline">管线</Link>。
            </p>
          </Section>

          <Section
            title="往期"
            count="18 期"
            tools={
              <Link className="linklike" to="/today/archive">
                全部 →
              </Link>
            }
          >
            <p className="today-aside-note">
              每天 07:05 合成音频，按日期倒序归档，见{' '}
              <Link to="/today/archive">往期早报</Link>。
            </p>
            </Section>
          </aside>
        </div>
      </div>
    </div>
  )
}
