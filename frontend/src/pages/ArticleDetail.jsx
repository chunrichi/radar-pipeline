import { useEffect, useRef, useState } from 'react'
import { Link, useLocation, useNavigate, useParams } from 'react-router-dom'
import { Divider, Failed, Icon, Loading, Pill, Scores, day, getSessionId, n } from '../ui'

/**
 * 文章详情 — the entry, plus everything the model decided about it.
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
  const [article, setArticle] = useState(null)
  const [siblings, setSiblings] = useState([])
  // 「同分类其它 N 条」 —— cluster_hint 缺失时的 fallback，不让 section 直接消失
  const [relatedByCat, setRelatedByCat] = useState([])
  const [error, setError] = useState(null)
  // The button's state belongs to the server: it is hydrated from the
  // article payload and only flipped optimistically *after* a write that is
  // then confirmed. Locally guessing `false` on mount is what made a saved
  // favorite read as cancelled every time the page was re-opened.
  const [starred, setStarred] = useState(false)
  const [starBusy, setStarBusy] = useState(false)
  const [starError, setStarError] = useState(null)
  const session = useRef(getSessionId())
  const openedAt = useRef(Date.now())

  /**
   * 从哪来回哪去：Entry 把列表的 URL（含 tab 与筛选）随链接带过来，所以
   * 返回不会把读者丢到一个默认视图里。直接打开详情（没有来源）时回阅读。
   */
  const from = location.state?.from
  const backLabel = !from || from.startsWith('/articles')
    ? '返回阅读'
    : from.startsWith('/briefing')
      ? '返回早报'
      : '返回'
  const goBack = () => nav(from || '/articles')

  useEffect(() => {
    let alive = true
    setArticle(null)
    setError(null)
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
      .then((r) => (r.ok ? r.json() : Promise.reject(`HTTP ${r.status}`)))
      .then((a) => {
        if (!alive) return
        setArticle(a)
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
      .catch((e) => alive && setError(e.message || String(e)))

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

  if (error)
    return (
      <>
        <button type="button" className="detail-back linklike" onClick={goBack}>
          ← {backLabel}
        </button>
        <Failed what="这篇文章" error={error} />
      </>
    )

  if (!article) return <Loading>读取文章中…</Loading>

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
      <button type="button" className="detail-back linklike" onClick={goBack}>
        ← {backLabel}
      </button>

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
              <Link className="row row-rule" key={s.id} to={`/articles/${s.id}`}>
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
              <Link className="row row-rule" key={s.id} to={`/articles/${s.id}`}>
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
    </>
  )
}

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
