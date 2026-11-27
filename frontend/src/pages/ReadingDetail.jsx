import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { Link, useLocation, useNavigate, useParams } from 'react-router-dom'
import {
  Failed,
  Icon,
  Loading,
  SCORE_ROWS,
  Scores,
  Section,
  day,
  getSessionId,
  n,
  pct,
  useApi,
} from '../ui'
import DeepReadPanel from '../deepread'

/**
 * 文章详情 — one entry read as a page.
 *
 * 阅读是一个循环：从列表点开一条，读完接着读下一条。列表把点进来时那一屏
 * 条目的顺序随链接带进来（`peers`），详情据此给出 上一篇/下一篇（页首 + 文末）
 * 与键盘 ←/→；直接打开详情（没有列表来源）时这些控件不出现，页面保持原样。
 *
 * Reading behaviour is reported here (view / dwell / star). The session id is
 * passed in and every call is allowed to fail silently rather than take the
 * page down — except the star, which is the one signal the reader set on
 * purpose and therefore gets told the truth when it does not stick.
 */
export default function ReadingDetail() {
  const { id } = useParams()
  const location = useLocation()
  const nav = useNavigate()
  const session = useMemo(() => getSessionId(), [])

  // 「同分类其它 N 条」 —— cluster_hint 缺失时的 fallback，不让 section 直接消失。
  const [siblings, setSiblings] = useState([])
  const [relatedByCat, setRelatedByCat] = useState([])

  // The button's state belongs to the server: it is hydrated from the article
  // payload and only flipped optimistically *after* a write that is then
  // confirmed. Locally guessing `false` on mount is what made a saved favorite
  // read as cancelled every time the page was re-opened.
  const [starred, setStarred] = useState(false)
  const [starBusy, setStarBusy] = useState(false)
  const [starError, setStarError] = useState(null)

  // 精读 lives in a portal; this page only owns whether it is open.
  const [deepReadOpen, setDeepReadOpen] = useState(false)
  const closeDeepRead = useCallback(() => setDeepReadOpen(false), [])

  const openedAt = useRef(Date.now())
  const viewFor = useRef(null)

  const detailPath = `/api/articles/${id}${
    session ? `?session=${encodeURIComponent(session)}` : ''
  }`
  const { data, error, reload } = useApi(detailPath)
  // A flip changes the route param a render before the new fetch settles; the
  // previous article must never be shown under the new URL.
  const article = data && String(data.id) === String(id) ? data : null
  const gone = Boolean(error && /HTTP 404|HTTP 422/.test(error))

  /**
   * 从哪来回哪去：列表把它的 URL（含 tab 与筛选）随链接带过来，所以返回不会
   * 把读者丢到一个默认视图里。直接打开详情时回阅读。
   */
  const from = location.state?.from
  const backLabel = !from
    ? '返回阅读'
    : from.startsWith('/reading')
      ? '返回阅读'
      : from.startsWith('/today/archive')
        ? '返回往期'
        : from.startsWith('/today')
          ? '返回今日'
          : '返回'
  const goBack = useCallback(() => nav(from || '/reading'), [nav, from])

  /**
   * 翻页的上下文完全来自列表：`peers` 是那一屏条目的有序 id + 标题，
   * `peersLabel` 说明这是哪份顺序（推荐 / 热门 / 今日早报…）。它住在 router
   * state 而不是 URL 里 —— 顺序是列表的临时上下文，不该进地址栏；又因为
   * state 由 history entry 携带，刷新详情页也还能继续翻。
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

  // 翻页用 replace 而不是 push：阅读循环的「后退」是回到它出发的那份列表。
  const flipTo = useCallback(
    (targetId) => {
      if (targetId == null) return
      nav(`/reading/${targetId}`, { replace: true, state: location.state })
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

  // Siblings and the category fallback are properties of the loaded article, so
  // they are fetched after it arrives — not read off a stale state value.
  useEffect(() => {
    setSiblings([])
    setRelatedByCat([])
    if (!article) return undefined
    let alive = true
    const a = article
    if (a.cluster_hint) {
      fetch(`/api/articles/${a.id}/siblings`)
        .then((r) => (r.ok ? r.json() : []))
        .then((s) => alive && setSiblings(Array.isArray(s) ? s : []))
        .catch(() => alive && setSiblings([]))
    } else if (a.category) {
      // 没聚过类就退到「同分类其它 N 条」 —— 排除自己，否则第一行就是当前文章。
      const params = new URLSearchParams({ category: a.category, limit: '6' })
      if (session) params.set('session', session)
      fetch(`/api/articles?${params}`)
        .then((r) => (r.ok ? r.json() : []))
        .then((list) => {
          if (!alive) return
          const arr = Array.isArray(list) ? list : []
          setRelatedByCat(arr.filter((x) => x && x.id !== a.id).slice(0, 5))
        })
        .catch(() => alive && setRelatedByCat([]))
    }
    return () => {
      alive = false
    }
  }, [article, session])

  // The star button follows the server's answer for this device.
  useEffect(() => {
    if (article) setStarred(article.starred === true)
  }, [article?.id, article?.starred])

  // A view is reported once per article load.
  useEffect(() => {
    if (!article) return
    if (viewFor.current === article.id) return
    viewFor.current = article.id
    openedAt.current = Date.now()
    sendSignal(session, article.id, 'view')
  }, [article, session])

  // Dwell is reported on the way out, with the real time spent.
  useEffect(
    () => () => {
      const seconds = Math.round((Date.now() - openedAt.current) / 1000)
      if (seconds < 2) return
      sendSignal(session, id, 'dwell', seconds, true)
    },
    [id, session],
  )

  /**
   * 收藏 is a toggle the server owns. Starring writes `star`; un-starring
   * writes `skip` — the same pair the backend folds into "newest decision
   * wins". The flip here is optimistic so the button answers immediately, but
   * it is rolled back when the write fails: showing 已收藏 for a star that
   * never landed is precisely the bug this page used to have.
   */
  const onStar = async () => {
    if (starBusy || !article) return
    const next = !starred
    setStarred(next)
    setStarBusy(true)
    setStarError(null)
    // keepalive: on a phone, tapping 收藏 and immediately backgrounding the
    // page is normal, and a dropped POST is a star the reader believes saved.
    const ok = await sendSignal(
      session,
      article.id,
      next ? 'star' : 'skip',
      next ? 1 : undefined,
      true,
    )
    setStarBusy(false)
    if (!ok) {
      setStarred(!next)
      setStarError(next ? '收藏没保存成功，请再试一次。' : '取消收藏没保存成功，请再试一次。')
    }
  }

  /**
   * 页首的一行：返回 + 翻页。它必须在读取中/读取失败时也在 —— 翻页控件如果
   * 跟着正文一起消失，翻到一篇抓取失败的文章就再也翻不动了。
   */
  const readingBar = (
    <div className="reading-detail-bar">
      <button type="button" className="linklike reading-back" onClick={goBack}>
        ← {backLabel}
      </button>
      {pager && (
        <div
          className="reading-pager"
          role="group"
          aria-label={`翻页：第 ${pager.index + 1} 篇，共 ${pager.peers.length} 篇`}
        >
          <button
            type="button"
            className="reading-pager-step"
            onClick={() => flipTo(pager.prev?.id)}
            disabled={!pager.prev}
            title={pager.prev ? `上一篇：${pager.prev.title}` : '已经是第一篇'}
          >
            ← 上一篇
          </button>
          <span className="reading-pager-pos num" aria-hidden="true">
            {String(pager.index + 1).padStart(2, '0')} /{' '}
            {String(pager.peers.length).padStart(2, '0')}
          </span>
          <button
            type="button"
            className="reading-pager-step"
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

  if (gone) {
    return (
      <div className="wrap wrap-read reading-detail">
        {readingBar}
        <div className="reading-gone">
          <p className="reading-gone-code">404 · 文章不在</p>
          <h1 className="reading-gone-title display">这篇文章不在了。</h1>
          <p className="reading-gone-note">
            它可能已经被清理，或不在当前收录范围里。回阅读换一篇，或按筛选缩小范围。
          </p>
          <div className="reading-gone-actions">
            <button type="button" className="btn" onClick={goBack}>
              ← {backLabel}
            </button>
            <Link className="btn btn-quiet" to="/reading">
              打开阅读
            </Link>
          </div>
        </div>
      </div>
    )
  }

  if (error) {
    return (
      <div className="wrap wrap-read reading-detail">
        {readingBar}
        <Failed what="这篇文章" error={error} onRetry={reload} />
      </div>
    )
  }

  if (!article) {
    return (
      <div className="wrap wrap-read reading-detail">
        {readingBar}
        <Loading>读取文章中…</Loading>
      </div>
    )
  }

  const opts = Array.isArray(article.category_options) ? article.category_options : []
  const audience = Array.isArray(article.audience_tags) ? article.audience_tags : []
  const measured = SCORE_ROWS.filter((r) => article[r.key] != null).length
  const contentState = contentLabel(article)

  return (
    <div className="wrap wrap-read reading-detail">
      {readingBar}

      {/* 翻页是本页唯一会变的位置事实：读屏用户需要被告知「现在是第几篇」。 */}
      {pager && (
        <p className="sr-only" role="status">
          第 {pager.index + 1} 篇，共 {pager.peers.length} 篇：{article.title}
        </p>
      )}

      <article className="reading-entry">
        <header className="reading-head">
          <div className="reading-dateline">
            <span className="reading-dateline-source">{article.source}</span>
            {article.category && <span className="tag">{article.category}</span>}
            {article.cluster_hint && (
              <span className="tag tag-plain reading-dateline-cluster">
                同话题 {article.cluster_label || article.cluster_hint}
              </span>
            )}
            {article.attention_score == null && (
              <span className="reading-absent">
                关注度未评估
                <span className="sr-only">（关注度还没有评估过这一条）</span>
              </span>
            )}
          </div>

          <h1 className="reading-title display">
            <a href={article.link} target="_blank" rel="noreferrer">
              {article.title}
            </a>
          </h1>

          <div className="reading-actions">
            <button
              type="button"
              className="btn btn-primary reading-deepread"
              onClick={() => setDeepReadOpen(true)}
              title="让 AI 读完这篇，给出一份结构化的精读笔记"
            >
              <Icon name="scan" size={15} />
              精读
            </button>
            <button
              type="button"
              className="btn reading-star"
              aria-pressed={starred}
              onClick={onStar}
              disabled={starBusy}
              title={starred ? '取消收藏' : '收藏这篇'}
            >
              <Icon name="star" />
              {starred ? '已收藏' : '收藏'}
            </button>
            {article.link && (
              <a
                className="btn btn-quiet reading-external"
                href={article.link}
                target="_blank"
                rel="noreferrer"
              >
                原文 <Icon name="external" />
              </a>
            )}
          </div>
          {starError && (
            <p className="reading-star-note" role="alert">
              {starError}
            </p>
          )}

          <div className="reading-meta">
            <span>{day(article.pub_date)}</span>
            {article.markdown_len != null && (
              <span>
                {n(article.markdown_len)} 字
                {article.content_lines != null && ` / ${n(article.content_lines)} 行`}
              </span>
            )}
            {contentState && (
              <span
                className={article.content_status === 'ok' ? undefined : 'reading-absent'}
                title={
                  article.content_status === 'nav_only'
                    ? '抓回来的正文只有导航/模板，没有实质内容'
                    : article.content_status === 'blocked'
                      ? '抓取被站点拒绝（403/登录墙）'
                      : article.content_status === 'error'
                        ? '正文抓取失败'
                        : undefined
                }
              >
                {contentState}
              </span>
            )}
            {article.confidence != null && (
              <span>分类置信度 {Math.round(article.confidence * 100)}%</span>
            )}
          </div>
        </header>

        {article.summary_zh && <p className="reading-abstract">{article.summary_zh}</p>}

        {article.content_summary && (
          <Section
            title="原文提取"
            count={article.content_source === 'firecrawl' ? 'Firecrawl' : '已抓取正文'}
          >
            <pre className="reading-extract">{article.content_summary}</pre>
          </Section>
        )}

        <Section
          title="分数"
          count="LLM 评估"
          tools={<span>已评估 {measured} / 5</span>}
          note={measured === 0 ? '这一条还没有任何 LLM 分数；未评估不等于 0。' : undefined}
        >
          <Scores article={article} />
        </Section>

        {(opts.length > 0 || audience.length > 0) && (
          <Section title="分类决策" count={`${opts.length} 个候选`}>
            {audience.length > 0 && (
              <div className="reading-audience">
                <span className="reading-audience-label">谁会读</span>
                {audience.map((t) => (
                  <span className="tag" key={t}>
                    {t}
                  </span>
                ))}
              </div>
            )}
            {opts.length > 0 && (
              <div className="reading-choices">
                {opts.map((o) => {
                  const p = pct(o.probability)
                  const current = o.category === article.category
                  return (
                    <div className="reading-choice" data-current={current || undefined} key={o.category}>
                      <span className="reading-choice-label">
                        {o.category}
                        {current && <span className="tag tag-hot">当前</span>}
                      </span>
                      <span className="reading-choice-track">
                        <span
                          className="reading-choice-fill"
                          data-empty={p == null}
                          style={{ width: p == null ? 0 : `${p}%` }}
                        />
                      </span>
                      <span className="reading-choice-num" data-empty={p == null}>
                        {p == null ? '未评估' : `${p}%`}
                      </span>
                    </div>
                  )
                })}
              </div>
            )}
          </Section>
        )}

        {siblings.length > 0 && (
          <Section title="同话题的其他版本" count={`${siblings.length} 篇`}>
            <div className="reading-related-list">
              {siblings.map((s) => (
                <RelatedRow key={s.id} article={s} state={location.state} />
              ))}
            </div>
          </Section>
        )}

        {/* 没有 cluster_hint 时退到「同分类其它 N 条」：让 section 不真空。 */}
        {siblings.length === 0 && relatedByCat.length > 0 && (
          <Section
            title="同分类的其他文章"
            count={`${relatedByCat.length} 篇`}
            tools={<span>未参与聚类 · {article.category}</span>}
          >
            <div className="reading-related-list">
              {relatedByCat.map((s) => (
                <RelatedRow key={s.id} article={s} state={location.state} />
              ))}
            </div>
          </Section>
        )}

        {(article.content || article.summary) && (
          <details className="reading-source">
            <summary>
              <span className="reading-source-title">
                {article.content ? '原文（完整 markdown）' : '摘要（原文未抓取）'}
              </span>
              {article.content && (
                <span className="reading-source-size">{n(article.content.length)} 字符</span>
              )}
              <span className="reading-source-hint" aria-hidden="true">
                <span className="reading-source-closed">展开 +</span>
                <span className="reading-source-open">收起 −</span>
              </span>
            </summary>
            <pre className="reading-source-text">{article.content || article.summary}</pre>
          </details>
        )}

        {/* 文末的翻页：读完一篇之后，下一篇就在手指下面，而不是要退回列表。 */}
        {pager && <ReadingFoot pager={pager} onFlip={flipTo} onBack={goBack} />}
      </article>

      {!pager && (
        <div className="reading-tail">
          <p className="reading-tail-note">从列表点进来的文章才能按顺序翻页。</p>
          <Link className="btn btn-quiet" to="/reading">
            回阅读继续找 →
          </Link>
        </div>
      )}

      <DeepReadPanel article={article} open={deepReadOpen} onClose={closeDeepRead} />
    </div>
  )
}

/* ------------------------------------------------------------------ */

/** 同话题 / 同分类中的一条。 */
function RelatedRow({ article, state }) {
  return (
    <Link className="reading-related" to={`/reading/${article.id}`} state={state}>
      <span className="reading-related-title">{article.title}</span>
      <span className="reading-related-meta">
        {article.source} · {day(article.pub_date)}
        {article.category ? ` · ${article.category}` : ' · 未分类'}
      </span>
    </Link>
  )
}

/* ------------------------------------------------------------------ */

/**
 * 文末的「继续读」：两边各给一个方向和标题，中间是这份顺序里的位置。
 * 到最后一条时右侧变成「回列表继续阅读」—— 列表里的「加载更多」是同一份
 * 顺序的下一段，假装还有下一篇比说清楚更糟。
 */
function ReadingFoot({ pager, onFlip, onBack }) {
  const { prev, next, peers, index, label } = pager
  return (
    <nav className="reading-continue" aria-label="继续阅读">
      <p className="reading-continue-pos">
        {label && <>按「{label}」顺序 · </>}第 <span className="num">{index + 1}</span> 篇 / 共{' '}
        {peers.length} 篇
      </p>
      <div className="reading-continue-steps">
        <button
          type="button"
          className="reading-continue-step"
          onClick={() => prev && onFlip(prev.id)}
          disabled={!prev}
        >
          <span className="reading-continue-dir">← 上一篇</span>
          <span className="reading-continue-title">{prev ? prev.title : '已经是第一篇'}</span>
        </button>
        {next ? (
          <button
            type="button"
            className="reading-continue-step reading-continue-next"
            onClick={() => onFlip(next.id)}
          >
            <span className="reading-continue-dir">下一篇 →</span>
            <span className="reading-continue-title">{next.title}</span>
          </button>
        ) : (
          <button type="button" className="reading-continue-step reading-continue-next" onClick={onBack}>
            <span className="reading-continue-dir">已是最后一条</span>
            <span className="reading-continue-title">回列表继续阅读 →</span>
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
function contentLabel(a) {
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
 * Report a reading event. Reading may fail silently, but the caller needs to
 * know: a star the server rejected must not keep looking saved. A non-2xx
 * response is a failure too.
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
