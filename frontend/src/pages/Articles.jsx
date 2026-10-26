import { useEffect, useMemo, useRef, useState } from 'react'
import { Link, useLocation, useSearchParams } from 'react-router-dom'
import {
  CATEGORY_ENUM,
  Divider,
  Empty,
  Entry,
  Failed,
  Loading,
  PageHead,
  getSessionId,
  readingPeers,
  useApi,
  useScrollMemory,
} from '../ui'

/**
 * 阅读 — the entries themselves.
 *
 * Views are URL state, so a view is shareable, survives a refresh and
 * works with the keyboard for free. This is the phone's main screen,
 * and the same composition widens for a desktop.
 */

const TABS = [
  { id: 'for-you', label: '推荐', feed: 'for-you' },
  { id: 'trending', label: '热门', feed: 'trending' },
  { id: 'fresh', label: '最新', feed: 'fresh' },
  { id: 'starred', label: '已收藏', feed: 'starred' },
  { id: 'all', label: '全部', feed: null },
  { id: 'clusters', label: '同话题', feed: null },
]

/* 每次「加载更多」加多少，以及最多加载到多少（再多就该用筛选收窄了）。 */
const MORE_STEP = 50
const MORE_CAP = 300

/**
 * Why a view is empty, told honestly.
 *
 * "最新" no longer gets a special empty state: the server drops the
 * attention >= 0.3 restriction while no article has an attention score at
 * all, so an empty result there really does mean "no classified entries
 * yet" (or the filters excluded everything) — the generic copy is correct.
 */
function emptyFor(filtersActive, tab) {
  if (filtersActive) {
    return {
      title: '这个筛选下没有条目。',
      hint: '去掉来源或分类筛选再试；也可以换一个视图。',
    }
  }
  if (tab === 'starred') {
    return {
      title: '还没有收藏的文章。',
      hint: <>在文章详情页点「收藏」就会出现在这里。</>,
    }
  }
  return {
    title: '还没有可显示的条目。',
    hint: (
      <>
        去 <Link to="/jobs">「任务」页</Link> 触发一次分类任务。
      </>
    ),
  }
}

export default function Articles() {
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
   * (`ai=1` for LLM-expand+rerrank). `q` is debounced 350ms before it lands
   * in the URL, so a fast typist doesn't fire one request per keystroke.
   * AI mode flips immediately — it's a one-shot decision, not a stream.
   */
  const [qDraft, setQDraft] = useState(q)
  const qTimer = useRef(null)
  useEffect(() => { setQDraft(q) }, [q])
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

  // 手机上筛选面板默认收起；视图 tab 常显 —— 它们是"看哪一栏"，不是筛选，
  // 不该被折进「筛选」后面（手机上曾经一个字一行竖排，等于没有入口）。
  const [chromeOpen, setChromeOpen] = useState(false)

  // 来源选项来自 API，不再硬编码（硬编码会与真实来源漂移）。
  const sidebar = useApi('/api/sidebar')
  const sourceOptions = (sidebar.data?.sources || []).map((s) => s.name)
  if (source && !sourceOptions.includes(source)) sourceOptions.unshift(source)

  /**
   * 「加载更多」= 把 limit 往上长，而不是翻页：同一查询的前 N 条永远稳定，
   * 不必给 feed 端点加 offset，也没有翻页游标的位移问题。
   */
  const pageSize = Math.max(MORE_STEP, Number(params.get('n')) || MORE_STEP)

  // Session id is required for the per-device read/starred annotations. The
  // list endpoints silently drop it when the row's read state is unknown,
  // so an old build that doesn't pass it just shows a flat list — no error.
  const session = useMemo(() => getSessionId(), [])

  // Searching takes a separate endpoint and doesn't compose with the feed
  // modes: if `q` is set, everything else is a filter on the search result.
  const isSearch = q.length > 0
  const inStarredView = tab === 'starred'

  const qs = new URLSearchParams()
  qs.set('limit', String(pageSize))
  if (session) qs.set('session', session)
  if (source) qs.set('source', source)
  if (category) qs.set('category', category)
  if (unread) qs.set('unread', '1')
  // 已收藏 normally constrains the request through `feed=starred`. Search has
  // no feed, so inside that tab it has to be passed as an explicit filter —
  // otherwise searching from 已收藏 quietly returned the whole corpus.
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

  const { data, error, loading, reload } = useApi(url)
  // Search wraps the list in {items, terms, engine, ...}; everything else
  // returns a bare array. Normalise here so the rest of the component is
  // unaware of which endpoint it just talked to.
  const searchMeta = isSearch && data && !Array.isArray(data) ? {
    terms: data.terms || [],
    engine: data.engine || 'like',
    quotaBlocked: data.quota_blocked === true,
  } : null
  const items = useMemo(() => {
    if (!data) return []
    if (isSearch) return Array.isArray(data.items) ? data.items : []
    return Array.isArray(data) ? data : []
  }, [data, isSearch])

  const filtersActive = Boolean(source || category || q || unread || starred || isSearch)
  // 筛选按钮上的数字只数面板里的条件；「只看未读」有自己的开关，不再重复计。
  const panelFilters = [source, category, q, starred].filter(Boolean).length

  // 本轮可见条目的顺序随链接交给详情页，让它在原地翻上一篇/下一篇。
  const peers = useMemo(() => readingPeers(items), [items])

  /**
   * 回到列表时接回原来的位置（离开时记，加载出内容后再恢复）。key 按"视图"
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

  return (
    <>
      {/* 手机首屏只留标题：band 是全景的管家，事实住它那里。 */}
      <PageHead
        title="阅读"
        lede="推荐按 rank_score 排序；没评估过的分数会说「未评估」，不会被当成 0。"
        phoneLean
      />

      {/* 视图 tabs 永远在场：手机上横向滚动，右侧是「只看未读」与「筛选」。 */}
      <div className="reading-bar">
        <nav className="tabs" aria-label="阅读视图">
          {TABS.map((t) => {
            const next = new URLSearchParams(params)
            next.set('tab', t.id)
            return (
              <Link
                key={t.id}
                className="tab"
                to={`/articles?${next}`}
                aria-current={t.id === tab ? 'page' : undefined}
              >
                {t.label}
              </Link>
            )
          })}
        </nav>

        {/* 已读条目不再挡路：手机上一键「只看未读」，不用翻进筛选面板。 */}
        <button
          type="button"
          className="quick-toggle"
          aria-pressed={unread}
          title="只看本设备还没打开过的条目"
          onClick={() => setParam('unread', unread ? '' : '1')}
        >
          只看未读
        </button>

        <button
          type="button"
          className="filter-toggle"
          aria-expanded={chromeOpen}
          aria-controls="reading-filters"
          title={chromeOpen ? '收起筛选' : '展开筛选'}
          onClick={() => setChromeOpen((v) => !v)}
        >
          筛选
          {panelFilters > 0 && <span className="filter-count">{panelFilters}</span>}
        </button>
      </div>

      <div className="view-chrome" id="reading-filters" data-open={chromeOpen || undefined}>
        <div className="filters">
          <div className="field grow search-field">
            <label className="field-label" htmlFor="f-q">
              搜索
            </label>
            <input
              id="f-q"
              type="search"
              value={qDraft}
              placeholder="关键词 · 例如 Jev、Polymarket、agent"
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
                className="quiet search-clear"
                onClick={() => { setQDraft(''); commitQ('') }}
                aria-label="清除搜索"
              >
                ×
              </button>
            )}
          </div>
          <div className="field" role="group" aria-label="搜索方式">
            <span className="field-label">方式</span>
            <div className="seg">
              <button
                type="button"
                className="seg-btn"
                aria-pressed={!ai}
                onClick={() => setParam('ai', '')}
              >
                关键词
              </button>
              <button
                type="button"
                className="seg-btn"
                aria-pressed={ai}
                onClick={() => setParam('ai', '1')}
                title="让 LLM 改写查询并重排结果"
              >
                AI
              </button>
            </div>
          </div>
          <div className="field" role="group" aria-label="阅读状态">
            <span className="field-label">状态</span>
            <div className="seg">
              <button
                type="button"
                className="seg-btn"
                aria-pressed={unread}
                onClick={() => setParam('unread', unread ? '' : '1')}
                title="只看本设备还没打开过的"
              >
                未读
              </button>
              <button
                type="button"
                className="seg-btn"
                aria-pressed={starred}
                onClick={() => setParam('starred', starred ? '' : '1')}
                title="只看本设备收藏过的"
              >
                已收藏
              </button>
            </div>
          </div>
          <div className="field">
            <label className="field-label" htmlFor="f-source">
              来源
            </label>
            <select
              id="f-source"
              value={source}
              onChange={(e) => setParam('source', e.target.value)}
            >
              <option value="">全部来源</option>
              {sourceOptions.map((s) => (
                <option key={s}>{s}</option>
              ))}
            </select>
          </div>
          <div className="field">
            <label className="field-label" htmlFor="f-cat">
              分类
            </label>
            {/* 分类不必背出来：枚举即选项，选了才生效。 */}
            <select
              id="f-cat"
              value={category}
              onChange={(e) => setParam('category', e.target.value)}
            >
              <option value="">全部分类</option>
              {CATEGORY_ENUM.map((c) => (
                <option key={c}>{c}</option>
              ))}
            </select>
          </div>
          {filtersActive && (
            <button
              className="quiet"
              onClick={() => {
                const next = new URLSearchParams(params)
                next.delete('source')
                next.delete('category')
                next.delete('q')
                next.delete('ai')
                next.delete('unread')
                next.delete('starred')
                setParams(next, { replace: true })
              }}
            >
              清除全部
            </button>
          )}
        </div>
      </div>

      {error ? (
        <Failed what="条目列表" error={error} onRetry={reload} />
      ) : loading && !data ? (
        <Loading />
      ) : isSearch ? (
        <SearchResults
          items={items}
          q={q}
          ai={ai}
          meta={searchMeta}
          activeFilters={filtersActive}
          onClear={() => { setQDraft(''); commitQ('') }}
        />
      ) : tab === 'clusters' ? (
        <>
          <Divider name="同话题" count={`${items.length} 组`} />
          {items.length === 0 ? (
            <Empty
              hint={
                <>
                  按 cluster_hint 分组，需要先跑一次聚类。去{' '}
                  <Link to="/jobs">「任务」页</Link> 点「跑聚类」。
                </>
              }
            >
              还没有同话题聚合。
            </Empty>
          ) : (
            <>
              <div className="rows">
                {items.map((c) => (
                  <Link
                    className="row row-cluster"
                    key={c.cluster_key}
                    to={`/articles/${c.best.id}`}
                    state={{ from: location.pathname + location.search }}
                  >
                    <span className="row-name">
                      {c.cluster_label || c.cluster_key}
                      <span className="row-sub">{c.best.title}</span>
                    </span>
                    <span className="row-fact">{c.member_count} 篇</span>
                  </Link>
                ))}
              </div>
              <More
                loaded={items.length}
                pageSize={pageSize}
                onMore={(next) => setParam('n', String(next))}
              />
            </>
          )}
        </>
      ) : (
        <>
          {/* 排序方式是事实，不是进度：不画一条永远满的尺。 */}
          <Divider name={meta.label} count={`${items.length} 条`}>
            {meta.feed === 'for-you' && (
              <span className="divider-count">按 rank_score 排序</span>
            )}
            {inStarredView && (
              <span className="divider-count">按收藏时间倒序</span>
            )}
          </Divider>
          {items.length === 0 ? (
            <Empty hint={emptyFor(filtersActive, tab).hint}>
              {emptyFor(filtersActive, tab).title}
            </Empty>
          ) : (
            <>
              <div className="rows">
                {items.map((a, i) => (
                  <Entry
                    key={a.id}
                    article={a}
                    index={i + 1}
                    peers={peers}
                    peersLabel={meta.label}
                  />
                ))}
              </div>
              <More
                loaded={items.length}
                pageSize={pageSize}
                onMore={(next) => setParam('n', String(next))}
              />
            </>
          )}
        </>
      )}
    </>
  )
}

/**
 * 搜索结果区。结构和普通视图一样，但顶上的带子要说清「为什么是这些结果」：
 * 是关键词匹配还是 AI 改写，命中了哪些词，命中了几条。空结果时换成「换个
 * 关键词或试试 AI」的引导，不再让用户卡在「没有结果」上。
 *
 * AI 模式还要把「原始查询 → 模型改写」摊开给用户看 —— 模型改坏了的话用户
 * 应该能立刻知道，而不是怀疑「为什么没结果」。
 */
function SearchResults({ items, q, ai, meta, activeFilters, onClear }) {
  const engine = meta?.engine || 'like'
  const terms = meta?.terms || []
  const blocked = !!meta?.quotaBlocked
  // 搜索命中也是一份有序结果：在详情里可以直接顺着翻，顺序与这里一致。
  const peers = readingPeers(items)
  // `rewritten` 是后端 AI 搜索返回的「模型把 q 改写成了什么」；fallback
  // 到 q 自己——没有改写就显示原值，避免「→ →」这种空箭头。
  const rewritten = meta?.rewritten || (ai ? q : null)
  const reason = blocked
    ? 'AI 暂时不可用（额度耗尽），已退回关键词'
    : engine === 'ai'
      ? 'LLM 改写 + 重排'
      : '关键词匹配'
  return (
    <>
      <Divider
        name={ai ? `AI 搜索：${q}` : `搜索：${q}`}
        count={`${items.length} 条`}
      >
        <span className="divider-count">{reason}</span>
      </Divider>
      {rewritten && rewritten !== q && (
        <p className="page-lede search-rewrite">
          原始：<span className="search-rewrite-orig">{q}</span>
          {' → '}
          改写：<span className="search-rewrite-new">{rewritten}</span>
        </p>
      )}
      {terms.length > 0 && (
        <p className="page-lede search-terms">
          命中：{terms.slice(0, 8).map((t) => (
            <span className="search-term" key={t}>{t}</span>
          ))}
        </p>
      )}
      {items.length === 0 ? (
        <Empty
          hint={
            <>
              没有匹配的文章。
              {!ai && (
                <>
                  {' '}试试 <button className="linklike" onClick={() => {
                    const next = new URLSearchParams(window.location.search)
                    next.set('ai', '1')
                    window.location.search = '?' + next.toString()
                  }}>「AI 搜索」</button> 让模型改写一下查询？
                </>
              )}
              {activeFilters && (
                <>
                  {' '}或先 <button className="linklike" onClick={onClear}>清除关键词</button>。
                </>
              )}
            </>
          }
        >
          「{q}」没找到结果。
        </Empty>
      ) : (
        <div className="rows">
          {items.map((a, i) => (
            <Entry
              key={a.id}
              article={a}
              index={i + 1}
              peers={peers}
              peersLabel={ai ? 'AI 搜索' : '搜索结果'}
            />
          ))}
        </div>
      )}
    </>
  )
}

/**
 * 到底了就说到底了，还有就说还能再加载多少 —— 列表不在沉默里截断。
 */
function More({ loaded, pageSize, onMore }) {
  if (loaded === 0) return null
  if (loaded < pageSize) {
    return <p className="list-end">已显示全部 {loaded} 条</p>
  }
  if (pageSize >= MORE_CAP) {
    return (
      <p className="list-end">
        已显示 {loaded} 条（上限 {MORE_CAP} 条）；用来源或分类筛选收窄范围。
      </p>
    )
  }
  return (
    <div className="actions list-more">
      <button className="quiet" onClick={() => onMore(pageSize + MORE_STEP)}>
        加载更多（再 {MORE_STEP} 条）
      </button>
      <span className="page-lede flush">
        已显示 {loaded} 条
      </span>
    </div>
  )
}
