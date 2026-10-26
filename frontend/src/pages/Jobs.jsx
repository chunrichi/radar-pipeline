import { Fragment, useEffect, useMemo, useRef, useState } from 'react'
import { Link } from 'react-router-dom'
import {
  Divider,
  Empty,
  Failed,
  Loading,
  PageHead,
  QUOTA_KIND,
  CURATION_REASON as REASON_LABEL,
  useApi,
  useArmedAction,
  n,
  pct,
  full,
  stamp,
} from '../ui'

/**
 * 任务与进度 — what is running, what is left, what failed.
 *
 * This page is a working screen: real controls in the browser's own
 * vocabulary, real state, and no dialog standing between the operator
 * and a button they already meant to press. The world enters only as
 * type, palette, density and the section bands.
 */
/* Quota kinds and curation reason labels live in ui.jsx — one vocabulary. */

/* 管线脊柱与节奏矩阵共用阶段表：顺序即主链方向，侧环是不在主链上的
   维护循环（抓原文 / 整理 / 清理）。 */
const SPINE_MAIN = [
  { kind: 'fetch', label: '抓取' },
  { kind: 'classify', label: '分类' },
  { kind: 'rank', label: '评分' },
  { kind: 'cluster', label: '聚类' },
]
const SPINE_SIDE = [
  { kind: 'enrich', label: '抓原文' },
  { kind: 'curate', label: '整理' },
  { kind: 'purge', label: '清理' },
]
const STAGE_NODES = [...SPINE_MAIN, ...SPINE_SIDE]

export default function Jobs() {
  const tasks = useApi('/api/tasks?limit=120', { interval: 8000 })
  const stats = useApi('/api/stats', { interval: 30000 })
  const workflows = useApi('/api/workflows')
  const backfill = useApi('/api/backfill', { interval: 6000 })
  const quota = useApi('/api/quota', { interval: 30000 })
  const sources = useApi('/api/sources')
  // 脊柱的服务端判稳：每阶段最近活动 + 「是否超过承诺间隔×2」。
  const health = useApi('/api/health/pipeline', { interval: 20000 })

  const [focused, setFocused] = useState(null)
  const [detail, setDetail] = useState(null)
  // 详情读不回来（404 / 网络断）时说清楚：空着不解释，点击就成了石沉大海。
  const [detailError, setDetailError] = useState(null)
  const [detailTick, setDetailTick] = useState(0)
  const [notice, setNotice] = useState(null)
  // 正在重试的任务 id：失败信箱里同一个按钮不能重复提交，也要说清在等什么。
  const [retrying, setRetrying] = useState(null)
  // 「刚跑完」 —— 当 SSE 收到 task_done 但 running 段已经清空时，
  // 把这次完成的事实单独挂到顶部 12s，代替被擦掉的「正在跑」段。
  // 它不依赖 SSE 是否还活着；只要 running.length===0 又有 justFinished，
  // 就给操作者一个「刚才发生了什么」的过渡态。
  const [justFinished, setJustFinished] = useState(null)
  // 台账的一种读法：只看失败条目。存台账自己的偏好，不清。
  const [onlyFailures, setOnlyFailures] = useState(false)

  // 只在页面首次打开、且已经有任务在跑时自动选中一次。之后无论是点了「收起」
  // 还是自己点了某一行，都由操作者决定，轮询刷新不再抢回焦点。
  const autoFocused = useRef(false)
  const detailRef = useRef(null)

  const list = tasks.data || []
  const running = list.filter((t) => t.status === 'running')

  // ---- 值守：脊柱 / 失败信箱 / 节奏矩阵 的共同数据 ----

  // 各阶段最近一次运行（空跑不算节拍，但 timer 开火本身是事实，格子里收）。
  const runsByKind = useMemo(() => {
    const m = {}
    for (const t of list) {
      (m[t.kind] || (m[t.kind] = [])).push(t)
    }
    return m
  }, [list])

  const spineOf = (kind) => {
    const all = runsByKind[kind] || []
    const latest = all[0] || null
    const h = health.data?.stages?.[kind]
    let state = latest ? 'ok' : 'quiet'
    if (latest && latest.status === 'running') state = 'running'
    else if (!latest) state = 'quiet'
    else if (latest.status === 'error' || (latest.failed || 0) > 0) state = 'fail'
    else if (h?.stale) state = 'stale'
    return { latest, hits: h, state }
  }

  // 失败信箱：真正的错误行 + 断流告警。排序在渲染里：错误行在前。
  const issues = useMemo(() => {
    const out = []
    for (const t of list) {
      if (t.status === 'error') {
        out.push({ task: t, type: 'run', reason: failReason(t) || '任务失败' })
      } else if ((t.failed || 0) > 0) {
        out.push({
          task: t,
          type: 'items',
          reason: `${n(t.failed)} 条失败${failReason(t) ? ` · ${failReason(t)}` : ''}`,
        })
      }
    }
    for (const { kind, label } of STAGE_NODES) {
      const h = health.data?.stages?.[kind]
      if (h?.stale && h.interval_min) {
        out.push({
          task: null,
          type: 'stale',
          stage: label,
          reason: `超过 ${(h.age_min / 60).toFixed(0)} 小时没跑（节奏应是 ${
            h.interval_min % 60 === 0 ? `每 ${h.interval_min / 60} 时` : `每 ${h.interval_min} 分`
          }），检查 systemd 定时器`,
        })
      }
    }
    return out
  }, [list, health.data])

  // 脊柱节点的就近动作：按规则的参数跑一次，不另造一套配置。
  // 带 task 时是「重试失败任务」：交给 /api/tasks/{id}/retry，用失败任务
  // 自己的来源/模式/条目重跑，而不是拿 scheduler.json 里第一条同类规则代跑。
  const quickRun = async (kind, task = null) => {
    // 清理是唯一不可逆的动作，失败信箱的一键重试不能绕过二次确认。
    if (task && task.kind === 'purge' &&
        !window.confirm('重试清理会再次物理删除标记满宽限期的条目，且不可撤销。继续？')) {
      return
    }
    setNotice(null)
    if (task) setRetrying(task.id)
    try {
      if (task) {
        const r = await fetch(`/api/tasks/${task.id}/retry`, { method: 'POST' })
        const d = await r.json().catch(() => null)
        if (!r.ok) {
          const detail = d?.detail
          const err = new Error(detailMessage(detail, `HTTP ${r.status}`))
          err.code = typeof detail === 'object' ? detail?.code : undefined
          throw err
        }
        setNotice({ kind: 'ok', text: d?.message || `已重试任务 #${task.id}。` })
        tasks.reload()
        if (d?.task_id) pick(d.task_id)
        return
      }

      const rule = rules.find((r) => r.enabled && r.kind === (kind === 'rank' || kind === 'cluster' ? 'classify' : kind))
      const src = rule?.source || sources.data?.fetchers?.[0] || 'SAP-RSS'
      const send = async (url, init, okMsg) => {
        try {
          const r = await fetch(url, init)
          const d = await r.json().catch(() => null)
          if (!r.ok) {
            throw new Error(detailMessage(d?.detail, `HTTP ${r.status}`))
          }
          setNotice({ kind: 'ok', text: okMsg })
          tasks.reload()
          if (d?.task_id) pick(d.task_id)
        } catch (e) {
          setNotice({ kind: 'alert', text: `${kind === 'rank' ? '评分' : STAGE_LABEL[kind] || kind}没有启动：${e.message || e}` })
        }
      }
      const json = (body) => ({
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(body),
      })
      if (kind === 'fetch') {
        await send('/api/fetch', json({ source: src, limit_per_feed: rule?.limit_per_feed || 100, days_lookback: rule?.days_lookback || 30 }),
          `已提交抓取（${src}）。`)
      } else if (kind === 'classify') {
        // 手动跑一次 = 按规则的参数跑一次：require_content 等门禁与定时器一致，
        // 免得手动跑出定时器不会跑的分类。
        await send('/api/classify', json({ source: src, limit: rule?.batch || 30, only_unclassified: true, require_content: Boolean(rule?.require_content) }),
          `已提交分类（${src}）。`)
      } else if (kind === 'rank') {
        await send(`/api/attention?source=${encodeURIComponent(src)}&limit=200`, { method: 'POST' }, `已提交评分（${src}）。`)
      } else if (kind === 'cluster') {
        await send(`/api/cluster?source=${encodeURIComponent(src)}`, { method: 'POST' }, `已提交聚类（${src}）。`)
      }
    } catch (e) {
      // "没有可重试的条目" 不是失败：任务已经在后续运行里被处理完了。
      // 用中性提示说清楚，别在收据上写一个会让人去点第二次的「失败」。
      const nothing = task && e.code === 'nothing_to_retry'
      setNotice({
        kind: nothing ? 'ok' : 'alert',
        text: nothing
          ? e.message
          : task
            ? `重试 #${task.id} 失败：${e.message || e}`
            : `${kind === 'rank' ? '评分' : STAGE_LABEL[kind] || kind}没有启动：${e.message || e}`,
      })
    } finally {
      if (task) setRetrying(null)
    }
  }

  // 通知是收据，不是纪念碑：说清楚发生了什么，然后自己离开。
  useEffect(() => {
    if (!notice) return
    const t = setTimeout(() => setNotice(null), 6000)
    return () => clearTimeout(t)
  }, [notice])

  // 「刚跑完」 收据在 12s 后自己走；不需要操作者记得点关闭。
  useEffect(() => {
    if (!justFinished) return
    const t = setTimeout(() => setJustFinished(null), 12000)
    return () => clearTimeout(t)
  }, [justFinished])

  useEffect(() => {
    if (autoFocused.current || focused != null || running.length === 0) return
    autoFocused.current = true
    setFocused(running[0].id)
  }, [running, focused])

  /**
   * 操作者自己选的任务：记下这一次选择，之后的轮询不再自动改焦点。
   *
   * 详情 section 就排在下面（点它那一行之后第一个 section），所以选完必须
   * 把视图滚到详情——否则点矩阵里的格子时，内容在屏幕外，看起来像什么都没
   * 发生。section 现在在点击的同一帧就挂出来（读取中也有实体），滚得动。
   */
  const pick = (id) => {
    autoFocused.current = true
    setFocused(id)
    requestAnimationFrame(() => {
      detailRef.current?.scrollIntoView({
        block: 'start',
        behavior: window.matchMedia('(prefers-reduced-motion: reduce)').matches
          ? 'auto'
          : 'smooth',
      })
    })
  }

  // 「已展开」只在详情真的画着这一条时才说；还在读、读不到，都直说。
  const openLabel = (id) =>
    focused !== id
      ? ''
      : detail?.task?.id === id
        ? ' · 已展开'
        : detailError
          ? ' · 记录打不开'
          : ' · 打开中…'

  // 收起是明确的选择：保持折叠，轮询不再自动展开。
  const closeDetail = () => {
    autoFocused.current = true
    setFocused(null)
  }

  const retryDetail = () => setDetailTick((v) => v + 1)

  // Task detail, kept live by the server's SSE stream.
  const esRef = useRef(null)
  useEffect(() => {
    if (focused == null) {
      setDetail(null)
      setDetailError(null)
      return
    }
    let alive = true
    setDetailError(null)
    fetch(`/api/tasks/${focused}`)
      .then((r) => (r.ok ? r.json() : Promise.reject(`HTTP ${r.status}`)))
      .then((d) => {
        if (!alive) return
        setDetail(d)
        setDetailError(null)
      })
      .catch(
        (e) =>
          alive &&
          setDetailError(typeof e === 'string' ? e : '读取失败')
      )

    const es = new EventSource(`/api/tasks/${focused}/stream`)
    esRef.current = es
    es.addEventListener('msg', (e) => {
      let evt
      try {
        evt = JSON.parse(e.data)
      } catch {
        return
      }
      if (evt.type === 'item') {
        setDetail((prev) => {
          if (!prev) return prev
          return {
            ...prev,
            items: prev.items.map((it) =>
              it.article_id === evt.article_id
                ? {
                    ...it,
                    status: evt.ok ? 'ok' : 'error',
                    score_attention: evt.scores?.attention_score ?? it.score_attention,
                    score_novelty: evt.scores?.novelty_llm ?? it.score_novelty,
                    score_useful: evt.scores?.usefulness ?? it.score_useful,
                    score_rec: evt.scores?.recommendation ?? it.score_rec,
                    category: evt.scores?.category ?? it.category,
                    error: evt.error || null,
                  }
                : it
            ),
          }
        })
      } else if (evt.type === 'task_done') {
        es.close()
        // 任务结束要给操作者一个收据：刚才跑的谁、跑成什么样。
        // 留在列表里太安静，粘顶的 .notice 才是「我看到了」的承诺。
        setDetail((prev) => {
          const t = prev?.task
          if (!t) {
            tasks.reload()
            return prev
          }
          const ok = (t.processed || 0) - (t.failed || 0)
          const fail = t.failed || 0
          setNotice(
            fail > 0
              ? {
                  kind: 'alert',
                  text: `#${t.id}（${t.kind} · ${t.source}）已完成：处理 ${n(ok)} · 失败 ${n(fail)}，详情见下方表格。`,
                }
              : {
                  kind: 'ok',
                  text: `#${t.id}（${t.kind} · ${t.source}）已完成：处理 ${n(ok || t.processed || 0)}，详情见下方表格。`,
                },
          )
          // 「刚跑完」 段：running[] 一旦清空就接上。
          setJustFinished({
            id: t.id,
            kind: t.kind,
            source: t.source,
            processed: t.processed || 0,
            failed: t.failed || 0,
            finishedAt: Date.now(),
          })
          autoFocused.current = false
          return prev
        })
        tasks.reload()
      }
    })
    es.onerror = () => es.close()

    return () => {
      alive = false
      es.close()
    }
  }, [focused, detailTick])

  const total = (stats.data?.by_source || []).reduce((s, x) => s + x.c, 0)
  const classified = (stats.data?.by_category || [])
    .filter((x) => x.c !== '(unclassified)' && x.c !== '')
    .reduce((s, x) => s + x.n, 0)
  const pending = Math.max(0, total - classified)
  const rules = workflows.data?.rules || []
  const enabled = rules.filter((r) => r.enabled).length
  // 规则按管线顺序读（抓取 → 分类 → … → 清理）：存储顺序是「历史追加」，
  // 读不出流程。同级内按 id，多来源的同类规则排在一起。
  const orderedRules = useMemo(() => {
    const rank = (k) => {
      const i = STAGE_NODES.findIndex((s) => s.kind === k)
      return i < 0 ? STAGE_NODES.length : i
    }
    return [...rules].sort(
      (a, b) =>
        rank(a.kind) - rank(b.kind) || String(a.id).localeCompare(String(b.id))
    )
  }, [rules])
  // 定时器接管节拍（autorun=false）时，进程内总开关不参与任何判定：
  // 规则行不该被一个已经不存在于页面上的开关门禁。
  const rowsLive = workflows.data?.autorun === false || Boolean(workflows.data?.enabled)
  const bf = backfill.data
  const remaining = Object.entries(bf?.remaining || {})
  const remainingTotal = remaining.reduce((s, [, v]) => s + v, 0)

  // 读不到就是不知道，不是 0、也不是「已停止」「总开关已关」。
  const statsUnknown = stats.data == null
  const rulesUnknown = workflows.data == null
  const bfUnknown = bf == null

  return (
    <>
      <PageHead
        title="任务与进度"
        facts={[
          {
            label: '已分类',
            value:
              statsUnknown || total === 0
                ? '—'
                : `${((classified / total) * 100).toFixed(1)}%`,
          },
          { label: '规则', value: rulesUnknown ? '—' : `${enabled} / ${rules.length}` },
        ]}
      />

      {/* 「要不要动手」综述：有待决策的事才出现。积压的事实家是 band，
          额度告警的家是下面的 state-alert——两处都不在这里复读。 */}
      {(() => {
        const failedRecent = list.filter((t) => t.status === 'error').length
        const backfillIdle = !bfUnknown && !bf.running && remainingTotal > 0
        if (failedRecent === 0 && pending === 0 && !backfillIdle) return null
        return (
          <div className="page-facts" role="group" aria-label="需要决策的事项">
            {failedRecent > 0 && (
              <span data-state="alert">
                最近失败 <b>{n(failedRecent)}</b> 条
              </span>
            )}
            {pending > 0 && (
              <span data-state={pending >= 100 ? 'alive' : undefined}>
                待分类 <b>{n(pending)}</b> 篇
              </span>
            )}
            {backfillIdle && (
              <span data-state="alive">
                回填停着 · 剩 <b>{n(remainingTotal)}</b> 篇
              </span>
            )}
          </div>
        )
      })()}

      {/* 通知条：粘在视口顶部，无论动作发生在哪个 section，结果都出现在视野里。 */}
      {notice && (
        <div
          className={`notice ${notice.kind === 'alert' ? 'notice-alert' : ''}`}
          role="status"
          aria-live="polite"
        >
          <span>{notice.text}</span>
          <button className="linklike" onClick={() => setNotice(null)}>
            关闭
          </button>
        </div>
      )}

      {quota.data?.exhausted && (
        <div className="state state-alert" role="alert">
          <strong>Token Plan 额度已耗尽（{QUOTA_KIND[quota.data?.state?.kind] || quota.data?.state?.kind}）。</strong> 分类请求会被直接拒绝，
          不会消耗调用。充值后在下面点「我已充值」清除该状态。
          {quota.data?.state?.reset_at && (
            <span className="state-hint">
              {quota.data?.state?.kind === 'plan' ? '下次自动重试：' : '预计恢复：'}
              {full(quota.data.state.reset_at)}（北京时间）
            </span>
          )}
          <div className="actions mt-12">
            <button
              className="quiet"
              onClick={async () => {
                await fetch('/api/quota/clear', { method: 'POST' })
                quota.reload()
              }}
            >
              我已充值
            </button>
          </div>
        </div>
      )}

      {/* 1. 值守 —— 脊柱回答「管线通不通」，每个节点是最近一次运行的事实
            加上服务端「是否超过节拍」的判定；就地还有节点的跑一次。 */}
      <section className="section">
        <Divider
          name="值守"
          count={(() => {
            const spineStates = SPINE_MAIN.map((s) => spineOf(s.kind).state)
            const broken = spineStates.filter((s) => s === 'fail' || s === 'stale').length
            return broken > 0
              ? `${broken} 处断流`
              : running.length > 0
                ? '运行中'
                : '全线通畅'
          })()}
        />
        <div className="spine" role="group" aria-label="管线脊柱">
          {SPINE_MAIN.map((st, i) => {
            const s = spineOf(st.kind)
            const live = running.find((t) => t.kind === st.kind)
            return (
              <Fragment key={st.kind}>
                {i > 0 && <span className="spine-tie" aria-hidden="true" />}
                <div className="spine-node" data-state={s.state}>
                  <button
                    className="spine-hit"
                    onClick={() => s.latest && pick(s.latest.id)}
                    disabled={!s.latest}
                    aria-label={`${st.label}：${s.latest ? `最近 ${stamp(s.latest.started_at)}` : '没有运行记录'}`}
                  >
                    <span className="spine-dot" aria-hidden="true" />
                    <span className="spine-name">{st.label}</span>
                    <span className="spine-when">
                      {s.latest ? (s.state === 'running' ? '运行中' : relTime(s.latest.started_at)) : '未运行'}
                    </span>
                    <span className="spine-fact">{s.latest ? runFact(s.latest) : '按需运行'}</span>
                  </button>
                  <button className="divider-link spine-once" onClick={() => quickRun(st.kind)}>
                    跑一次
                  </button>
                </div>
              </Fragment>
            )
          })}
        </div>
        {/* 侧环：不在主链上的维护循环，仍然有健康语义（stale/fail）。 */}
        <div className="spine-side" role="group" aria-label="维护循环">
          <span className="spine-side-label">侧环</span>
          {SPINE_SIDE.map((st) => {
            const s = spineOf(st.kind)
            return (
              <button
                key={st.kind}
                className="spine-side-node"
                data-state={s.state}
                onClick={() => s.latest && pick(s.latest.id)}
              >
                <span className="spine-dot" aria-hidden="true" />
                {st.label}
                <span className="spine-side-when">
                  {s.latest ? (s.state === 'running' ? '运行中' : relTime(s.latest.started_at)) : '未运行'}
                </span>
              </button>
            )
          })}
        </div>
        {running.length > 0 && (
          <div className="rows mt-16">
            {running.map((t) => (
              <button
                key={t.id}
                className="row row-task as-button"
                onClick={() => pick(t.id)}
                aria-pressed={focused === t.id}
              >
                <span className="row-fact" data-state="alive">
                  <span className="dot" data-alive="true" /> 运行中
                </span>
                <span className="row-name">
                  {t.kind}
                  <span className="row-sub">
                    {t.source} · #{t.id}
                    {openLabel(t.id)}
                  </span>
                </span>
                <span className="row-fact">
                  {n(t.processed || 0)} / {n(t.total || 0)}
                </span>
                <span className="row-fact" data-state={t.failed > 0 ? 'alert' : 'absent'}>
                  {t.failed > 0 ? `${n(t.failed)} 失败` : '无失败'}
                </span>
                <span className="row-fact">{shortTime(t.started_at)}</span>
              </button>
            ))}
          </div>
        )}
        {justFinished && !running.length && (
          // 收据：12s 后自己撤走，占一行而不占一个 section。
          <div className="row row-rule mt-16" data-just-finished>
            <span className="row-fact" data-state={justFinished.failed > 0 ? 'alert' : 'alive'}>
              {justFinished.failed > 0 ? `${n(justFinished.failed)} 失败` : '全部完成'}
            </span>
            <span className="row-name">
              刚跑完 · {STAGE_LABEL[justFinished.kind] || justFinished.kind}
              <span className="row-sub">
                {justFinished.source} · {n(justFinished.processed - justFinished.failed)} 成功 /{' '}
                {n(justFinished.processed)} 处理
              </span>
            </span>
            <span className="row-fact">
              <button className="divider-link" onClick={() => pick(justFinished.id)}>
                展开 →
              </button>
              <button className="divider-link" onClick={() => setJustFinished(null)}>
                关闭
              </button>
            </span>
          </div>
        )}
      </section>

      {/* 2. 详情 —— 点开的那一条。点下去同一帧就有一个实体：读取中、读取失败
             都有自己的名字，不留「说已展开、界面里找不着」的空档。 */}
      {focused != null && detail?.task?.id !== focused && (
        <section className="section" ref={detailRef} data-task-detail>
          <Divider name={`#${focused}`} count={detailError ? '读取失败' : '读取中…'}>
            <button className="divider-link" onClick={closeDetail}>
              收起
            </button>
          </Divider>
          {detailError ? (
            <Failed
              what={`#${focused} 的任务记录`}
              error={detailError}
              onRetry={retryDetail}
            />
          ) : (
            <Loading>{`正在读取 #${focused} 的条目…`}</Loading>
          )}
        </section>
      )}

      {/* 2. The focused task, item by item */}
      {focused != null && detail?.task?.id === focused && (
        <section className="section" ref={detailRef} data-task-detail>
          <Divider
            name={`#${detail.task.id} · ${detail.task.kind} · ${detail.task.source}`}
            count={detail.task.status}
            scale={
              detail.task.total > 0
                ? {
                    value: detail.task.processed || 0,
                    total: detail.task.total,
                    label: `${n(detail.task.processed || 0)} / ${n(detail.task.total)}`,
                  }
                : null
            }
          >
            <button className="divider-link" onClick={() => setOnlyFailures((v) => !v)}>
              {onlyFailures ? '看全部' : '只看失败'}
            </button>
            <button className="divider-link" onClick={closeDetail}>
              收起
            </button>
          </Divider>

          {/* 读屏只播报这一行紧凑进度，不把 item 列表的每次刷新都念出来。 */}
          <p className="sr-only" aria-live="polite">
            #{detail.task.id} {statusLabel(detail.task.status)} · 已处理{' '}
            {n(detail.task.processed || 0)} / {n(detail.task.total || 0)} · 失败{' '}
            {n(detail.task.failed || 0)}
          </p>

          {detail.attempts?.length > 1 && (
            <details className="source-block">
              <summary>共 {detail.attempts.length} 次尝试</summary>
              <div className="rows">
                {detail.attempts.map((a) => (
                  <div className="row row-rule" key={a.id}>
                    <span className="row-name">
                      第 {a.attempt_no} 次
                      <span className="row-sub">
                        {full(a.started_at)} → {a.finished_at ? full(a.finished_at) : '进行中'}
                        {a.error ? ` · ${a.error.slice(0, 120)}` : ''}
                      </span>
                    </span>
                    <span className="row-fact" data-state={a.status === 'error' ? 'alert' : undefined}>
                      {a.status}
                    </span>
                  </div>
                ))}
              </div>
            </details>
          )}

          <div className="rows">
            {(() => {
              const items = (detail.items || []).filter(
                (it) => !onlyFailures || it.status !== 'ok'
              )
              return (
                <>
                  {items.length === 0 && (
                    <Empty>
                      {onlyFailures ? '这一批没有失败条目。' : '还没有处理到第一条。'}
                    </Empty>
                  )}
                  {items.map((it, i) => (
              <div className="row row-item" key={it.id || i}>
                <span className="row-num num">{String(i + 1).padStart(2, '0')}</span>
                <span className="row-name">
                  {it.title || '（无标题）'}
                  <span className="row-sub">
                    {it.category || '未分类'}
                    {it.error ? ` · ${it.error.slice(0, 140)}` : ''}
                  </span>
                </span>
                <span className="row-fact">
                  {scorePair('关注', it.score_attention)} · {scorePair('推荐', it.score_rec)}
                </span>
                <span
                  className="row-fact"
                  data-state={it.status === 'error' ? 'alert' : it.status === 'ok' ? undefined : 'absent'}
                >
                  {it.status === 'ok' ? '完成' : it.status === 'error' ? '失败' : '等待'}
                </span>
              </div>
                  ))}
                </>
              )
            })()}
          </div>
        </section>
      )}

      {/* 3. 失败信箱 —— 只收需要动作的行：整段失败、带失败的批次、断流。
            清空就是字面上的清空：一切正常时收缩成一条静音行。 */}
      <section className="section">
        <Divider
          name="失败信箱"
          count={
            issues.length > 0
              ? `${issues.filter((x) => x.type !== 'stale').length} 失败 · ${
                  issues.filter((x) => x.type === 'stale').length
                } 断流`
              : '无待处理'
          }
        />
        {issues.length === 0 ? (
          <div className="rows">
            <div className="row row-rule">
              <span className="row-name">
                最近没有失败与断流
                <span className="row-sub">
                  {(() => {
                    const lastErr = list.find(
                      (t) => t.status === 'error' || (t.failed || 0) > 0
                    )
                    return lastErr
                      ? `上一次失败：${stamp(lastErr.started_at)} · ${failReason(lastErr) || '原因未记录'}`
                      : '增益记录里暂无失败。'
                  })()}
                </span>
              </span>
              <span className="row-fact" data-state="absent">
                一切正常
              </span>
            </div>
          </div>
        ) : (
          <div className="rows">
            {issues.map((x, i) => (
              <div className="row row-issue" key={x.task ? `${x.task.id}-${i}` : `${x.stage}-${i}`}>
                <span className="row-name">
                  {x.type === 'stale'
                    ? `${x.stage}断流`
                    : `${STAGE_LABEL[x.task.kind] || x.task.kind} · ${x.task.source}`}
                  <span className="row-sub">{x.reason}</span>
                </span>
                <span className="row-fact">
                  {x.task ? `#${x.task.id} · ${shortClock(x.task.started_at)}` : '—'}
                </span>
                <span className="issue-actions">
                  {x.task && (
                    <button className="divider-link" onClick={() => pick(x.task.id)}>
                      看台账
                    </button>
                  )}
                  {x.task && (
                    <button
                      className="divider-link"
                      disabled={retrying === x.task.id}
                      onClick={() => quickRun(x.task.kind, x.task)}
                    >
                      {retrying === x.task.id ? '重试中…' : '重试'}
                    </button>
                  )}
                </span>
              </div>
            ))}
          </div>
        )}
      </section>

      {/* 4. 节奏矩阵 —— 行=阶段，格=一次运行。Airflow Grid 的思想搬到
           timer 型管线：均匀心跳 vs 漏拍，一眼可扫；柱高是这一次搬了多少
           数据（按行自比），没产出是空心刻度，失败是实心朱红，悬停有数字，
           点开是台账。 */}
      <section className="section">
        <Divider
          name="节奏"
          count={`含最近 ${list.length} 条记录 · 每行最近 12 次运行`}
        />
        {tasks.error ? (
          <Failed what="任务记录" error={tasks.error} onRetry={tasks.reload} />
        ) : tasks.loading && !tasks.data ? (
          <Loading />
        ) : list.length === 0 ? (
          <Empty>还没有任何运行记录。</Empty>
        ) : (
          <>
            <div className="rows">
              {STAGE_NODES.map((st) => {
                const all = runsByKind[st.kind] || []
                const cells = all.slice(0, 12)
                const fails = all.filter(
                  (t) => (t.failed || 0) > 0 || t.status === 'error'
                ).length
                const band =
                  all.length > 1
                    ? `${stamp(all[all.length - 1].started_at)} → ${stamp(all[0].started_at)}`
                    : null
                const cad =
                  st.kind === 'rank' || st.kind === 'cluster'
                    ? '随分类'
                    : ruleCadence(st.kind, rules) || '按需'
                // 柱高 = 本次数据量，按本行最大值归一；这次没留下量的（旧行 /
                // 只记了跑过的阶段）画满格，诚实说「跑过，量未记」。
                const vols = cells.map(volumeOf)
                const maxVol = Math.max(1, ...vols.map((v) => v || 0))
                const known = vols.filter((v) => v != null)
                const totalVol = known.length
                  ? known.reduce((s, v) => s + v, 0)
                  : null
                return (
                  <div className="row row-matrix" key={st.kind}>
                    <span className="row-name">
                      {st.label}
                      <span className="row-sub">
                        {cad}
                        {band ? ` · ${band}` : ''}
                        {totalVol != null
                          ? ` · 共 ${n(totalVol)} ${VOLUME_UNIT[st.kind] || '篇'}`
                          : ''}
                      </span>
                    </span>
                    <span className="matrix-cells">
                      {cells.map((t, j) => {
                        const vol = vols[j]
                        const idle = !isNotableTask(t) || vol === 0
                        const bad = (t.failed || 0) > 0 || t.status === 'error'
                        const state =
                          t.status === 'running'
                            ? 'running'
                            : bad
                              ? 'fail'
                              : idle
                                ? 'noop'
                                : 'ok'
                        const fact = idle ? tagOf(t) || '无产出' : runFact(t)
                        return (
                          <button
                            key={t.id}
                            className="cell-run"
                            data-state={state}
                            style={{
                              height:
                                state === 'noop'
                                  ? BAR_MIN
                                  : state === 'ok'
                                    ? barHeight(vol, maxVol)
                                    : BAR_MAX,
                            }}
                            title={`#${t.id} ${stamp(t.started_at)} ${fact}`}
                            onClick={() => pick(t.id)}
                            aria-label={`#${t.id} ${stamp(t.started_at)} ${fact}`}
                          />
                        )
                      })}
                      {all.length === 0 && (
                        <span className="matrix-empty">暂无记录</span>
                      )}
                    </span>
                    <span
                      className="stage-verdict"
                      data-state={
                        fails > 0 ? 'alert' : all[0]?.status === 'running' ? 'alive' : undefined
                      }
                    >
                      {all[0]?.status === 'running'
                        ? '运行中'
                        : fails > 0
                          ? `${fails} 失败`
                          : all.length > 0
                            ? `${all.length} 次`
                            : '—'}
                    </span>
                  </div>
                )
              })}
            </div>
            <div className="matrix-legend">
              <span><i className="cell-run demo" data-state="ok" style={{ height: 9 }} /> 正常</span>
              <span><i className="cell-run demo" data-state="noop" style={{ height: BAR_MIN }} /> 空跑 / 无产出</span>
              <span><i className="cell-run demo" data-state="fail" style={{ height: BAR_MAX }} /> 失败</span>
              <span><i className="cell-run demo" data-state="running" style={{ height: BAR_MAX }} /> 运行中</span>
              <span className="matrix-hint">柱高 = 本次数据量（行内自比），悬停看数字</span>
            </div>
          </>
        )}
      </section>

      {/* 5. 运行台 —— 一处决定了“谁在什么时候跑”：定时规则与想立刻跑一次
            时用的手动触发。规则按管线顺序排（抓取 → 分类 → … → 清理），
            读下来就是流程。 */}
      <section className="section">
        <Divider
          name="运行台"
          count={
            workflows.error && !workflows.data
              ? '读取失败'
              : rulesUnknown
                ? '—'
                : workflows.data.autorun === false
                  ? '定时器接管 · 手动触发可用'
                  : workflows.data.enabled
                    ? '总开关已开'
                    : '总开关已关'
          }
          scale={{ value: enabled, total: rules.length || 1, label: `${enabled} / ${rules.length} 条规则启用` }}
        />
        {workflows.data?.autorun === false ? (
          // 定时器接管时进程内调度器是停的：总开关拨了也不会有任何事发生。
          // 不给一个不会兑现的控件，只给事实。
          <p className="state-hint mt-16">
            节拍由 systemd 定时器执行（radar-*.timer），本页规则不参与排期；规则参数用于手动「跑一次」。
          </p>
        ) : (
          <div className="actions mt-16">
            <label className="switch">
              <input
                type="checkbox"
                aria-label="自动模式总开关"
                checked={Boolean(workflows.data?.enabled)}
                onChange={async (e) => {
                  await fetch('/api/workflows/enabled', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ enabled: e.target.checked }),
                  })
                  workflows.reload()
                }}
              />
              <span className="slider" />
            </label>
            <span className="row-sub flush">开启后规则按各自的间隔自己跑</span>
          </div>
        )}

        <div className="rows mt-16" data-disabled={workflows.data && !rowsLive ? 'all' : undefined}>
          {workflows.error && !workflows.data ? (
            <Failed what="自动模式规则" error={workflows.error} onRetry={workflows.reload} />
          ) : workflows.loading && !workflows.data ? (
            <Loading />
          ) : (
            <>
              {rules.length === 0 && <Empty>没有配置任何规则。</Empty>}
              {orderedRules.map((r) => (
                <RuleRow
                  key={r.id}
                  rule={r}
                  globallyEnabled={rowsLive}
                  scheduled={workflows.data?.autorun === true}
                  onChange={async (patch) => {
                    await fetch(`/api/workflows/rules/${encodeURIComponent(r.id)}`, {
                      method: 'PATCH',
                      headers: { 'Content-Type': 'application/json' },
                      body: JSON.stringify(patch),
                    })
                    workflows.reload()
                  }}
                  onRun={async () => {
                    const r = await fetch(
                      `/api/workflows/trigger/${encodeURIComponent(r.id)}`,
                      { method: 'POST' }
                    )
                    const res = await r.json().catch(() => null)
                    if (!r.ok) {
                      setNotice({ kind: 'alert', text: detailMessage(res?.detail, `HTTP ${r.status}`) })
                    } else if (res?.task_id) {
                      setNotice({ kind: 'ok', text: res.message || `已按规则 ${r.id} 提交任务 #${res.task_id}。` })
                    } else {
                      setNotice({
                        kind: 'alert',
                        text: res?.message || `规则 ${r.id} 没有可处理的数据，本次未提交任务。`,
                      })
                    }
                    tasks.reload()
                    if (res?.task_id) pick(res.task_id)
                  }}
                />
              ))}
            </>
          )}
        </div>

        {/* 手动跑一次：按钮按管线顺序排（抓取 → 分类 → 评分 → 聚类），
            与值守脊柱同名同序——两处读的是同一条流程。 */}
        <OneOff
          sources={sources.data?.fetchers || []}
          quotaExhausted={Boolean(quota.data?.exhausted)}
          setNotice={setNotice}
          onStarted={(id) => {
            tasks.reload()
            if (id) pick(id)
          }}
        />
      </section>

      {/* 6. 覆盖 —— 需要补的功课：分类还缺多少、旧数据回填剩多少。 */}
      <section className="section">
        <Divider
          name="覆盖"
          count={statsUnknown ? '—' : `${n(classified)} / ${n(total)}`}
          scale={total > 0 ? { value: classified, total, label: `${n(pending)} 待分类` } : null}
        />
        {stats.error && !stats.data ? (
          <Failed what="分类进度" error={stats.error} onRetry={stats.reload} />
        ) : stats.loading && !stats.data ? (
          <Loading />
        ) : (
          <div className="rows">
            <div className="row row-rule">
              <span className="row-name">已分类</span>
              <span className="row-fact">{n(classified)} 篇</span>
            </div>
            <div className="row row-rule">
              <span className="row-name">未分类</span>
              <span className="row-fact" data-state={pending > 0 ? 'alive' : 'absent'}>
                {n(pending)} 篇
              </span>
            </div>
            <div className="row row-rule">
              <span className="row-name">
                回填脚本
                <span className="row-sub">按 30 条一批轮询每个来源，受额度与限速影响</span>
              </span>
              <span
                className="row-fact"
                data-state={bfUnknown ? undefined : bf.running ? 'alive' : remainingTotal > 0 ? 'alive' : 'absent'}
              >
                {bfUnknown
                  ? '—'
                  : bf.running
                    ? `运行中 · pid ${bf.pid}`
                    : remainingTotal > 0
                      ? `剩 ${n(remainingTotal)} 篇`
                      : '无剩余'}
              </span>
            </div>
          </div>
        )}
        {backfill.error && !bf ? (
          <Failed what="回填状态" error={backfill.error} onRetry={backfill.reload} />
        ) : (
          <>
            {remaining.length > 0 && (
              <details className="task-tail">
                <summary>来源明细<span className="cell-sub">每个来源还剩多少待回填</span></summary>
                <div className="rows mt-8">
                  {remaining.map(([src, count]) => (
                    <div className="row row-rule" key={src}>
                      <span className="row-name">{src}</span>
                      <span className="row-fact">{n(count)} 篇</span>
                    </div>
                  ))}
                </div>
              </details>
            )}
            {remaining.length === 0 && !bf?.running && <Empty>没有剩余的回填工作。</Empty>}
            <div className="actions mt-16">
              {bf?.running ? (
                <button
                  className="danger"
                  onClick={async () => {
                    await fetch('/api/backfill/stop', { method: 'POST' })
                    backfill.reload()
                  }}
                >
                  暂停回填
                </button>
              ) : (
                <button
                  onClick={async () => {
                    await fetch('/api/backfill/start', { method: 'POST' })
                    backfill.reload()
                  }}
                >
                  {remainingTotal > 0 ? '继续回填' : '开始回填'}
                </button>
              )}
            </div>
          </>
        )}
      </section>

      {/* 7. 内容整理：标记垃圾 + 抓回原文 */}<CurationCard onNotice={setNotice} />
    </>
  )
}

/* ------------------------------------------------------------------ */

/**
 * 内容整理 — what is marked deleted, and what it takes to get the original back.
 *
 * Marking is soft (deleted_at). Purging is the only irreversible action and it
 * needs confirm=true plus a grace window, so the two never share a button.
 */
function CurationCard({ onNotice }) {
  const curation = useApi('/api/curation', { interval: 15000 })
  const enrichState = useApi('/api/enrich', { interval: 8000 })
  const [busy, setBusy] = useState(null)
  const [report, setReport] = useState(null)

  const c = curation.data
  const byReason = Object.entries(c?.by_reason || {})
  const enrichResult = enrichState.data?.result

  const call = async (key, path, body) => {
    setBusy(key)
    try {
      const r = await fetch(path, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(body),
      })
      const data = await r.json().catch(() => null)
      if (!r.ok) throw new Error(data?.detail ? String(data.detail) : `HTTP ${r.status}`)
      curation.reload()
      enrichState.reload()
      return data
    } catch (e) {
      onNotice?.({ kind: 'alert', text: `${key} 失败：${e.message || e}` })
      return null
    } finally {
      setBusy(null)
    }
  }

  // 全系统唯一的不可逆动作：第一次按下只武装，第二次才真的删。
  const purge = useArmedAction(async () => {
    const data = await call('物理删除', '/api/curation/purge', {
      grace_days: 7,
      confirm: true,
    })
    if (data) onNotice?.({ kind: 'ok', text: `已物理删除 ${data.purged} 篇。` })
  })

  return (
    <section className="section">
      <Divider
        name="内容整理"
        count={c ? `已标记 ${n(c.deleted)} 篇` : undefined}
        scale={
          c && c.missing_content + (c.missing_terminal || 0) + c.has_content > 0
            ? (() => {
                const total = c.missing_content + (c.missing_terminal || 0) + c.has_content
                return {
                  value: c.has_content,
                  total,
                  label: `原文已存 ${n(c.has_content)} / ${n(total)}`,
                }
              })()
            : null
        }
      />

      {curation.error && <Failed what="内容整理状态" error={curation.error} onRetry={curation.reload} />}
      {!c && !curation.error && <Loading />}

      {c && (
        <div className="rows">
          <div className="row row-rule">
            <span className="row-name">
              已标记删除
              <span className="row-sub">软删除，可随时恢复；不参与任何列表和排序</span>
            </span>
            <span className="row-fact" data-state={c.deleted > 0 ? 'alive' : undefined}>
              {n(c.deleted)} 篇
            </span>
          </div>
          {byReason.map(([reason, count]) => (
            <div className="row row-rule" key={reason}>
              <span className="row-name">
                {REASON_LABEL[reason] || reason}
                <span className="row-sub">delete_reason={reason}</span>
              </span>
              <span className="row-fact">{n(count)} 篇</span>
            </div>
          ))}
          <div className="row row-rule">
            <span className="row-name">
              超过宽限期、可物理删除
              <span className="row-sub">标记满 7 天后才会被删除，删除前一直可恢复</span>
            </span>
            <span className="row-fact" data-state={c.purgeable > 0 ? 'alive' : 'absent'}>
              {n(c.purgeable)} 篇
            </span>
          </div>
          <div className="row row-rule">
            <span className="row-name">
              原文已存入 content
              <span className="row-sub">
                Firecrawl {enrichState.data?.firecrawl_configured ? '已配置' : '未配置，退回普通 HTTP 抓取'}
              </span>
            </span>
            <span className="row-fact">
              {n(c.has_content)} / {n(c.missing_content + (c.missing_terminal || 0) + c.has_content)}
            </span>
          </div>
          {(c.missing_terminal || 0) > 0 && (
            <div className="row row-rule">
              <span className="row-name">
                已判定无法抓取
                <span className="row-sub">URL 已失效或页面只剩导航，重试没有意义，不计入未完成</span>
              </span>
              <span className="row-fact">{n(c.missing_terminal)} 篇</span>
            </div>
          )}
        </div>
      )}

      {/* 主路径：只读扫描 → 标记。高频动作只留这两个。 */}
      <div className="actions mt-16">
        <button
          disabled={busy !== null}
          onClick={async () => {
            const data = await call('扫描', '/api/curation/scan', { dry_run: true, limit: 5000 })
            if (data) setReport(data)
          }}
        >
          {busy === '扫描' ? '扫描中…' : '扫描（只读）'}
        </button>
        <button
          className="quiet"
          disabled={busy !== null}
          onClick={async () => {
            const data = await call('标记', '/api/curation/scan', { dry_run: false, limit: 5000 })
            if (data) {
              setReport(null)
              onNotice?.({ kind: 'ok', text: `已标记删除 ${data.marked} 篇（软删除，可恢复）。` })
            }
          }}
        >
          {busy === '标记' ? '标记中…' : '标记无意义/原文丢失'}
        </button>
      </div>

      <p className="page-lede">「标记」只写 deleted_at，可一键恢复。</p>

      {/* 低频动作收进「更多」，首屏只留主路径。 */}
      <details className="curation-more">
        <summary>更多整理动作（原文抓取 · 恢复标记）</summary>
        <div className="actions">
          <button
            className="quiet"
            disabled={busy !== null}
            onClick={async () => {
              const data = await call('抓原文', '/api/enrich', { limit: 10 })
              if (data?.started) {
                onNotice?.({ kind: 'ok', text: '已开始抓取原文（每次 10 篇，状态看下面的结果）。' })
              } else {
                onNotice?.({ kind: 'alert', text: `抓取没有启动：${data?.reason || '未知原因'}` })
              }
            }}
          >
            {busy === '抓原文' ? '提交中…' : '抓取原文（10 篇）'}
          </button>
          <button
            className="quiet"
            disabled={busy !== null}
            onClick={async () => {
              const data = await call('抢救原文', '/api/enrich', {
                limit: 10,
                recover_only: true,
              })
              if (data?.started) {
                onNotice?.({
                  kind: 'ok',
                  text: '已开始抢救被标记的条目（抓到正文会自动取消标记并重写摘要）。',
                })
              } else {
                onNotice?.({ kind: 'alert', text: `抢救没有启动：${data?.reason || '未知原因'}` })
              }
            }}
          >
            {busy === '抢救原文' ? '提交中…' : '抢救原文（已标记 10 篇）'}
          </button>
          <button
            className="quiet"
            disabled={busy !== null}
            onClick={async () => {
              const data = await call('恢复', '/api/curation/restore', { all: true })
              if (data) onNotice?.({ kind: 'ok', text: `已恢复 ${data.restored} 篇。` })
            }}
          >
            {busy === '恢复' ? '恢复中…' : '恢复全部标记'}
          </button>
        </div>
        <p className="page-lede">
          抓取原文会把正文存进 content、中文提取存进 content_summary，并在 data/content/ 留一份
          markdown；Firecrawl 需在服务器 .env 配 FIRECRAWL_API_KEY，未配置时退回富头部 HTTP。
        </p>
      </details>

      {/* 全系统唯一的不可逆动作：与高频按钮隔开，并且必须按两次。 */}
      <div className="actions curation-danger">
        <button
          className={`danger ${purge.armed ? 'arming' : ''}`}
          disabled={busy !== null || !c?.purgeable}
          onClick={purge.press}
          onBlur={purge.disarm}
        >
          {busy === '物理删除'
            ? '删除中…'
            : purge.armed
              ? `再按一次：永久删除 ${n(c?.purgeable)} 篇`
              : '物理删除（超过 7 天）'}
        </button>
        <span className="grow" />
      </div>
      {purge.armed ? (
        <p className="state-hint" role="status">
          已武装：4 秒内再按一次才执行；按 Esc 或点别处取消。只会删除标记满 7 天的行。
        </p>
      ) : (
        <p className="state-hint">「物理删除」不可撤销，只会删除标记满 7 天的行。</p>
      )}

      {report && (
        <div className="result mt-16">
          <dl>
            <dt>候选</dt>
            <dd>{n(report.scanned)} 篇</dd>
            <dt>判定</dt>
            <dd>{n(report.total)} 篇</dd>
            {Object.entries(report.by_reason || {}).map(([reason, count]) => (
              <Fragment key={reason}>
                <dt>{REASON_LABEL[reason] || reason}</dt>
                <dd>{n(count)} 篇</dd>
              </Fragment>
            ))}
          </dl>
          {Object.entries(report.samples || {}).map(([reason, rows]) => (
            <div key={reason} className="mt-12">
              <span className="field-label">{REASON_LABEL[reason] || reason}</span>
              <div className="rows">
                {rows.map((r) => (
                  <div className="row row-rule" key={r.id}>
                    <span className="row-name">
                      {r.title || '（无标题）'}
                      <span className="row-sub">
                        #{r.id} · {r.source} · {r.note}
                      </span>
                    </span>
                  </div>
                ))}
              </div>
            </div>
          ))}
          <p className="page-lede mt-10">
            只读扫描，什么都没写。确认无误后再点「标记无意义/原文丢失」。
          </p>
        </div>
      )}

      {enrichState.data && (enrichState.data.running || enrichResult) && (
        <div className="rows mt-16">
          <div className="row row-rule">
            <span className="row-name">
              抓取原文
              <span className="row-sub">
                {enrichState.data.running
                  ? `运行中 · 每次 ${enrichState.data.limit} 篇`
                  : enrichResult?.error
                    ? `失败：${enrichResult.error}`
                    : `完成 · 成功 ${n(enrichResult?.ok || 0)} / 失败 ${n(
                        enrichResult?.failed || 0,
                      )} · 只有导航 ${n(enrichResult?.nav_only || 0)}`}
              </span>
            </span>
            <span
              className="row-fact"
              data-state={enrichState.data.running ? 'alive' : undefined}
            >
              {enrichState.data.running ? '运行中' : '已结束'}
            </span>
          </div>
        </div>
      )}
    </section>
  )
}

/* ------------------------------------------------------------------ */

/* 规则参数表：每种 kind 只有这几项有意义（purge 没有「每源条数」），
   摘要与展开编辑器共用同一张表，不再出现「每源 — · 回看 — 天」这种空字段。 */
const RULE_PARAMS = {
  fetch: [
    { key: 'limit_per_feed', label: '每源条数', short: '每源' },
    { key: 'days_lookback', label: '回看天数', short: '回看', unit: '天' },
  ],
  classify: [{ key: 'batch', label: '每批条数', short: '每批' }],
  enrich: [{ key: 'batch', label: '每批篇数', short: '每批' }],
  curate: [{ key: 'batch', label: '每批扫描', short: '每批' }],
  purge: [
    { key: 'grace_days', label: '宽限天数', short: '宽限', unit: '天' },
    { key: 'batch', label: '每批上限', short: '每批' },
  ],
}
const RULE_FLAGS = {
  classify: [
    { key: 'only_unclassified', label: '只跑未分类', short: '只跑未分类' },
    { key: 'require_content', label: '只跑有正文', short: '需正文' },
  ],
  enrich: [{ key: 'only_failed', label: '只补失败', short: '只补失败' }],
}

function RuleRow({ rule, onChange, onRun, globallyEnabled = true, scheduled = false }) {
  const [busy, setBusy] = useState(false)
  // 默认折叠参数编辑和「跑一次」——7 条规则排下来太占视野；
  // 只在真要改数字 / 想手动跑时再展开。
  const [open, setOpen] = useState(false)

  const patch = async (p) => {
    setBusy(true)
    try {
      await onChange(p)
    } finally {
      setBusy(false)
    }
  }

  const params = RULE_PARAMS[rule.kind] || []
  const flags = RULE_FLAGS[rule.kind] || []

  // 行级 vs 全局: 全局关掉 → 整行退入背景 + 不能按;本行关掉 → 仅「跑一次」禁用。
  // 两个开关的视觉本身就承担了"开启才生效"的语义,不再写一句说明文字。
  const rowMuted = !globallyEnabled

  // Summary 上要露出来的关键数字：用短串拼起来，比方"每批 30 · 只跑未分类"。
  // 间隔与「下次」只在进程内调度器真正接管节拍时才列——定时器接管时
  // 它们是一份不会发货的排期，写出来就是假事实。
  const summary = [
    ...params.map((f) => `${f.short} ${rule[f.key] ?? '—'}${f.unit ? ` ${f.unit}` : ''}`),
    ...flags.filter((f) => rule[f.key]).map((f) => f.short),
    scheduled ? `间隔 ${rule.interval_min ?? '—'} 分` : null,
  ]
    .filter(Boolean)
    .join(' · ')

  return (
    <div className="row row-rule-edit" data-open={open ? 'true' : undefined}>
      <button
        className="rule-summary-row"
        type="button"
        aria-expanded={open}
        onClick={() => setOpen((v) => !v)}
      >
        <span className="rule-summary-name">
          <span className={`rule-chev ${open ? 'open' : ''}`} aria-hidden="true" />
          <span>
            {rule.id}
            <span className="row-sub">
              {rule.kind} · {rule.source}
              {scheduled
                ? rule.next_run_at
                  ? ` · 下次 ${shortTime(rule.next_run_at)}`
                  : ' · 未排期'
                : ''}
            </span>
          </span>
        </span>
        <span className="rule-summary-facts">{summary}</span>
        <span className="rule-summary-actions" onClick={(e) => e.stopPropagation()}>
          <label className="switch">
            <input
              type="checkbox"
              checked={rule.enabled}
              disabled={busy || rowMuted}
              aria-label={`${rule.id} ${rule.enabled ? '已启用' : '已停用'}`}
              onChange={(e) => patch({ enabled: e.target.checked })}
            />
            <span className="slider" />
          </label>
        </span>
      </button>
      {open && (
        <>
          <span className="rule-controls">
            {params.map((f) => (
              <label className="field" key={f.key}>
                <span className="field-label">{f.label}</span>
                <input
                  type="number"
                  defaultValue={rule[f.key] ?? ''}
                  disabled={busy || rowMuted}
                  onBlur={(e) => {
                    const v = parseInt(e.target.value, 10)
                    if (!Number.isNaN(v) && v !== rule[f.key]) patch({ [f.key]: v })
                  }}
                />
              </label>
            ))}
            {scheduled && (
              <label className="field">
                <span className="field-label">间隔（分钟）</span>
                <input
                  type="number"
                  defaultValue={rule.interval_min}
                  disabled={busy || rowMuted}
                  onBlur={(e) => {
                    const v = parseInt(e.target.value, 10)
                    if (!Number.isNaN(v) && v !== rule.interval_min) patch({ interval_min: v })
                  }}
                />
              </label>
            )}
            {flags.map((f) => (
              <label className="field" key={f.key}>
                <span className="field-label">{f.label}</span>
                <span className="switch">
                  <input
                    type="checkbox"
                    checked={Boolean(rule[f.key])}
                    disabled={busy || rowMuted}
                    onChange={(e) => patch({ [f.key]: e.target.checked })}
                  />
                  <span className="slider" />
                </span>
              </label>
            ))}
          </span>
          <span className="rule-actions">
            <button className="quiet" disabled={busy || rowMuted || !rule.enabled} onClick={onRun}>
              按规则跑一次
            </button>
          </span>
        </>
      )}
    </div>
  )
}

function OneOff({ sources, quotaExhausted, setNotice, onStarted }) {
  const [source, setSource] = useState('SAP-RSS')
  const [limit, setLimit] = useState(20)
  const [busy, setBusy] = useState(null)

  useEffect(() => {
    if (sources.length && !sources.includes(source)) setSource(sources[0])
  }, [sources, source])

  const send = async (kind, url, init) => {
    setBusy(kind)
    setNotice(null)
    try {
      const r = await fetch(url, init)
      const data = await r.json().catch(() => null)
      if (!r.ok) {
        throw new Error(detailMessage(data?.detail, `HTTP ${r.status}`))
      }
      setNotice({ kind: 'ok', text: describe(kind, data) })
      onStarted(data?.task_id)
    } catch (e) {
      setNotice({ kind: 'alert', text: `${kind} 触发失败：${e.message || e}` })
    } finally {
      setBusy(null)
    }
  }

  // /api/classify, /api/fetch 一类读 JSON 请求体。
  const post = (kind, url, body) =>
    send(kind, url, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
    })

  // /api/attention、/api/cluster 把参数声明成 FastAPI 的标量查询参数，
  // 请求体不会被读取，所以必须放进 query string。
  const postQuery = (kind, url, params) => {
    const qs = new URLSearchParams()
    Object.entries(params).forEach(([k, v]) => {
      if (v != null && v !== '') qs.set(k, String(v))
    })
    return send(kind, `${url}?${qs}`, { method: 'POST' })
  }

  return (
    <div className="rows mt-16">
      <div className="row row-rule row-once">
        <span className="once-label">手动跑一次</span>
        <span className="once-fields">
          <div className="field">
            <label className="field-label" htmlFor="trig-source">
              来源
            </label>
            <select id="trig-source" value={source} onChange={(e) => setSource(e.target.value)}>
              {sources.map((s) => (
                <option key={s}>{s}</option>
              ))}
            </select>
          </div>
          <div className="field">
            <label className="field-label" htmlFor="trig-limit">
              条数
            </label>
            <input
              id="trig-limit"
              className="input-narrow"
              type="number"
              value={limit}
              onChange={(e) => setLimit(parseInt(e.target.value, 10) || 20)}
            />
          </div>
        </span>
        {/* 按钮即管线：与值守脊柱同名同序（抓取 → 分类 → 评分 → 聚类），
            少一个入口的翻译层。 */}
        <span className="once-actions">
          <button
            className="quiet"
            disabled={busy !== null}
            onClick={() =>
              post('抓取', '/api/fetch', {
                source,
                limit_per_feed: limit,
                days_lookback: 30,
              })
            }
          >
            {busy === '抓取' ? '抓取中…' : '抓取'}
          </button>
          <button
            disabled={busy !== null || quotaExhausted}
            onClick={() =>
              post('分类', '/api/classify', { source, limit, only_unclassified: true })
            }
          >
            {busy === '分类' ? '提交中…' : '分类'}
          </button>
          <button
            className="quiet"
            disabled={busy !== null}
            onClick={() => postQuery('评分', '/api/attention', { source, limit })}
          >
            {busy === '评分' ? '计算中…' : '评分'}
          </button>
          <button
            className="quiet"
            disabled={busy !== null}
            onClick={() => postQuery('聚类', '/api/cluster', { source, limit })}
          >
            {busy === '聚类' ? '聚类中…' : '聚类'}
          </button>
        </span>
      </div>
      {quotaExhausted && (
        <p className="page-lede">
          额度耗尽期间「分类」被禁用；抓取、评分与聚类不调用 LLM，仍然可用。
        </p>
      )}
    </div>
  )
}

/* ------------------------------------------------------------------ */

function describe(kind, d) {
  if (!d) return `${kind}已提交。`
  const bits = []
  if (d.task_id != null) bits.push(`任务 #${d.task_id}`)
  if (d.fetched != null) bits.push(`拉取 ${n(d.fetched)}`)
  if (d.inserted != null) bits.push(`新增 ${n(d.inserted)}`)
  if (d.total != null) bits.push(`${n(d.total)} 条`)
  if (d.updated != null) bits.push(`更新 ${n(d.updated)} 条`)
  if (d.novelty_updated != null) bits.push(`评分 ${n(d.novelty_updated)} 条`)
  if (d.rank_updated != null) bits.push(`重排 ${n(d.rank_updated)} 条`)
  if (d.members_updated != null) bits.push(`入组 ${n(d.members_updated)} 条`)
  if (d.clusters_upserted != null) bits.push(`${n(d.clusters_upserted)} 组`)
  // 同步动作（抓取 / 评分 / 聚类）没有 task_id：说「已完成」，不说「已提交」。
  const verb = d.task_id != null ? '已提交' : '已完成'
  return bits.length ? `${kind}${verb}：${bits.join(' · ')}。` : `${kind}${verb}。`
}

/** FastAPI 的 detail 可能是字符串，也可能是我们自己的 {code, message} 对象。 */
function detailMessage(detail, fallback) {
  if (!detail) return fallback
  if (typeof detail === 'string') return detail
  if (typeof detail === 'object') return detail.message || detail.error || JSON.stringify(detail)
  return String(detail)
}

function scorePair(label, v) {
  const p = pct(v)
  return `${label} ${p == null ? '未评估' : p}`
}

// Times come from the API with a +08:00 offset; format them in Beijing time
// explicitly so the display never depends on the browser's own zone.
const shortTime = (v) => stamp(v)

function statusLabel(s) {
  return (
    {
      running: '运行中',
      done: '已完成',
      error: '失败',
      pending: '等待',
      queued: '排队',
      cancelled: '已取消',
    }[s] || s || '未知'
  )
}

function tagOf(t) {
  const ex = t.extra || {}
  if (ex.noop) return '空跑'
  if (ex.quota_skip) return '额度跳过'
  if (ex.resumed) return '续跑'
  return null
}

/* ---------- 任务日志：失败归因 + 阶段分组 ----------

   tasks 表里两种东西会把人看糊涂：raw SQLAlchemy 异常串（SQL + 参数全带
   上），和 30 条平铺的 timer 行（同一件事重复 30 次）。第一个用 reduce 出
   的短语回答「为什么失败」，第二个按管线阶段分组后一行就答完。 */

const FAIL_PATTERNS = [
  [/interrupted by restart/i, '重启中断'],
  [/quota|402/i, '额度不足'],
  [/429|2062|rate.?limit/i, '上游限流'],
  [/deadlock|1213|1205/i, '数据库争锁'],
  [/timed?\s?out|timeout/i, '超时'],
]

function rawFailKind(err) {
  if (!err) return null
  for (const [re, label] of FAIL_PATTERNS) {
    if (re.test(err)) return label
  }
  return null
}

// 失败原因：优先取 pipeline 統计出的 fail_reasons（每次分类结束时回写），
// 其余从整任务 error 串里归化；仍对不上才原样截断给操作者。
function failReason(t) {
  const ex = t.extra || {}
  const counted = Object.entries(ex.fail_reasons || {})
  if (counted.length > 0) {
    return counted
      .sort((a, b) => b[1] - a[1])
      .map(([k, v]) => (v > 1 ? `${k}×${v}` : k))
      .join(' · ')
  }
  return rawFailKind(t.error) || (t.error ? String(t.error).slice(0, 60) : null)
}

const STAGE_LABEL = {
  fetch: '抓取',
  classify: '分类',
  rank: '评分',
  cluster: '聚类',
  curate: '整理',
  purge: '清理',
  enrich: '抓原文',
}

// 规则里配置的间隔 → 一句节奏话；比运行间隔更可靠。
function ruleCadence(kind, rules) {
  const matches = rules.filter(
    (r) => r.kind === kind && r.enabled !== false && r.interval_min
  )
  if (!matches.length) return null
  const counts = {}
  for (const r of matches) counts[r.interval_min] = (counts[r.interval_min] || 0) + 1
  const best = Number(
    Object.entries(counts).sort((a, b) => b[1] - a[1] || a[0] - b[0])[0][0]
  )
  if (best % 1440 === 0) return best === 1440 ? '每天' : `每 ${best / 1440} 天`
  if (best % 60 === 0 && best <= 720) return best === 60 ? '每小时' : `每 ${best / 60} 小时`
  return `每 ${best} 分`
}

// 最近一次运行相对现在的时间，如「3 分前」「2 时前」。
const relTime = (v) => {
  const d = new Date(v)
  if (Number.isNaN(d.getTime())) return '—'
  const mins = Math.round((Date.now() - d.getTime()) / 60000)
  if (mins < 1) return '刚刚'
  if (mins < 90) return `${mins} 分前`
  const h = Math.round((Date.now() - d.getTime()) / 3600000)
  if (h < 36) return `${h} 时前`
  return `${Math.round(h / 24)} 天前`
}

/* ---------- 数据量：矩阵里那根柱子 ---------- */

const BAR_MIN = 3
const BAR_MAX = 13
// 行内自比：本行最忙的一次是满格，其余按比例。没记量的那次（旧行，或暂时
// 只记了「跑过」的阶段）给满格，不假装它是 0。
const barHeight = (vol, max) =>
  vol == null ? BAR_MAX : Math.max(BAR_MIN, Math.round((vol / max) * BAR_MAX))

const VOLUME_UNIT = { rank: '条', cluster: '条' }

/**
 * 一次运行搬了多少数据 —— 矩阵柱高的唯一输入，也是悬停里那句话的主角。
 * null = 这次没留下量（只记了跑过），0 = 记了但真的没有产出。
 */
function volumeOf(t) {
  const ex = t.extra || {}
  if (ex.noop || ex.quota_skip) return 0
  if (t.kind === 'fetch') {
    // API 触发曾把整个结果写进 extra.fetched，脚本写的是平铺；两种都读。
    const f = ex.fetched && typeof ex.fetched === 'object' ? ex.fetched : ex
    const inserted = f.inserted ?? t.processed ?? 0
    return inserted + (f.updated ?? Math.max(0, (t.total || 0) - inserted))
  }
  if (t.kind === 'classify') return Math.max(0, (t.processed || 0) - (t.failed || 0))
  if (t.kind === 'rank') return ex.result?.scored ?? null
  if (t.kind === 'cluster') return ex.result?.members_updated ?? null
  // 侧环的量曾以平铺写进 extra（脚本第一版），现在归到 kind 键下；两种都读，
  // 免得旧行在柱子上变成「量未记」。
  if (t.kind === 'enrich') return (ex.enrich || ex).ok ?? null
  if (t.kind === 'curate') return (ex.curation || ex).marked ?? null
  if (t.kind === 'purge') return (ex.purge || ex).purged ?? null
  return t.processed ?? null
}

// 一个活动的短事实：这个 run 到底干了什么。
function runFact(t) {
  const ex = t.extra || {}
  if (t.kind === 'fetch') {
    if (ex.fetched != null) return `新 ${n(t.processed || 0)} / 更新 ${n(ex.updated != null ? ex.updated : Math.max(0, (t.total || 0) - (t.processed || 0)))}`
    return `${n(t.processed || 0)} 新`
  }
  if (t.kind === 'classify') {
    if (ex.noop || ex.quota_skip) return '无待分类'
    return `${n((t.processed || 0) - (t.failed || 0))} 篇`
  }
  if (t.kind === 'rank' || t.kind === 'cluster' || t.key === 'followup') {
    const r = ex.result || {}
    if (t.kind === 'cluster') return `${r.members_updated != null ? `${r.members_updated} 条入组` : '已跑完'}`
    const c = r.scored != null ? r.scored : null
    return c != null ? `${c} 条评分` : '已跑完'
  }
  if (t.kind === 'enrich') {
    const e = ex.enrich || ex
    return `正文 ${n(e.ok || 0)} · 导航 ${n(e.nav_only || 0)}`
  }
  if (t.kind === 'curate') {
    const c = ex.curation || ex
    return `标记 ${n(c.marked || 0)} 篇`
  }
  if (t.kind === 'purge') {
    const p = ex.purge || ex
    return `删除 ${n(p.purged || 0)} 条`
  }
  return t.total != null ? `${n(t.processed || 0)} / ${n(t.total)}` : `${n(t.processed || 0)}`
}

const shortClock = (v) => {
  const d = new Date(v)
  if (Number.isNaN(d.getTime())) return '—'
  const sameDay = new Date().toDateString() === d.toDateString()
  return sameDay
    ? d.toLocaleTimeString('zh-CN', { hour: '2-digit', minute: '2-digit', hour12: false })
    : stamp(v)
}

// 默认折叠的是「系统健康尾巴」——空跑、额度跳过。这两种没坏也没成，
// 30 条记录里经常占一半；其它哪怕 0/0 也保留（rank/cluster 的 followup
// 心跳就是这种，确认系统在按节奏跑）。
function isNotableTask(t) {
  const ex = t.extra || {}
  if (ex.noop || ex.quota_skip) return false
  return true
}
