import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { Link, useLocation, useNavigate, useParams } from 'react-router-dom'
import { Divider, Failed, Icon, Loading, Pill, Scores, day, getSessionId, n } from '../ui'

/**
 * 文章详情 — the entry, plus everything the model decided about it.
 *
 * 阅读是一个循环：从列表点开一条，读完接着读下一条。为了让这个循环不必
 * 每次退列表再找位置，列表把「点进来时那一屏条目的顺序」随链接带进来
 * （`peers`）；详情页据此给出 上一篇/下一篇（页首 + 文末）与键盘 ←/→。
 * 直接打开详情（没有来源列表）时这些控件不出现，页面保持原样。
 *
 * Reading behaviour is reported here (view / dwell / star). It is the
 * reason the ranking is personal, so it is wired carefully: the
 * session id is passed in, and every call is allowed to fail silently
 * rather than take the page down — except the star, which is the one
 * signal the reader set on purpose and therefore gets told the truth
 * when it does not stick.
 */
export default function ArticleDetail() {
  const { id } = useParams()
  const location = useLocation()
  const nav = useNavigate()
  // `detail` remembers which id it belongs to: a flip changes the route param
  // a render before the new fetch settles, and the previous article must never
  // be shown under the new URL (that is what a plain `article` state does).
  const [detail, setDetail] = useState({ id: null, article: null, error: null })
  const [siblings, setSiblings] = useState([])
  // 「同分类其它 N 条」 —— cluster_hint 缺失时的 fallback，不让 section 直接消失
  const [relatedByCat, setRelatedByCat] = useState([])
  // The button's state belongs to the server: it is hydrated from the
  // article payload and only flipped optimistically *after* a write that is
  // then confirmed. Locally guessing `false` on mount is what made a saved
  // favorite read as cancelled every time the page was re-opened.
  const [starred, setStarred] = useState(false)
  const [starBusy, setStarBusy] = useState(false)
  const [starError, setStarError] = useState(null)
  const session = useRef(getSessionId())
  const openedAt = useRef(Date.now())

  const article = detail.id === id ? detail.article : null
  const error = detail.id === id ? detail.error : null

  /**
   * 从哪来回哪去：Entry 把列表的 URL（含 tab 与筛选）随链接带过来，所以
   * 返回不会把读者丢到一个默认视图里。直接打开详情（没有来源）时回阅读。
   */
  const from = location.state?.from
  const backLabel = !from
    ? '返回阅读'
    : from.startsWith('/articles')
      ? '返回阅读'
      : from.startsWith('/briefing/archive')
        ? '返回往期'
        : from.startsWith('/briefing')
          ? '返回早报'
          : from.startsWith('/dashboard')
            ? '返回全局'
            : '返回'
  const goBack = useCallback(() => nav(from || '/articles'), [nav, from])

  /**
   * 翻页的上下文完全来自列表：`peers` 是那一屏条目的有序 id + 标题，
   * `peersLabel` 说明这是哪份顺序（推荐 / 热门 / 今日早报…）。它住在
   * router state 而不是 URL 里 —— 顺序是列表的临时上下文，不该进地址栏；
   * 又因为 state 由 history entry 携带，刷新详情页也还能继续翻。
   *
   * 当前 id 不在 peers 里（例如从「同话题」跳到一篇不在本屏的版本）时
   * pager 为 null：宁可不显示，也不拿错误的邻居糊弄。
   */
  const pager = useMemo(() => {
    const peers = location.state?.peers
    if (!Array.isArray(peers) || peers.length < 2) return null
    const index = peers.findIndex((p) => p && String(p.id) === String(id))
    if (index < 0) return null
    return {
      peers,
      index,
      label: typeof location.state?.peersLabel === 'string' ? location.state.peersLabel : '',
      prev: index > 0 ? peers[index - 1] : null,
      next: index < peers.length - 1 ? peers[index + 1] : null,
    }
  }, [location.state, id])

  // 翻页用 replace 而不是 push：阅读循环的「后退」是回到它出发的那份列表，
  // 页内的 上一篇 已经承担了往回翻。这样翻十篇也不会在历史里堆十条记录。
  const flipTo = useCallback(
    (targetId) => {
      if (targetId == null) return
      nav(`/articles/${targetId}`, { replace: true, state: location.state })
    },
    [nav, location.state],
  )

  // 从列表中部点进详情、或在详情里翻页：都从新页面的顶部开始读。
  useEffect(() => {
    window.scrollTo(0, 0)
  }, [id])

  // ←/→ 翻页：键盘读者不必把手指移到按钮上。输入控件里不劫持。
  useEffect(() => {
    if (!pager) return undefined
    const onKey = (e) => {
      if (e.defaultPrevented || e.metaKey || e.ctrlKey || e.altKey || e.shiftKey) return
      const t = e.target
      if (
        t &&
        typeof t.closest === 'function' &&
        t.closest('input, textarea, select, [contenteditable="true"]')
      ) {
        return
      }
      if (e.key === 'ArrowLeft' && pager.prev) {
        e.preventDefault()
        flipTo(pager.prev.id)
      } else if (e.key === 'ArrowRight' && pager.next) {
        e.preventDefault()
        flipTo(pager.next.id)
      }
    }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [pager, flipTo])

  useEffect(() => {
    let alive = true
    setDetail({ id, article: null, error: null })
    setSiblings([])
    setRelatedByCat([])
    setStarred(false)
    setStarError(null)

    // `session` rides along so the payload says whether *this device* has
    // already starred the row. Without it the API has no read state to
    // report and `starred` falls back to false.
    const sid = session.current
    const qs = sid ? `?session=${encodeURIComponent(sid)}` : ''
    fetch(`/api/articles/${id}${qs}`)
      .then((r) => (r.ok ? r.json() : Promise.reject(new Error(`HTTP ${r.status}`))))
      .then((a) => {
        if (!alive) return
        setDetail({ id, article: a, error: null })
        setStarred(a?.starred === true)
        openedAt.current = Date.now()
        sendSignal(session.current, id, 'view')
        // Siblings are a property of the loaded article, so they are
        // fetched after it arrives — not read off a stale state value.
        if (a?.cluster_hint) {
          fetch(`/api/articles/${id}/siblings`)
            .then((r) => (r.ok ? r.json() : []))
            .then((s) => alive && setSiblings(Array.isArray(s) ? s : []))
            .catch(() => alive && setSiblings([]))
        } else if (a?.category) {
          // 没聚过类就退到「同分类其它 N 条」 —— 同一类不空才显示，
          // 否则下方 section 干脆不渲染。请求要排除自己，否则第一行就是
          // 当前文章，读者会以为页面坏了。
          const cqs = `category=${encodeURIComponent(a.category)}&limit=6${sid ? `&session=${encodeURIComponent(sid)}` : ''}`
          fetch(`/api/articles?${cqs}`)
            .then((r) => (r.ok ? r.json() : []))
            .then((list) => {
              if (!alive) return
              const arr = Array.isArray(list) ? list : []
              setRelatedByCat(arr.filter((x) => x && x.id !== a.id).slice(0, 5))
            })
            .catch(() => alive && setRelatedByCat([]))
        }
      })
      .catch((e) => alive && setDetail({ id, article: null, error: e.message || String(e) }))

    return () => {
      alive = false
    }
  }, [id])

  // Dwell is reported on the way out, with the real time spent.
  useEffect(() => {
    const sid = session.current
    return () => {
      const seconds = Math.round((Date.now() - openedAt.current) / 1000)
      if (seconds < 2) return
      sendSignal(sid, id, 'dwell', seconds, true)
    }
  }, [id])

  /**
   * 页首的一行：返回 + 翻页。它必须在读取中/读取失败时也在 —— 翻页控件
   * 如果跟着正文一起消失，翻到一篇抓取失败的文章就再也翻不动了。
   */
  const readingNav = (
    <div className="detail-nav">
      <button type="button" className="detail-back linklike" onClick={goBack}>
        ← {backLabel}
      </button>
      {pager && (
        <div
          className="detail-pager"
          role="group"
          aria-label={`翻页：第 ${pager.index + 1} 篇，共 ${pager.peers.length} 篇`}
        >
          <button
            type="button"
            className="pager-step"
            onClick={() => flipTo(pager.prev?.id)}
            disabled={!pager.prev}
            title={pager.prev ? `上一篇：${pager.prev.title}` : '已经是第一篇'}
          >
            ← 上一篇
          </button>
          <span className="pager-pos num" aria-hidden="true">
            {pager.index + 1} / {pager.peers.length}
          </span>
          <button
            type="button"
            className="pager-step"
            onClick={() => flipTo(pager.next?.id)}
            disabled={!pager.next}
            title={pager.next ? `下一篇：${pager.next.title}` : '已经是最后一篇'}
          >
            下一篇 →
          </button>
        </div>
      )}
    </div>
  )

  if (error)
    return (
      <>
        {readingNav}
        <Failed what="这篇文章" error={error} />
      </>
    )

  if (!article)
    return (
      <>
        {readingNav}
        <Loading>读取文章中…</Loading>
      </>
    )

  const opts = Array.isArray(article.category_options) ? article.category_options : []
  const audience = Array.isArray(article.audience_tags) ? article.audience_tags : []

  /**
   * 收藏 is a toggle the server owns. Starring writes `star`; un-starring
   * writes `skip` — the same pair the backend folds into "newest decision
   * wins" (see `signals._star_decisions`). The flip here is optimistic so
   * the button answers immediately, but it is rolled back when the write
   * fails: showing 已收藏 for a star that never landed is precisely the bug
   * this page used to have.
   */
  const onStar = async () => {
    if (starBusy) return
    const next = !starred
    setStarred(next)
    setStarBusy(true)
    setStarError(null)
    // keepalive on the way out too: on a phone, tapping 收藏 and immediately
    // backgrounding the page is normal, and a dropped POST is a star the
    // reader believes they saved.
    const ok = await sendSignal(session.current, id, next ? 'star' : 'skip', next ? 1 : undefined, true)
    setStarBusy(false)
    if (!ok) {
      setStarred(!next)
      setStarError(next ? '收藏没保存成功，请再试一次。' : '取消收藏没保存成功，请再试一次。')
    }
  }

  return (
    <>
      {readingNav}

      {/* 翻页是本页唯一会变的位置事实：读屏用户需要被告知「现在是第几篇」。 */}
      {pager && (
        <p className="sr-only" role="status">
          第 {pager.index + 1} 篇，共 {pager.peers.length} 篇：{article.title}
        </p>
      )}

      <div className="detail-source">
        <span>{article.source}</span>
        {article.category && <Pill kind="cat">{article.category}</Pill>}
        {article.cluster_hint && <Pill kind="cluster">同话题 {article.cluster_hint}</Pill>}
        {article.attention_score == null && (
          <span className="absent">
            关注度未评估
            <span className="sr-only">（关注度还没有评估过这一条）</span>
          </span>
        )}
        <button
          className="star"
          aria-pressed={starred}
          onClick={onStar}
          disabled={starBusy}
          title={starred ? '取消收藏' : '收藏这篇'}
        >
          <Icon name="star" />
          {starred ? '已收藏' : '收藏'}
        </button>
        {starError && (
          <span className="star-note" role="alert">
            {starError}
          </span>
        )}
      </div>

      <h1 className="detail-title">
        <a href={article.link} target="_blank" rel="noreferrer">
          {article.title}
        </a>
      </h1>

      <div className="entry-meta mt-12">
        <span>{day(article.pub_date)}</span>
        {article.markdown_len != null && (
          <>
            <span className="dot" />
            <span>
              {n(article.markdown_len)} 字 / {article.content_lines || '?'} 行
            </span>
          </>
        )}
        {contentState(article) && (
          <>
            <span className="dot" />
            <span
              className={article.content_status === 'ok' ? undefined : 'absent'}
              title={
                article.content_status === 'nav_only'
                  ? '抓回来的正文只有导航/模板，没有实质内容'
                  : article.content_status === 'blocked'
                    ? '抓取被站点拒绝（403/登录墙）'
                    : '正文抓取失败'
              }
            >
              {contentState(article)}
            </span>
          </>
        )}
        {article.confidence != null && (
          <>
            <span className="dot" />
            <span>分类置信度 {Math.round(article.confidence * 100)}</span>
          </>
        )}
        {article.link && (
          <>
            <span className="dot" />
            <a href={article.link} target="_blank" rel="noreferrer">
              原文
            </a>
          </>
        )}
      </div>

      {article.summary_zh && <p className="detail-summary">{article.summary_zh}</p>}

      {article.content_summary && (
        <section className="section">
          <Divider
            name="原文提取"
            count={article.content_source === 'firecrawl' ? 'Firecrawl' : '已抓取正文'}
          />
          <pre className="source-summary">{article.content_summary}</pre>
        </section>
      )}

      <section className="section">
        <Divider name="分数" count="LLM 评估" />
        <Scores article={article} />
      </section>

      {(opts.length > 0 || audience.length > 0) && (
        <section className="section">
          <Divider name="分类决策" count={`${opts.length} 个候选`} />
          {audience.length > 0 && (
            <div className="entry-meta mt-14">
              <span>谁会读</span>
              {audience.map((t) => (
                <Pill key={t} kind="audience">
                  {t}
                </Pill>
              ))}
            </div>
          )}
          <div className="rows mt-10">
            {opts.map((o) => {
              const p = Math.round((o.probability || 0) * 100)
              const top = o.category === article.category
              return (
                <div className="row row-choice" key={o.category}>
                  <span className="row-name">
                    {o.category}
                    {top && <span className="row-sub">当前分类</span>}
                  </span>
                  <span className="scale-track on-paper" aria-hidden="true">
                    <span className="scale-fill on-paper" style={{ width: `${p}%` }} />
                  </span>
                  <span className="row-fact">{p}%</span>
                </div>
              )
            })}
          </div>
        </section>
      )}

      {siblings.length > 0 && (
        <section className="section">
          <Divider name="同话题的其他版本" count={`${siblings.length} 篇`} />
          <div className="rows">
            {siblings.map((s) => (
              <Link
                className="row row-rule"
                key={s.id}
                to={`/articles/${s.id}`}
                state={location.state}
              >
                <span className="row-name">
                  {s.title}
                  <span className="row-sub">
                    {s.source} · {day(s.pub_date)}
                  </span>
                </span>
                <span className="row-fact">{s.category || '未分类'}</span>
              </Link>
            ))}
          </div>
        </section>
      )}

      {/* 没有 cluster_hint 时退到「同分类其它 N 条」：让 section 不真空。
          否则分类就只活在这一处，看不到它的邻居。 */}
      {siblings.length === 0 && relatedByCat.length > 0 && (
        <section className="section">
          <Divider
            name="同分类的其他文章"
            count={`${relatedByCat.length} 篇`}
          >
            <span className="divider-count">未参与聚类 · {article.category}</span>
          </Divider>
          <div className="rows">
            {relatedByCat.map((s) => (
              <Link
                className="row row-rule"
                key={s.id}
                to={`/articles/${s.id}`}
                state={location.state}
              >
                <span className="row-name">
                  {s.title}
                  <span className="row-sub">
                    {s.source} · {day(s.pub_date)}
                  </span>
                </span>
                <span className="row-fact">{s.category || '未分类'}</span>
              </Link>
            ))}
          </div>
        </section>
      )}

      {(article.content || article.summary) && (
        <details className="source-block">
          <summary>
            {article.content ? '原文（完整 markdown）' : '摘要（原文未抓取）'}
          </summary>
          <pre className="source-text">{article.content || article.summary}</pre>
        </details>
      )}

      {/* 文末的翻页：读完一篇之后，下一篇就在手指下面，而不是要退回列表。 */}
      {pager && <ReadingFoot pager={pager} onFlip={flipTo} onBack={goBack} />}
    </>
  )
}

/* ------------------------------------------------------------------ */

/**
 * 文末的「继续读」：两边各给一个方向和标题，中间是这份顺序里的位置。
 * 到最后一条时右侧变成「回列表继续阅读」—— 列表里的「加载更多」是同一
 * 份顺序的下一段，假装还有下一篇比说清楚更糟。
 */
function ReadingFoot({ pager, onFlip, onBack }) {
  const { prev, next, peers, index, label } = pager
  return (
    <nav className="detail-continue" aria-label="继续阅读">
      <p className="detail-continue-pos">
        {label && <>按「{label}」顺序 · </>}第 <span className="num">{index + 1}</span> 篇 / 共{' '}
        {peers.length} 篇
      </p>
      <div className="detail-continue-nav">
        <button
          type="button"
          className="continue-step"
          onClick={() => prev && onFlip(prev.id)}
          disabled={!prev}
        >
          <span className="continue-dir">← 上一篇</span>
          <span className="continue-title">{prev ? prev.title : '已经是第一篇'}</span>
        </button>
        {next ? (
          <button
            type="button"
            className="continue-step continue-next"
            onClick={() => onFlip(next.id)}
          >
            <span className="continue-dir">下一篇 →</span>
            <span className="continue-title">{next.title}</span>
          </button>
        ) : (
          <button type="button" className="continue-step continue-next" onClick={onBack}>
            <span className="continue-dir">已是最后一条</span>
            <span className="continue-title">回列表继续阅读 →</span>
          </button>
        )}
      </div>
    </nav>
  )
}

/* ------------------------------------------------------------------ */

/**
 * One honest line about whether the original body is actually on disk.
 * `content_status` is written by enrich.py: ok | nav_only | blocked | error.
 */
function contentState(a) {
  const chars = a.markdown_len || (a.content ? a.content.length : 0)
  if (a.content_status === 'nav_only') return '正文只有导航'
  if (a.content_status === 'blocked') return '原文被拒绝'
  if (a.content_status === 'error') return '原文抓取失败'
  if (chars > 0) return `原文 ${a.content_source === 'firecrawl' ? 'Firecrawl' : 'HTTP'} 已存`
  if (a.fetch_status === 403 || a.fetch_status === 404) return `原文丢失（${a.fetch_status}）`
  return null
}

/* ------------------------------------------------------------------ */

/**
 * Report a reading event. Takes the session id and the article id as
 * arguments — the old version reached for a ref that did not exist in
 * its scope, so every signal threw and was swallowed.
 *
 * Returns whether the event was accepted. Reading may fail silently, but
 * the caller needs to know: a star the server rejected must not keep
 * looking saved. A non-2xx response is a failure too, which the previous
 * `await fetch(...)` never checked.
 */
async function sendSignal(session, articleId, event, value, keepalive = false) {
  try {
    const r = await fetch('/api/signals', {
      method: 'POST',
      keepalive,
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        article_id: Number(articleId),
        event,
        value,
        session,
      }),
    })
    return r.ok
  } catch {
    /* reading must never break because a signal did not land */
    return false
  }
}
