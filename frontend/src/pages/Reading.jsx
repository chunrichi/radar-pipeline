import { useEffect, useMemo, useRef, useState } from 'react'
import { Link, useLocation, useSearchParams } from 'react-router-dom'
import {
  CATEGORY_ENUM,
  Empty,
  Failed,
  Loading,
  PageHead,
  Section,
  Segment,
  day,
  getSessionId,
  n,
  readingPeers,
  useApi,
  useScrollMemory,
} from '../ui'

/**
 * 阅读 — the station's archive.
 *
 * The first screen of the phone, the same sheet widened on the desktop: a
 * programme of cue-numbered entries under six views, with the filters and the
 * 同话题 index parked on the right rail. Views are URL state, so every screen
 * is shareable, refreshable and reachable with the keyboard.
 */

const TABS = [
  { id: 'for-you', label: '推荐', feed: 'for-you', hint: '按个人偏好分排序（收藏每 3 天校准）' },
  { id: 'trending', label: '热门', feed: 'trending', hint: '近 7 天关注度加权' },
  { id: 'fresh', label: '最新', feed: 'fresh', hint: '按发布时间倒序' },
  { id: 'starred', label: '已收藏', feed: 'starred', hint: '按收藏时间倒序' },
  { id: 'all', label: '全部', feed: null, hint: '按发布时间倒序' },
  { id: 'clusters', label: '同话题', feed: null, hint: '按聚类分组' },
]

/* 每次「加载更多」加多少，以及最多加载到多少（再多就该用筛选收窄了）。
   首屏 20 条：手机上的 50 条是一万四千像素的长卷，20 条足够一屏读完再决定。 */
const MORE_STEP = 20
const MORE_CAP = 300

export default function Reading() {
  const [params, setParams] = useSearchParams()
  const location = useLocation()
  const tab = params.get('tab') || 'for-you'
  const source = params.get('source') || ''
  const category = params.get('category') || ''
  const q = params.get('q') || ''
  const ai = params.get('ai') === '1'
  const unread = params.get('unread') === '1'
  const starred = params.get('starred') === '1'

  const setParam = (key, value) => {
    const next = new URLSearchParams(params)
    if (value) next.set(key, value)
    else next.delete(key)
    setParams(next, { replace: true })
  }

  /**
   * Two URL params act together: the text query (`q`) and the engine choice
   * (`ai=1` for LLM expand + rerank). `q` is debounced 350ms before it lands in
   * the URL, so a fast typist doesn't fire one request per keystroke; AI mode
   * flips immediately — it is a one-shot decision, not a stream.
   */
  const [qDraft, setQDraft] = useState(q)
  const qTimer = useRef(null)
  useEffect(() => {
    setQDraft(q)
  }, [q])
  useEffect(() => () => clearTimeout(qTimer.current), [])
  const commitQ = (value) => {
    clearTimeout(qTimer.current)
    if (value !== q) setParam('q', value)
  }
  const onQChange = (value) => {
    setQDraft(value)
    clearTimeout(qTimer.current)
    qTimer.current = setTimeout(() => commitQ(value), 350)
  }

  // 分类改用枚举 select：识别优于回忆，14 个枚举名不必背出来。
  // URL 仍然是筛选的唯一真源，选择即写回。
  const meta = TABS.find((t) => t.id === tab) || TABS[0]

  // 手机上筛选面板默认收起；视图 tab 常显 —— 它们是「看哪一栏」，不是筛选。
  const [chromeOpen, setChromeOpen] = useState(false)

  // 来源选项来自 API，不再硬编码（硬编码会与真实来源漂移）。
  const sidebar = useApi('/api/sidebar')
  const archive = sidebar.data?.summary || {}
  const total = archive.total_articles
  const sourceOptions = (sidebar.data?.sources || []).map((s) => s.name)
  if (source && !sourceOptions.includes(source)) sourceOptions.unshift(source)

  /**
   * 「加载更多」= 把 limit 往上长，而不是翻页：同一查询的前 N 条永远稳定，
   * 不必给 feed 端点加 offset，也没有翻页游标的位移问题。
   */
  const pageSize = Math.min(
    MORE_CAP,
    Math.max(MORE_STEP, Number(params.get('n')) || MORE_STEP),
  )

  // Session id is required for the per-device read/starred annotations.
  const session = useMemo(() => getSessionId(), [])

  // Searching takes a separate endpoint and doesn't compose with the feed modes.
  const isSearch = q.length > 0
  const inStarredView = tab === 'starred'

  const qs = new URLSearchParams()
  qs.set('limit', String(pageSize))
  if (session) qs.set('session', session)
  if (source) qs.set('source', source)
  if (category) qs.set('category', category)
  if (unread) qs.set('unread', '1')
  // 已收藏 normally constrains the request through `feed=starred`. Search has no
  // feed, so inside that tab it has to be passed as an explicit filter.
  if (starred || (inStarredView && isSearch)) qs.set('starred', '1')

  let url
  if (isSearch) {
    const sqs = new URLSearchParams(qs)
    sqs.set('q', q)
    if (ai) sqs.set('ai', '1')
    url = `/api/articles/search?${sqs}`
  } else if (tab === 'clusters') {
    url = `/api/articles/clusters?${qs}`
  } else if (meta.feed) {
    url = `/api/articles/feed?feed=${meta.feed}&${qs}`
  } else {
    const sqs = new URLSearchParams(qs)
    sqs.set('sort', 'pub_date')
    url = `/api/articles?${sqs}`
  }

  const { data, error, reload } = useApi(url)

  // Search wraps the list in {items, terms, engine, …}; everything else returns
  // a bare array. The previous response can still be on screen for a render
  // while the next request is in flight, so it is only trusted when its shape
  // matches the current mode — a stale feed array must not read as "no search
  // results", and a stale search object must not read as an empty feed.
  const searchData = isSearch && data && !Array.isArray(data) ? data : null
  const listData = isSearch ? searchData : Array.isArray(data) ? data : null
  const searchMeta = searchData
    ? {
        terms: Array.isArray(searchData.terms) ? searchData.terms : [],
        engine: searchData.engine || 'like',
        quotaBlocked: searchData.quota_blocked === true,
        rewritten: typeof searchData.rewritten === 'string' ? searchData.rewritten : null,
      }
    : null
  const items = useMemo(() => {
    if (!listData) return []
    if (isSearch) return Array.isArray(listData.items) ? listData.items : []
    return listData
  }, [listData, isSearch])

  const filtersActive = Boolean(source || category || q || unread || starred || isSearch)
  // 筛选按钮上的数字只数面板里的条件；「只看未读」有自己的开关，不再重复计。
  const panelFilters = [source, category, q, starred].filter(Boolean).length

  // 本轮可见条目的顺序随链接交给详情页，让它在原地翻上一篇/下一篇。
  const peers = useMemo(() => readingPeers(items), [items])

  /**
   * 回到列表时接回原来的位置（离开时记，加载出内容后再恢复）。key 按「视图」
   * 算，不含 `n`：点「加载更多」只是同一次阅读往下翻，若把 n 算进 key，加 50
   * 条会被当成换了个视图而跳回顶部。
   */
  const scrollKey = useMemo(() => {
    const view = new URLSearchParams(params)
    view.delete('n')
    const canonical = new URLSearchParams(
      [...view.entries()].sort(([a], [b]) => a.localeCompare(b)),
    )
    return `radar-scroll:${location.pathname}?${canonical}`
  }, [params, location.pathname])
  useScrollMemory(scrollKey, items.length > 0)

  /**
   * 右栏的「同话题」索引：同一份筛选范围里最热的几组。同话题作为主视图时，
   * 主区已经列全，右栏就不重复。
   */
  const railQs = new URLSearchParams()
  railQs.set('limit', '6')
  if (session) railQs.set('session', session)
  if (source) railQs.set('source', source)
  if (category) railQs.set('category', category)
  if (unread) railQs.set('unread', '1')
  if (starred) railQs.set('starred', '1')
  const railClusters = useApi(tab === 'clusters' ? null : `/api/articles/clusters?${railQs}`)

  const onClearAll = () => {
    setQDraft('')
    const next = new URLSearchParams(params)
    next.delete('source')
    next.delete('category')
    next.delete('q')
    next.delete('ai')
    next.delete('unread')
    next.delete('starred')
    setParams(next, { replace: true })
  }

  /**
   * Why a view is empty, told honestly. The generic line is correct for 「最新」:
   * the server drops its attention restriction while nothing has an attention
   * score, so an empty result really does mean nothing was classified or the
   * filters excluded everything.
   */
  const emptyFor = () => {
    if (filtersActive) {
      return {
        title: '这个筛选下没有条目。',
        hint: (
          <>
            去掉来源或分类筛选再试；也可以换一个视图。{' '}
            <button type="button" className="linklike" onClick={onClearAll}>
              清除筛选
            </button>
          </>
        ),
      }
    }
    if (tab === 'starred') {
      return {
        title: '还没有收藏的文章。',
        hint: '在文章详情页点「收藏」，它就会出现在这里。',
      }
    }
    if (tab === 'fresh') {
      return {
        title: '最新没有条目。',
        hint: (
          <>
            这段时间没有新条目入库，或分类还没跑；去{' '}
            <Link to="/pipeline">「管线」</Link> 触发一次分类。
          </>
        ),
      }
    }
    if (tab === 'trending') {
      return {
        title: '近来没有热门条目。',
        hint: '热门取近 7 天的关注度加权；关注度还没评估时会很空。',
      }
    }
    return {
      title: '还没有可显示的条目。',
      hint: (
        <>
          去 <Link to="/pipeline">「管线」</Link> 触发一次分类任务。
        </>
      ),
    }
  }

  const searchTitle = ai ? 'AI 搜索' : '搜索结果'
  const searchReason = searchMeta?.quotaBlocked
    ? 'AI 暂时不可用（额度耗尽），已退回关键词'
    : searchMeta?.engine === 'ai'
      ? 'LLM 改写 + 重排'
      : '关键词匹配'
  const searchPeersLabel = ai ? 'AI 搜索' : '搜索结果'

  const clusterLink = new URLSearchParams(params)
  clusterLink.set('tab', 'clusters')

  const countLabel = !listData
    ? '—'
    : tab === 'clusters' && !isSearch
      ? `${items.length} 组`
      : `${items.length} 条`

  return (
    <div className="wrap reading-page">
      <PageHead
        title="阅读"
        meta={`ARCHIVE · ${total == null ? '—' : n(total)} 条已编目${
          sourceOptions.length > 0 ? ` · ${sourceOptions.length} 个来源` : ''
        }`}
        lede="推荐按个人偏好分排序：收藏每 3 天校准一次权重与类别偏好；没有画像时退回 rank_score。没评估过的分数写「未评估」，不当作 0。"
        facts={[
          {
            label: '本屏',
            value: !listData
              ? '—'
              : tab === 'clusters' && !isSearch
                ? `${items.length} 组`
                : `${items.length} 条`,
          },
          {
            label: '待分类',
            value: archive.total_unclassified == null ? '—' : n(archive.total_unclassified),
            alert: (archive.total_unclassified || 0) > 0,
          },
        ]}
      />

      <div className="reading-layout">
        <div className="reading-bar">
          <nav className="tabs reading-tabs" aria-label="阅读视图">
            {TABS.map((t) => {
              const next = new URLSearchParams(params)
              next.set('tab', t.id)
              return (
                <Link
                  key={t.id}
                  className="tab"
                  to={`/reading?${next}`}
                  aria-current={t.id === tab ? 'page' : undefined}
                  onClick={() => setChromeOpen(false)}
                >
                  {t.label}
                </Link>
              )
            })}
          </nav>

          <div className="reading-bar-tools">
            {/* 已读条目不再挡路：手机上一键「只看未读」。 */}
            <button
              type="button"
              className="chip reading-quick"
              aria-pressed={unread}
              title="只看本设备还没打开过的条目"
              onClick={() => setParam('unread', unread ? '' : '1')}
            >
              只看未读
            </button>
            <button
              type="button"
              className="btn btn-quiet reading-filter-toggle"
              aria-expanded={chromeOpen}
              aria-controls="reading-filters"
              title={chromeOpen ? '收起筛选' : '展开筛选'}
              onClick={() => setChromeOpen((v) => !v)}
            >
              {chromeOpen ? '收起筛选' : '筛选'}
              {panelFilters > 0 && <span className="reading-filter-count">{panelFilters}</span>}
            </button>
          </div>
        </div>

        <div className="reading-feed">
          <Section
            title={isSearch ? searchTitle : meta.label}
            count={countLabel}
            tools={
              isSearch
                ? data && <span>{searchReason}</span>
                : !error && meta.hint && <span>{meta.hint}</span>
            }
          >
            {error ? (
              <Failed
                what={isSearch ? '搜索结果' : tab === 'clusters' ? '同话题' : '文章列表'}
                error={error}
                onRetry={reload}
              />
            ) : !listData ? (
              <Loading />
            ) : isSearch ? (
              <>
                {searchMeta?.terms?.length > 0 && (
                  <p className="reading-search-terms">
                    <span className="reading-search-k">命中</span>
                    {searchMeta.terms.slice(0, 8).map((t) => (
                      <span className="tag" key={t}>
                        {t}
                      </span>
                    ))}
                  </p>
                )}
                {searchMeta?.rewritten && searchMeta.rewritten !== q && (
                  <p className="reading-search-rewrite">
                    原始「{q}」→ 改写「<b>{searchMeta.rewritten}</b>」
                  </p>
                )}
                {items.length === 0 ? (
                  <Empty
                    hint={
                      <>
                        没有匹配的文章。
                        {!ai && (
                          <>
                            {' '}
                            试试{' '}
                            <button
                              type="button"
                              className="linklike"
                              onClick={() => setParam('ai', '1')}
                            >
                              AI 改写搜索
                            </button>
                            。
                          </>
                        )}
                        {(source || category) && (
                          <> 或去掉来源 / 分类筛选再试。</>
                        )}
                      </>
                    }
                  >
                    「{q}」没找到结果。
                  </Empty>
                ) : (
                  <>
                    {items.map((a, i) => (
                      <Segment
                        key={a.id}
                        article={a}
                        index={i + 1}
                        peers={peers}
                        peersLabel={searchPeersLabel}
                      />
                    ))}
                    <More
                      loaded={items.length}
                      pageSize={pageSize}
                      onMore={(next) => setParam('n', String(next))}
                    />
                  </>
                )}
              </>
            ) : tab === 'clusters' ? (
              items.length === 0 ? (
                <Empty
                  hint={
                    <>
                      按 cluster_hint 分组，需要先跑一次聚类。去{' '}
                      <Link to="/pipeline">「管线」</Link> 跑一次聚类。
                    </>
                  }
                >
                  还没有同话题聚合。
                </Empty>
              ) : (
                <>
                  <div className="reading-cluster-list">
                    {items.map((c, i) => (
                      <ClusterRow
                        key={c.cluster_key}
                        cluster={c}
                        index={i + 1}
                        from={location.pathname + location.search}
                      />
                    ))}
                  </div>
                  <More
                    loaded={items.length}
                    pageSize={pageSize}
                    onMore={(next) => setParam('n', String(next))}
                  />
                </>
              )
            ) : items.length === 0 ? (
              <Empty hint={emptyFor().hint}>{emptyFor().title}</Empty>
            ) : (
              <>
                {items.map((a, i) => (
                  <Segment
                    key={a.id}
                    article={a}
                    index={i + 1}
                    peers={peers}
                    peersLabel={meta.label}
                  />
                ))}
                <More
                  loaded={items.length}
                  pageSize={pageSize}
                  onMore={(next) => setParam('n', String(next))}
                />
              </>
            )}
          </Section>
        </div>

        <aside className="reading-rail" aria-label="筛选与同话题索引">
          <div
            className="reading-filters"
            id="reading-filters"
            data-open={chromeOpen ? 'true' : undefined}
          >
            <Section
              title="筛选"
              count={panelFilters > 0 ? `${panelFilters} 个条件` : undefined}
              tools={
                filtersActive ? (
                  <button type="button" className="linklike" onClick={onClearAll}>
                    清除全部
                  </button>
                ) : undefined
              }
            >
              <div className="reading-filter-body">
                <div className="field reading-filter-search">
                  <label className="field-label" htmlFor="reading-q">
                    关键词
                  </label>
                  <div className="reading-search-wrap">
                    <input
                      id="reading-q"
                      className="input"
                      type="search"
                      value={qDraft}
                      placeholder="例如 Jev、Polymarket、agent"
                      onChange={(e) => onQChange(e.target.value)}
                      onBlur={(e) => commitQ(e.target.value)}
                      onKeyDown={(e) => {
                        if (e.key === 'Enter') {
                          e.preventDefault()
                          commitQ(e.currentTarget.value)
                        }
                      }}
                    />
                    {qDraft && (
                      <button
                        type="button"
                        className="reading-search-clear"
                        aria-label="清除关键词"
                        onClick={() => {
                          setQDraft('')
                          commitQ('')
                        }}
                      >
                        ×
                      </button>
                    )}
                  </div>
                </div>

                <div className="field">
                  <span className="field-label" id="reading-engine-label">
                    搜索方式
                  </span>
                  <div
                    className="reading-toggles"
                    role="group"
                    aria-labelledby="reading-engine-label"
                  >
                    <button
                      type="button"
                      className="reading-toggle"
                      aria-pressed={!ai}
                      onClick={() => setParam('ai', '')}
                    >
                      关键词
                    </button>
                    <button
                      type="button"
                      className="reading-toggle"
                      aria-pressed={ai}
                      onClick={() => setParam('ai', '1')}
                      title="让 LLM 改写查询并重排结果"
                    >
                      AI 改写
                    </button>
                  </div>
                </div>

                <div className="field">
                  <label className="field-label" htmlFor="reading-source">
                    来源
                  </label>
                  <select
                    id="reading-source"
                    className="select"
                    value={source}
                    onChange={(e) => setParam('source', e.target.value)}
                  >
                    <option value="">全部来源</option>
                    {sourceOptions.map((s) => (
                      <option key={s} value={s}>
                        {s}
                      </option>
                    ))}
                  </select>
                </div>

                <div className="field">
                  <label className="field-label" htmlFor="reading-category">
                    分类
                  </label>
                  <select
                    id="reading-category"
                    className="select"
                    value={category}
                    onChange={(e) => setParam('category', e.target.value)}
                  >
                    <option value="">全部分类</option>
                    {CATEGORY_ENUM.map((c) => (
                      <option key={c} value={c}>
                        {c}
                      </option>
                    ))}
                  </select>
                </div>

                <div className="field">
                  <span className="field-label" id="reading-state-label">
                    状态
                  </span>
                  <div
                    className="reading-toggles"
                    role="group"
                    aria-labelledby="reading-state-label"
                  >
                    <button
                      type="button"
                      className="reading-toggle"
                      aria-pressed={unread}
                      onClick={() => setParam('unread', unread ? '' : '1')}
                      title="只看本设备还没打开过的"
                    >
                      未读
                    </button>
                    <button
                      type="button"
                      className="reading-toggle"
                      aria-pressed={starred}
                      onClick={() => setParam('starred', starred ? '' : '1')}
                      title="只看本设备收藏过的"
                    >
                      已收藏
                    </button>
                  </div>
                </div>
              </div>
            </Section>
          </div>

          <div className="reading-topics">
            {tab !== 'clusters' && (
              <Section
                title="同话题"
                count={railClusters.data ? `${railClusters.data.length} 组` : undefined}
                tools={
                  <Link className="reading-rail-link" to={`/reading?${clusterLink}`}>
                    全部 →
                  </Link>
                }
              >
                {railClusters.error ? (
                  <p className="reading-note">
                    同话题读取失败（{railClusters.error}）—— 筛选与正文不受影响。
                  </p>
                ) : !railClusters.data ? (
                  <p className="reading-note">读取中…</p>
                ) : railClusters.data.length === 0 ? (
                  <p className="reading-note">还没有同话题聚合；聚类跑完之后会出现在这里。</p>
                ) : (
                  <ul className="reading-cluster-mini">
                    {railClusters.data
                      .filter((c) => c?.best?.id != null)
                      .map((c) => (
                        <li key={c.cluster_key}>
                          <Link
                            to={`/reading/${c.best.id}`}
                            state={{ from: location.pathname + location.search }}
                          >
                            <span className="reading-cluster-mini-label">
                              {c.cluster_label || c.cluster_key}
                            </span>
                            <span className="reading-cluster-mini-title">{c.best.title}</span>
                            <span className="reading-cluster-mini-meta">
                              {c.member_count} 篇 · {c.best.source}
                            </span>
                          </Link>
                        </li>
                      ))}
                  </ul>
                )}
              </Section>
            )}
          </div>
        </aside>
      </div>
    </div>
  )
}

/* ------------------------------------------------------------------ */

/** 同话题视图的一行：组名、组里最好的一篇、成员数。 */
function ClusterRow({ cluster, index, from }) {
  const best = cluster.best || {}
  return (
    <Link className="reading-cluster-row" to={`/reading/${best.id}`} state={{ from }}>
      <span className="reading-cluster-cue">{String(index).padStart(2, '0')}</span>
      <span className="reading-cluster-body">
        <span className="reading-cluster-micro">
          <span>{best.source}</span>
          {best.category && <span className="tag tag-plain">{best.category}</span>}
          <span>{day(best.pub_date)}</span>
        </span>
        <span className="reading-cluster-name">{cluster.cluster_label || cluster.cluster_key}</span>
        <span className="reading-cluster-best">{best.title}</span>
      </span>
      <span className="reading-cluster-fact">{cluster.member_count} 篇</span>
    </Link>
  )
}

/* ------------------------------------------------------------------ */

/**
 * 到底了就说到底了，还有就说还能再加载多少 —— 列表不在沉默里截断。
 */
function More({ loaded, pageSize, onMore }) {
  if (loaded === 0) return null
  if (loaded < pageSize) {
    return <p className="reading-list-end">已显示全部 {n(loaded)} 条</p>
  }
  if (pageSize >= MORE_CAP) {
    return (
      <p className="reading-list-end">
        已显示 {n(loaded)} 条（上限 {MORE_CAP} 条）；用来源或分类筛选收窄范围。
      </p>
    )
  }
  return (
    <div className="reading-more">
      <button type="button" className="btn btn-quiet" onClick={() => onMore(pageSize + MORE_STEP)}>
        加载更多（再 {MORE_STEP} 条）
      </button>
      <span className="reading-more-count">已显示 {n(loaded)} 条</span>
    </div>
  )
}
