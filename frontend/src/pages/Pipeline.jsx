import { Fragment, useEffect, useMemo, useState } from 'react'
import { Link } from 'react-router-dom'
import {
  PageHead,
  Section,
  Rail,
  Empty,
  Failed,
  Loading,
  Icon,
  useApi,
  useArmedAction,
  QUOTA_KIND,
  CURATION_REASON as REASON_LABEL,
  n,
  full,
  stamp,
  hhmm,
  day,
  pct,
} from '../ui'

/**
 * 管线 — the broadcast-safety board.
 *
 * One operator surface for the station's machinery, read top to bottom in
 * the order the shift needs it:
 *
 *   值守     what ran last, what is running, what is due next (time rail + spine)
 *   失败信箱 what failed, why, and the one action that fixes it
 *   运行台   the rules that own the schedule, one cue-sheet line each
 *   维护     curation / capture / backfill — the slow side loops, with the
 *            single irreversible action (purge) behind a second press
 *   台账     the run log: status, output, failure, start, duration
 *
 * Reads only the endpoints the old Jobs + Dashboard operational half used.
 * Destructive actions never share a press: purge (and retrying a purge) arms
 * through useArmedAction. Missing data is stated as missing, never as zero.
 */

/* ------------------------------------------------------------------ */
/* vocabulary                                                         */
/* ------------------------------------------------------------------ */

const STAGE_LABEL = {
  fetch: '抓取',
  classify: '分类',
  rank: '评分',
  cluster: '聚类',
  curate: '整理',
  purge: '清理',
  enrich: '抓原文',
}

/* The spine: what the station runs in order. The side loops are not part of
   the chain; they run on their own slower clock. */
const SPINE_MAIN = [
  { kind: 'fetch', label: '抓取', note: '按来源拉新条目' },
  { kind: 'classify', label: '分类', note: '打类目与关注度' },
  { kind: 'rank', label: '评分', note: '重排关注度与推荐' },
  { kind: 'cluster', label: '聚类', note: '同话题归组' },
]
const SPINE_SIDE = [
  { kind: 'enrich', label: '抓原文', note: '补正文，Firecrawl / HTTP' },
  { kind: 'curate', label: '整理', note: '扫描并软删除无意义条目' },
  { kind: 'purge', label: '清理', note: '物理删除过宽限期的标记行' },
]
const ALL_STAGES = [...SPINE_MAIN, ...SPINE_SIDE]
const STAGE_ORDER = ['fetch', 'classify', 'rank', 'cluster', 'enrich', 'curate', 'purge']

/* What one step consumes: a fetch run walks sources, a classify/rank run
   walks articles, a cluster pass walks topic groups. The distinction is the
   reason the page shows a step grid and a per-item list instead of one table. */
const STEP_UNIT = {
  fetch: '按来源',
  classify: '逐条',
  rank: '逐条',
  cluster: '逐组',
}
const STEP_QUEUE_WORD = { classify: '待分类', rank: '待评分', cluster: '待入组' }

/* The item list's three views. Filtering is server-side: the queue is the
   source of truth, and a 20k corpus never has to travel to a phone. */
const ITEM_FILTERS = [
  ['all', '全部'],
  ['pending', '待处理'],
  ['failed', '本次失败'],
]
const stageRank = (kind) => {
  const i = STAGE_ORDER.indexOf(kind)
  return i < 0 ? STAGE_ORDER.length : i
}

/* Rule parameters as the scheduler knows them; the collapsed line never shows
   a field the stage does not own (no "每源 — · 回看 — 天"). */
const RULE_PARAMS = {
  fetch: [
    { key: 'limit_per_feed', label: '每源条数' },
    { key: 'days_lookback', label: '回看天数' },
  ],
  classify: [{ key: 'batch', label: '每批条数' }],
  enrich: [{ key: 'batch', label: '每批篇数' }],
  curate: [{ key: 'batch', label: '每批扫描' }],
  purge: [
    { key: 'grace_days', label: '宽限天数' },
    { key: 'batch', label: '每批上限' },
  ],
}
const RULE_FLAGS = {
  classify: [
    { key: 'only_unclassified', label: '只跑未分类' },
    { key: 'require_content', label: '只跑有正文' },
  ],
  enrich: [{ key: 'only_failed', label: '只补失败' }],
}

/* ------------------------------------------------------------------ */
/* formatting                                                         */
/* ------------------------------------------------------------------ */

const WEEKDAY = ['日', '一', '二', '三', '四', '五', '六']
const weekdayLabel = (d) => {
  try {
    const t = new Date(d.toLocaleString('en-US', { timeZone: 'Asia/Shanghai' }))
    return `星期${WEEKDAY[t.getDay()]}`
  } catch {
    return ''
  }
}

/** 3 分前 / 2 时前 / 3 天前 */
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

const ageText = (mins) => {
  if (mins == null) return '—'
  if (mins >= 2880) return `${Math.round(mins / 1440)} 天`
  if (mins >= 120) return `${Math.round(mins / 60)} 小时`
  return `${mins} 分`
}

/** A configured interval → one cadence phrase; null when there is none. */
const cadenceText = (min) => {
  if (!min) return null
  if (min % 1440 === 0) return min === 1440 ? '每天' : `每 ${min / 1440} 天`
  if (min % 60 === 0 && min <= 720) return min === 60 ? '每时' : `每 ${min / 60} 时`
  return `每 ${min} 分`
}

const cadenceProse = (min) => {
  if (!min) return null
  if (min === 60) return '每小时'
  if (min === 1440) return '每天'
  return cadenceText(min)
}

const nextText = (d) => {
  if (!d) return '—'
  const date = d instanceof Date ? d : new Date(d)
  if (Number.isNaN(date.getTime())) return '—'
  return day(date) === day(new Date()) ? hhmm(date) : stamp(date)
}

const statusLabel = (s) =>
  ({
    running: '运行中',
    done: '已完成',
    error: '失败',
    pending: '等待',
    queued: '排队',
    cancelled: '已取消',
  })[s] || s || '未知'

const tagOf = (t) => {
  const ex = t.extra || {}
  if (ex.noop) return '空跑'
  if (ex.quota_skip) return '额度跳过'
  return null
}

const durationOf = (t) => {
  if (!t?.started_at) return '—'
  const start = new Date(t.started_at).getTime()
  if (!Number.isFinite(start)) return '—'
  if (!t.finished_at) return t.status === 'running' ? '进行中' : '—'
  const end = new Date(t.finished_at).getTime()
  if (!Number.isFinite(end)) return '—'
  const s = Math.max(0, Math.round((end - start) / 1000))
  if (s < 60) return `${s} 秒`
  if (s < 3600) return `${Math.floor(s / 60)} 分 ${s % 60} 秒`
  return `${Math.floor(s / 3600)} 时 ${Math.round((s % 3600) / 60)} 分`
}

const scoreText = (v) => {
  const p = pct(v)
  return p == null ? '未评估' : p
}

/* Failure attribution: the task row's aggregated fail reasons first, then a
   phrase read out of the raw error, then the raw error itself. */
const FAIL_PATTERNS = [
  [/interrupted by restart/i, '重启中断'],
  [/empty content|模型空响应/i, '模型空响应'],
  [/balanced JSON|no JSON/i, '模型输出不完整'],
  [/Out of range value|\b1264\b/i, '字段溢出'],
  [/DataError|\b1146\b|\b1054\b/i, '数据库写入失败'],
  [/quota|402/i, '额度不足'],
  [/429|2062|rate.?limit/i, '上游限流'],
  [/deadlock|1213|1205/i, '数据库争锁'],
  [/timed?\s?out|timeout/i, '超时'],
  [/403|404/, '原文抓取失败'],
]
const rawFailKind = (err) => {
  if (!err) return null
  for (const [re, label] of FAIL_PATTERNS) if (re.test(err)) return label
  return null
}
const taskFailure = (t) => {
  const counted = Object.entries(t.extra?.fail_reasons || {})
  if (counted.length > 0) {
    return counted
      .sort((a, b) => b[1] - a[1])
      .map(([k, v]) => (v > 1 ? `${k}×${v}` : k))
      .join(' · ')
  }
  if (rawFailKind(t.error)) return rawFailKind(t.error)
  if (t.error) return String(t.error).slice(0, 120)
  return (t.failed || 0) > 0 ? `${n(t.failed)} 条失败` : null
}

/** One item's failure in a cell-wide phrase: the attribution when there is
 *  one, otherwise the first few characters of the raw error. */
const shortFail = (err) => {
  if (!err) return null
  return rawFailKind(err) || String(err).slice(0, 30)
}

/** A cluster label is English keywords; strip the storage key's prefix. */
const clusterName = (s) =>
  String(s || '')
    .replace(/^topic-/, '')
    .replace(/[-_]+/g, ' ')
    .trim()

/** Time today is a clock; anything older needs its date or it lies. */
const entryTime = (v) => {
  if (!v) return '—'
  const d = new Date(v)
  if (Number.isNaN(d.getTime())) return '—'
  return day(d) === day(new Date()) ? hhmm(d) : stamp(d)
}

/** What one run actually did — the fact under every stage and ledger row. */
const runFact = (t) => {
  const ex = t.extra || {}
  if (t.kind === 'fetch') {
    const f = ex.fetched && typeof ex.fetched === 'object' ? ex.fetched : ex
    if (f.inserted != null) {
      const updated = f.updated != null ? f.updated : Math.max(0, (t.total || 0) - (t.processed || 0))
      return `新 ${n(t.processed || f.inserted)} / 更新 ${n(updated)}`
    }
    return `${n(t.processed || 0)} 新`
  }
  if (t.kind === 'classify') {
    if (ex.noop || ex.quota_skip) return '无待分类'
    const ok = Math.max(0, (t.processed || t.total || 0) - (t.failed || 0))
    return `${n(ok)} 篇`
  }
  if (t.kind === 'rank' || t.kind === 'cluster') {
    const r = ex.result || {}
    if (t.kind === 'cluster') return r.members_updated != null ? `${n(r.members_updated)} 条入组` : '已跑完'
    return r.scored != null ? `${n(r.scored)} 条评分` : '已跑完'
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

const progressText = (t) => {
  if (t.kind === 'classify' && t.total > 0) return `${n(t.processed || 0)} / ${n(t.total)}`
  return runFact(t)
}

/** How a failed task recovers: the retry endpoint, or a named manual step. */
const RECOVERY = {
  fetch: '按原来源重跑抓取',
  classify: '按原来源重跑分类',
  rank: '重算评分',
  cluster: '重跑聚类',
  enrich: '重跑抓原文',
  curate: '重跑整理',
  purge: '重跑清理（会再次物理删除）',
}

/* ------------------------------------------------------------------ */
/* requests                                                           */
/* ------------------------------------------------------------------ */

const jsonInit = (body) => ({
  method: 'POST',
  headers: { 'Content-Type': 'application/json' },
  body: JSON.stringify(body),
})

/** FastAPI detail is a string or our own {code, message}; both must read. */
function detailMessage(detail, fallback) {
  if (!detail) return fallback
  if (typeof detail === 'string') return detail
  if (typeof detail === 'object') return detail.message || detail.error || JSON.stringify(detail)
  return String(detail)
}

async function apiFetch(path, init) {
  const r = await fetch(path, init)
  const data = await r.json().catch(() => null)
  if (!r.ok) {
    const detail = data?.detail
    const err = new Error(detailMessage(detail, `HTTP ${r.status}`))
    err.code = typeof detail === 'object' ? detail?.code : undefined
    err.detail = detail
    err.status = r.status
    throw err
  }
  return data
}

/** What a manual /api/fetch · /api/classify · /api/attention · /api/cluster run did. */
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
  const verb = d.task_id != null ? '已提交' : '已完成'
  return bits.length ? `${kind}${verb}：${bits.join(' · ')}。` : `${kind}${verb}。`
}

/* ------------------------------------------------------------------ */
/* page                                                               */
/* ------------------------------------------------------------------ */

const LEDGER_LIMIT = 30
const MOBILE_LEDGER_LIMIT = 15

/** Match the ledger's default depth to the viewport: a phone should not open
 *  on thirty four-line run records. */
function useCompact() {
  const [compact, setCompact] = useState(() =>
    typeof window !== 'undefined' && window.matchMedia('(max-width: 760px)').matches,
  )
  useEffect(() => {
    const mq = window.matchMedia('(max-width: 760px)')
    const onChange = () => setCompact(mq.matches)
    mq.addEventListener?.('change', onChange)
    return () => mq.removeEventListener?.('change', onChange)
  }, [])
  return compact
}

export default function Pipeline() {
  const tasks = useApi('/api/tasks?limit=120', { interval: 8000 })
  const health = useApi('/api/health/pipeline', { interval: 20000 })
  const sidebar = useApi('/api/sidebar', { interval: 20000 })
  const backfill = useApi('/api/backfill', { interval: 6000 })
  const enrich = useApi('/api/enrich', { interval: 8000 })
  const workflows = useApi('/api/workflows', { interval: 30000 })
  const curation = useApi('/api/curation', { interval: 20000 })
  const quota = useApi('/api/quota', { interval: 30000 })
  const sources = useApi('/api/sources')
  const compact = useCompact()

  // The item list is the classify/rank/cluster half of the board: one request
  // carries the queue counts, the live classify run and the rows for the
  // selected filter. Filtering server-side keeps a 20k corpus off the wire;
  // the phone asks for a shorter slice because the page is read standing up.
  const [itemFilter, setItemFilter] = useState('all')
  const itemLimit = compact ? 16 : 40
  const board = useApi(`/api/pipeline/board?limit=${itemLimit}&status=${itemFilter}`, {
    interval: 7000,
  })

  const [notice, setNotice] = useState(null)
  const [curBusy, setCurBusy] = useState(null)
  const [curReport, setCurReport] = useState(null)
  const [enrichBusy, setEnrichBusy] = useState(false)
  const [backfillBusy, setBackfillBusy] = useState(false)
  const [quotaBusy, setQuotaBusy] = useState(false)
  const [autorunBusy, setAutorunBusy] = useState(false)
  const [openTask, setOpenTask] = useState(null)
  const [showAllTasks, setShowAllTasks] = useState(false)
  const ledgerLimit = compact ? MOBILE_LEDGER_LIMIT : LEDGER_LIMIT

  // A receipt, not a monument: it says what happened, then leaves.
  useEffect(() => {
    if (!notice) return undefined
    const t = setTimeout(() => setNotice(null), 7000)
    return () => clearTimeout(t)
  }, [notice])

  const notify = (kind, text) => setNotice({ kind, text })

  /* ---------------- derived facts ---------------- */

  const taskList = useMemo(() => (Array.isArray(tasks.data) ? tasks.data : []), [tasks.data])
  const running = useMemo(() => taskList.filter((t) => t.status === 'running'), [taskList])
  const failedTasks = useMemo(
    () => taskList.filter((t) => t.status === 'error' || (t.failed || 0) > 0),
    [taskList],
  )
  const runsByKind = useMemo(() => {
    const m = {}
    for (const t of taskList) (m[t.kind] || (m[t.kind] = [])).push(t)
    return m
  }, [taskList])

  const rules = workflows.data?.rules || []
  const enabledRules = rules.filter((r) => r.enabled)
  const rowsLive = workflows.data?.autorun === false || Boolean(workflows.data?.enabled)
  const orderedRules = useMemo(
    () =>
      [...rules].sort(
        (a, b) => stageRank(a.kind) - stageRank(b.kind) || String(a.id).localeCompare(String(b.id)),
      ),
    [rules],
  )

  const bf = backfill.data
  const remaining = Object.entries(bf?.remaining || {})
  const remainingTotal = remaining.reduce((s, [, v]) => s + v, 0)
  const bfUnknown = bf == null
  const quotaExhausted = Boolean(quota.data?.exhausted)
  const quotaState = quota.data?.state
  const summary = sidebar.data?.summary || {}
  const sideKnown = sidebar.data != null

  /* The per-item half of the board. Counts are null when the read failed —
     an unknown queue is not an empty queue. */
  const boardData = board.data
  const queue = boardData?.queue || {}
  const boardRun = boardData?.run || null
  const boardItems = useMemo(
    () => (Array.isArray(boardData?.items) ? boardData.items : []),
    [boardData],
  )
  const queueValue = (v) => (v == null ? '—' : n(v))

  const runningByKind = useMemo(() => {
    const m = {}
    for (const t of running) m[t.kind] = t
    return m
  }, [running])

  /* Repetition is the news in a failure mailbox: the same cluster error
     thirty times is one operational fact, not thirty rows. Group by stage +
     attributed reason, newest group first, and retry the latest task. */
  const failureGroups = useMemo(() => {
    const groups = new Map()
    for (const t of failedTasks) {
      const reason =
        taskFailure(t) || (t.status === 'error' ? '任务失败，原因未记录' : '有失败条目')
      const key = `${t.kind}\u0000${reason}`
      let group = groups.get(key)
      if (!group) {
        group = { key, kind: t.kind, reason, tasks: [], latest: t }
        groups.set(key, group)
      }
      group.tasks.push(t)
      if (new Date(t.started_at || 0) > new Date(group.latest.started_at || 0)) {
        group.latest = t
      }
    }
    return [...groups.values()].sort(
      (a, b) => new Date(b.latest.started_at || 0) - new Date(a.latest.started_at || 0),
    )
  }, [failedTasks])

  /* One row of truth per stage: latest run from the ledger, interval / stale
     verdict from the server's health read. */
  const stageMap = useMemo(() => {
    const map = {}
    for (const st of ALL_STAGES) {
      const h = health.data?.stages?.[st.kind] || null
      const latest = (runsByKind[st.kind] || [])[0] || null
      let state = 'quiet'
      let when = '未运行'
      if (latest) {
        if (latest.status === 'running') {
          state = 'running'
          when = `运行中 · 起于 ${hhmm(latest.started_at)}`
        } else if (latest.status === 'error' || (latest.failed || 0) > 0) {
          state = 'fail'
          when = `${hhmm(latest.started_at)} · ${relTime(latest.started_at)}`
        } else if (h?.stale) {
          state = 'stale'
          when = `${hhmm(latest.started_at)} · ${relTime(latest.started_at)}`
        } else {
          state = 'ok'
          when = `${hhmm(latest.started_at)} · ${relTime(latest.started_at)}`
        }
      } else if (h?.latest) {
        // The ledger failed to read but the health endpoint still knows the
        // last activity — say the time, don't pretend the stage never ran.
        when = `${hhmm(h.latest)} · ${relTime(h.latest)}`
        state = h.stale ? 'stale' : 'ok'
      } else if (h?.stale) {
        state = 'stale'
      }
      if (st.kind === 'enrich' && enrich.data?.running) {
        state = 'running'
        when = '运行中'
      }
      const interval = h?.interval_min ?? null
      const next =
        latest && interval
          ? new Date(new Date(latest.started_at).getTime() + interval * 60000)
          : h?.latest && interval
            ? new Date(new Date(h.latest).getTime() + interval * 60000)
            : null
      // A promised beat that has passed is a due stage, not a reason to skip
      // to the next stage that happens to be in the future.
      const anchor = latest?.started_at || h?.latest || null
      const due =
        Boolean(interval && anchor && latest?.status !== 'running') &&
        Date.now() > new Date(anchor).getTime() + interval * 60000
      map[st.kind] = { ...st, h, latest, state, when, interval, next, due }
    }
    return map
  }, [runsByKind, health.data, enrich.data])

  const stageFact = (info) => {
    if (info.kind === 'enrich' && enrich.data?.running) {
      return `每次 ${enrich.data.limit || 10} 篇`
    }
    const t = info.latest
    if (!t) return '按需运行'
    if (t.status === 'running') {
      return `${n(t.processed || 0)} / ${t.total ? n(t.total) : '—'}`
    }
    if (t.status === 'error') return `失败 · ${taskFailure(t) || '原因未记录'}`
    if ((t.failed || 0) > 0) return `${runFact(t)} · ${n(t.failed)} 失败`
    if (info.state === 'stale') return `断流 · ${tagOf(t) || runFact(t)}`
    return tagOf(t) || runFact(t)
  }

  const staleStages = useMemo(
    () => ALL_STAGES.map((s) => stageMap[s.kind]).filter((s) => s?.h?.stale),
    [stageMap],
  )

  /* ---------------- step grid ---------------- */

  /** The run of one kind that is on air right now, if any. */
  const liveFor = (kind) => {
    if (kind === 'classify' && boardRun?.running) {
      return {
        source: boardRun.source,
        processed: boardRun.processed || 0,
        total: boardRun.total || 0,
      }
    }
    const t = runningByKind[kind]
    return t
      ? { source: t.source, processed: t.processed || 0, total: t.total || 0 }
      : null
  }

  const stepProgress = (kind) => {
    const live = liveFor(kind)
    if (!live || !live.total) return null
    return {
      processed: live.processed,
      total: live.total,
      pct: Math.min(100, Math.round((live.processed / live.total) * 100)),
    }
  }

  /** What the step is measured in: a backlog for item stages, output for a batch. */
  const stepHero = (kind, info) => {
    if (kind === 'fetch') {
      if (info.latest) return runFact(info.latest)
      return info.h?.latest ? '—' : '按需运行'
    }
    const q = kind === 'classify' ? queue.classify : kind === 'rank' ? queue.score : queue.cluster
    const word = STEP_QUEUE_WORD[kind]
    return q == null ? `— ${word}` : `${n(q)} ${word}`
  }

  const stepLast = (kind, info) => {
    if (info.state === 'fail') {
      return `失败 · ${taskFailure(info.latest) || '原因未记录'}`
    }
    if (info.state === 'stale') {
      return `断流 · ${info.h ? ageText(info.h.age_min) : '未知'}未跑`
    }
    const live = liveFor(kind)
    if (live) {
      const amount = live.total
        ? `${n(live.processed)} / ${n(live.total)}`
        : live.processed
          ? `${n(live.processed)} 条`
          : null
      return ['运行中', live.source || null, amount].filter(Boolean).join(' · ')
    }
    if (!info.latest && !info.h?.latest) return '未运行'
    const fact = kind === 'fetch' ? null : stageFact(info)
    return `${info.when}${fact ? ` · ${fact}` : ''}`
  }

  const stepNext = (info) => {
    if (!info.interval) return '分类后自动'
    const next =
      info.next && info.next.getTime() > Date.now()
        ? `下次 ${nextText(info.next)}`
        : '已到点'
    return `${cadenceText(info.interval)} · ${next}`
  }

  /* Side loops are maintenance, not the spine: they belong beside the
     upkeep controls, where their next beat is acted on. */
  const sideLoops = SPINE_SIDE.map((st) => {
    const info = stageMap[st.kind]
    const at = info?.latest?.started_at || info?.h?.latest
    const live = info?.state === 'running'
    const fact =
      st.kind === 'enrich' && enrich.data?.running
        ? `每次 ${enrich.data.limit || 10} 篇`
        : stageFact(info)
    return {
      kind: st.kind,
      label: st.label,
      state: info?.state || 'quiet',
      when: live ? '运行中' : at ? relTime(at) : '未运行',
      fact,
      cadence: info?.interval ? cadenceText(info.interval) : '按需',
      next: info?.next
        ? info.next.getTime() > Date.now()
          ? `下次 ${nextText(info.next)}`
          : '已到点'
        : '',
    }
  })

  /* The signature rail: the last beat of each spine stage, now, and the two
     next cues the station has promised. Clock order, never configuration.

     A running rank/cluster beat is folded into 「现在」 (the step card carries
     its source and progress), and a completed auto beat is dropped when it
     shares a minute with the previous beat or with now — otherwise a shift
     that runs classify → rank → cluster back-to-back prints 00:41 twice. */
  const railMarks = useMemo(() => {
    const past = []
    const addStage = (kind, label, note) => {
      const info = stageMap[kind]
      if (!info?.latest && !info?.h?.latest) return
      const at = info?.latest?.started_at || info?.h?.latest
      const fail = info?.state === 'fail'
      const live = info?.state === 'running'
      past.push({
        time: hhmm(at),
        title: label,
        note: live ? '运行中' : fail ? '失败' : note || relTime(at),
        state: live ? 'live' : 'past',
        sort: new Date(at).getTime(),
      })
    }
    addStage('fetch', '抓取', stageMap.fetch?.latest ? runFact(stageMap.fetch.latest) : null)
    addStage(
      'classify',
      '分类',
      stageMap.classify?.latest ? `${n(stageMap.classify.latest.processed || 0)} 篇` : null,
    )

    const nowMinute = hhmm(new Date())
    const autoRunning = running.some((t) => t.kind === 'rank' || t.kind === 'cluster')
    const auto = [stageMap.rank?.latest, stageMap.cluster?.latest]
      .filter(Boolean)
      .sort((a, b) => new Date(b.started_at) - new Date(a.started_at))[0]
    if (auto && !autoRunning) {
      const minute = hhmm(auto.started_at)
      const collides = minute === nowMinute || past.some((m) => m.time === minute)
      if (!collides) {
        past.push({
          time: minute,
          title: '评分·聚类',
          note: auto.status === 'error' ? '失败' : '自动接力',
          state: 'past',
          sort: new Date(auto.started_at).getTime(),
        })
      }
    }
    past.sort((a, b) => a.sort - b.sort)

    const runningLabels = [...new Set(running.map((t) => STAGE_LABEL[t.kind] || t.kind))]
    const nowNote =
      runningLabels.length === 0
        ? '空档'
        : runningLabels.length <= 2
          ? `${runningLabels.join('、')} 在跑`
          : `${runningLabels.length} 个任务在跑`
    const now = {
      time: nowMinute,
      title: '现在',
      note: nowNote,
      state: 'now',
    }

    const due = SPINE_MAIN.map((s) => stageMap[s.kind]).filter((s) => s?.due)
    const future = ALL_STAGES.map((s) => stageMap[s.kind])
      .filter((s) => s?.next && s.next.getTime() > Date.now())
      .sort((a, b) => a.next - b.next)
      .slice(0, due.length > 0 ? 1 : 2)
      .map((s) => ({
        time: hhmm(s.next),
        title: s.label,
        note: cadenceText(s.interval) || '按需',
        state: 'next',
      }))

    const late = due.length
      ? [{ time: '待跑', title: '待跑', note: due.map((s) => s.label).join('、'), state: 'due' }]
      : []

    return [...past, now, ...late, ...future]
  }, [stageMap, running])

  /* A promised main-stage beat that has already passed outranks a side loop
     that happens to be due later: the shift needs to know the spine is late. */
  const nextCue = useMemo(() => {
    const due = SPINE_MAIN.map((s) => stageMap[s.kind]).filter((s) => s?.due)
    if (due.length > 0) {
      return { due: true, label: due.map((s) => s.label).join('、') }
    }
    let best = null
    for (const st of ALL_STAGES) {
      const info = stageMap[st.kind]
      if (info?.next && info.next.getTime() > Date.now()) {
        if (!best || info.next < best.at) best = { at: info.next, label: st.label }
      }
    }
    return best
  }, [stageMap])

  const nextCueText = nextCue
    ? nextCue.due
      ? `${nextCue.label} 待跑`
      : `下一班 ${hhmm(nextCue.at)} · ${nextCue.label}`
    : '下一班 —'

  /* ---------------- actions ---------------- */

  const notifyError = (prefix, e) => {
    const d = e?.detail
    if (d && typeof d === 'object' && d.quota_exhausted) {
      quota.reload()
      notify(
        'alert',
        `${prefix}：额度耗尽（${QUOTA_KIND[d.kind] || d.kind || '未知'}），预计 ${full(d.reset_at)} 恢复。${d.message || ''}`,
      )
      return
    }
    notify('alert', `${prefix}：${e?.message || e}`)
  }

  // ---- curation ----
  const curationCall = async (label, path, body, okText) => {
    setCurBusy(label)
    try {
      const data = await apiFetch(path, jsonInit(body))
      curation.reload()
      if (okText) notify('ok', typeof okText === 'function' ? okText(data) : okText)
      return data
    } catch (e) {
      notify('alert', `${label}失败：${e.message}`)
      return null
    } finally {
      setCurBusy(null)
    }
  }

  const scanJunk = async () => {
    const data = await curationCall('扫描', '/api/curation/scan', { dry_run: true, limit: 5000 })
    if (data) setCurReport(data)
  }
  const markJunk = async () => {
    const data = await curationCall(
      '标记',
      '/api/curation/scan',
      { dry_run: false, limit: 5000 },
      (d) => `已标记删除 ${n(d.marked)} 篇（软删除，可恢复）。`,
    )
    if (data) setCurReport(null)
  }
  const restoreMarked = async () => {
    await curationCall('恢复', '/api/curation/restore', { all: true }, (d) => `已恢复 ${n(d.restored)} 篇。`)
  }

  // The one irreversible action on the page; two presses, arm expires in 4s.
  const purge = useArmedAction(async () => {
    await curationCall(
      '物理删除',
      '/api/curation/purge',
      { grace_days: 7, confirm: true },
      (d) => `已物理删除 ${n(d.purged)} 篇。`,
    )
  })

  // ---- enrich / backfill / quota ----
  const runEnrich = async (recoverOnly) => {
    setEnrichBusy(true)
    try {
      const data = await apiFetch(
        '/api/enrich',
        jsonInit(recoverOnly ? { limit: 10, recover_only: true } : { limit: 10 }),
      )
      enrich.reload()
      if (data?.started) {
        notify(
          'ok',
          recoverOnly
            ? '已开始抢救被标记的条目（抓到正文会自动取消标记并重写摘要）。'
            : '已开始抓取原文（每次 10 篇，状态见此处）。',
        )
      } else {
        notify('alert', `抓原文没有启动：${data?.reason || '未知原因'}`)
      }
    } catch (e) {
      notifyError('抓原文没有启动', e)
    } finally {
      setEnrichBusy(false)
    }
  }

  const toggleBackfill = async () => {
    const stopping = Boolean(bf?.running)
    setBackfillBusy(true)
    try {
      const data = await apiFetch(
        stopping ? '/api/backfill/stop' : '/api/backfill/start',
        { method: 'POST' },
      )
      backfill.reload()
      if (stopping) {
        notify('ok', data?.stopped ? '已暂停回填。' : '回填本来就没在跑。')
      } else {
        notify(
          'ok',
          data?.already_running
            ? `回填已在运行（pid ${data.pid}）。`
            : `已开始回填（pid ${data.pid ?? '—'}）。`,
        )
      }
    } catch (e) {
      notify('alert', `${stopping ? '暂停' : '开始'}回填失败：${e.message}`)
    } finally {
      setBackfillBusy(false)
    }
  }

  const clearQuota = async () => {
    setQuotaBusy(true)
    try {
      await apiFetch('/api/quota/clear', { method: 'POST' })
      quota.reload()
      notify('ok', '额度状态已清除；分类会从下一班继续。')
    } catch (e) {
      notify('alert', `清除额度状态失败：${e.message}`)
    } finally {
      setQuotaBusy(false)
    }
  }

  // ---- workflows ----
  const toggleAutorun = async (next) => {
    setAutorunBusy(true)
    try {
      await apiFetch('/api/workflows/enabled', jsonInit({ enabled: next }))
      workflows.reload()
      notify('ok', next ? '自动模式总开关已开。' : '自动模式总开关已关；定时器节拍不受影响。')
    } catch (e) {
      notify('alert', `总开关未保存：${e.message}`)
    } finally {
      setAutorunBusy(false)
    }
  }

  const patchRule = async (rule, patch) => {
    try {
      await apiFetch(`/api/workflows/rules/${encodeURIComponent(rule.id)}`, {
        method: 'PATCH',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(patch),
      })
      workflows.reload()
    } catch (e) {
      notify('alert', `规则 ${rule.id} 未保存：${e.message}`)
    }
  }

  const runRule = async (rule) => {
    try {
      const data = await apiFetch(
        `/api/workflows/trigger/${encodeURIComponent(rule.id)}`,
        { method: 'POST' },
      )
      tasks.reload()
      workflows.reload()
      if (data?.task_id) {
        notify('ok', data.message || `已按规则 ${rule.id} 提交任务 #${data.task_id}。`)
      } else {
        notify('ok', data?.message || `规则 ${rule.id} 没有可处理的数据，本次未提交任务。`)
      }
    } catch (e) {
      notifyError(`规则 ${rule.id} 触发失败`, e)
    }
  }

  // ---- ledger ----
  const focusTask = (id) => {
    const idx = taskList.findIndex((t) => t.id === id)
    if (idx >= ledgerLimit) setShowAllTasks(true)
    setOpenTask(id)
    requestAnimationFrame(() => {
      requestAnimationFrame(() => {
        document.getElementById(`pipeline-task-${id}`)?.scrollIntoView({
          block: 'center',
          behavior: window.matchMedia('(prefers-reduced-motion: reduce)').matches
            ? 'auto'
            : 'smooth',
        })
      })
    })
  }

  const openIndex = openTask == null ? -1 : taskList.findIndex((t) => t.id === openTask)
  const showAllEffective = showAllTasks || openIndex >= ledgerLimit
  const ledgerTasks = showAllEffective ? taskList : taskList.slice(0, ledgerLimit)

  /* ---------------- section verdicts ---------------- */

  const guardCount = quotaExhausted ? (
    <span className="pipeline-alert-word">额度耗尽</span>
  ) : staleStages.length > 0 ? (
    <span className="pipeline-alert-word">{staleStages.length} 断流</span>
  ) : running.length > 0 ? (
    '运行中'
  ) : SPINE_MAIN.some((s) => stageMap[s.kind]?.due) ? (
    '待跑'
  ) : failedTasks.length > 0 ? (
    '有失败'
  ) : (
    '全线通畅'
  )

  const itemEmpty =
    itemFilter === 'failed'
      ? '最近一次分类没有失败条目。'
      : itemFilter === 'pending'
        ? '没有待处理的条目。'
        : '还没有条目进入分类。'

  return (
    <div className="wrap pipeline">
      <PageHead
        title="管线"
        meta={`${day(new Date())} ${weekdayLabel(new Date())}`}
        facts={[
          { label: '在跑', value: running.length, alert: running.length > 0 },
          { label: '待分类', value: board.data ? queueValue(queue.classify) : '…' },
          { label: '待评分', value: board.data ? queueValue(queue.score) : '…' },
          { label: '失败', value: failedTasks.length, alert: failedTasks.length > 0 },
        ]}
      />

      {notice && (
        <div className="pipeline-notice" data-kind={notice.kind} role="status" aria-live="polite">
          <span>{notice.text}</span>
          <button type="button" className="pipeline-link" onClick={() => setNotice(null)}>
            关闭
          </button>
        </div>
      )}

      {/* ---------------- 1. 步进 ---------------- */}
      <Section
        title="步进"
        count={guardCount}
        tools={<span className="section-tools">{nextCueText}</span>}
      >
        {health.error && (
          <p className="pipeline-readfail">
            服务端健康判定读取失败（{health.error}）；阶段状态按台账事实判断。
            <button type="button" className="pipeline-link" onClick={health.reload}>
              重试
            </button>
          </p>
        )}

        <div className="pipeline-flow">
          <Rail marks={railMarks} label="本班时间轴" orientation={compact ? 'column' : 'row'} />
        </div>

        <ol className="pipeline-steps">
          {SPINE_MAIN.map((st, i) => {
            const info = stageMap[st.kind]
            const progress = stepProgress(st.kind)
            const bad = info.state === 'fail' || info.state === 'stale'
            return (
              <li className="pipeline-step" data-state={info.state} key={st.kind}>
                <span className="pipeline-step-head">
                  <span className="pipeline-cue">{String(i + 1).padStart(2, "0")}</span>
                  <span className="pipeline-step-name">{st.label}</span>
                  <span className="pipeline-step-unit">{STEP_UNIT[st.kind]}</span>
                </span>
                <span className="pipeline-step-hero">{stepHero(st.kind, info)}</span>
                <span className="pipeline-step-last" data-alert={bad ? "true" : undefined}>
                  {stepLast(st.kind, info)}
                </span>
                <span className="pipeline-step-next">{stepNext(info)}</span>
                {progress && (
                  <span className="pipeline-step-bar" aria-hidden="true">
                    <span style={{ width: `${progress.pct}%` }} />
                  </span>
                )}
              </li>
            )
          })}
        </ol>
      </Section>

      {/* ---------------- 2. 条目 ---------------- */}
      <Section
        title="条目"
        count={
          board.data
            ? `${n(boardItems.length)} 条`
            : board.error
              ? '读取失败'
              : '—'
        }
      >
        <div className="pipeline-entry-toolbar" aria-busy={board.loading || undefined}>
          <span className="pipeline-entry-queues">
            <span>
              待分类 <b>{board.data ? queueValue(queue.classify) : '…'}</b>
            </span>
            <span>
              待评分 <b>{board.data ? queueValue(queue.score) : '…'}</b>
            </span>
            <span>
              待入组 <b>{board.data ? queueValue(queue.cluster) : '…'}</b>
            </span>
          </span>
          <span className="pipeline-filters" role="group" aria-label="条目筛选">
            {ITEM_FILTERS.map(([key, label]) => (
              <button
                key={key}
                type="button"
                className="chip"
                aria-pressed={itemFilter === key}
                onClick={() => setItemFilter(key)}
              >
                {label}
              </button>
            ))}
          </span>
        </div>

        {board.error && !board.data ? (
          <Failed what="条目处理状态" error={board.error} onRetry={board.reload} />
        ) : board.loading && !board.data ? (
          <Loading />
        ) : (
          <>
            {boardRun?.running && <LiveClassify run={boardRun} />}
            {boardItems.length === 0 ? (
              <p className="pipeline-entry-empty">{itemEmpty}</p>
            ) : (
              <div
                className="pipeline-entries"
                role="table"
                aria-label="条目处理状态"
                aria-busy={board.loading || undefined}
              >
                <div className="pipeline-entries-head" role="row">
                  <span role="columnheader">#</span>
                  <span role="columnheader">条目</span>
                  <span role="columnheader">分类</span>
                  <span role="columnheader">评分</span>
                  <span role="columnheader">聚类</span>
                </div>
                {boardItems.map((it) => (
                  <ItemRow item={it} key={it.id} />
                ))}
              </div>
            )}
          </>
        )}
      </Section>

      {/* ---------------- 3. 失败信箱 ---------------- */}
      <Section
        title="失败信箱"
        count={
          failedTasks.length === 0 && staleStages.length === 0 ? (
            '无待处理'
          ) : (
            <span className="pipeline-alert-word">
              {[
                failedTasks.length
                  ? `${n(failedTasks.length)} 次 / ${failureGroups.length} 组`
                  : null,
                staleStages.length ? `${staleStages.length} 断流` : null,
              ]
                .filter(Boolean)
                .join(' · ')}
            </span>
          )
        }
      >
        {quotaExhausted && (
          <div className="pipeline-quota" role="alert">
            <div className="pipeline-quota-body">
              <strong>
                Token Plan 额度已耗尽（
                {QUOTA_KIND[quotaState?.kind] || quotaState?.kind || '未知窗口'}）。
              </strong>
              分类会被直接拒绝；抓取、评分与聚类不受影响。
              {quotaState?.reset_at && (
                <span className="state-hint">
                  {quotaState.kind === 'plan' ? '下次自动重试：' : '预计恢复：'}
                  {full(quotaState.reset_at)}（北京时间）
                </span>
              )}
            </div>
            <button
              type="button"
              className="btn btn-sm btn-danger"
              onClick={clearQuota}
              disabled={quotaBusy}
            >
              {quotaBusy ? '清除中…' : '我已充值'}
            </button>
          </div>
        )}

        {tasks.error && !tasks.data ? (
          <Failed what="失败信箱" error={tasks.error} onRetry={tasks.reload} />
        ) : tasks.loading && !tasks.data ? (
          <Loading />
        ) : failedTasks.length === 0 && staleStages.length === 0 ? (
          <div className="pipeline-quiet">
            <span>
              <b>最近 {n(taskList.length)} 次运行里没有失败。</b>
            </span>
            {health.data ? null : (
              <span className="pipeline-hint">健康判定读取失败，断流情况未知。</span>
            )}
          </div>
        ) : (
          <>
            <ul className="pipeline-mail">
              {failureGroups.slice(0, 8).map((group) => {
                const sources = [...new Set(group.tasks.map((t) => t.source))]
                const count = group.tasks.length
                return (
                  <li className="pipeline-mail-row" key={group.key}>
                    <span className="pipeline-mail-id">
                      {count > 1 ? `${n(count)} 次` : `#${group.latest.id}`}
                    </span>
                    <span className="pipeline-mail-main">
                      <span className="pipeline-mail-title">
                        {STAGE_LABEL[group.kind] || group.kind} · {sources.slice(0, 2).join(' · ')}
                        {sources.length > 2 ? ` +${sources.length - 2}` : ''}
                      </span>
                      <span className="pipeline-mail-reason" title={group.reason}>
                        {group.reason}
                        {count > 1 && (
                          <span className="pipeline-mail-count">
                            {` · 最新 #${group.latest.id}`}
                          </span>
                        )}
                      </span>
                    </span>
                    <span className="pipeline-mail-when">
                      {relTime(group.latest.started_at)}
                    </span>
                    <span className="pipeline-mail-actions">
                      <RetryAction
                        task={group.latest}
                        notify={notify}
                        onDone={tasks.reload}
                      />
                      <button
                        type="button"
                        className="btn btn-sm btn-quiet"
                        onClick={() => focusTask(group.latest.id)}
                      >
                        看台账
                      </button>
                    </span>
                  </li>
                )
              })}
              {staleStages.map((info) => (
                <li className="pipeline-mail-row" data-type="stale" key={`stale-${info.kind}`}>
                  <span className="pipeline-mail-id">断流</span>
                  <span className="pipeline-mail-main">
                    <span className="pipeline-mail-title">{info.label} · 阶段停摆</span>
                    <span className="pipeline-mail-reason" data-quiet="true">
                      超过 {ageText(info.h.age_min)}没跑（承诺：
                      {cadenceProse(info.h.interval_min) || '—'}）。
                    </span>
                  </span>
                  <span className="pipeline-mail-when">—</span>
                  <span className="pipeline-mail-actions">
                    <button type="button" className="btn btn-sm btn-quiet" onClick={health.reload}>
                      重新判定
                    </button>
                  </span>
                </li>
              ))}
            </ul>
            {failureGroups.length > 8 && (
              <p className="pipeline-hint">
                另有 {n(failureGroups.length - 8)} 组失败，见台账。
              </p>
            )}
          </>
        )}
      </Section>

      {/* ---------------- 4. 运行台 ---------------- */}
      <Section
        title="运行台"
        count={
          workflows.data == null
            ? workflows.error
              ? '读取失败'
              : '—'
            : `${enabledRules.length} / ${rules.length} 条启用`
        }
        tools={
          workflows.data == null ? null : workflows.data.autorun === false ? (
            <span className="section-tools">定时器接管 · 手动触发可用</span>
          ) : (
            <label className="switch pipeline-autorun">
              <input
                type="checkbox"
                role="switch"
                aria-label="自动模式总开关"
                checked={Boolean(workflows.data.enabled)}
                disabled={autorunBusy}
                onChange={(e) => toggleAutorun(e.target.checked)}
              />
              <span className="switch-track" />
              <span className="pipeline-switch-word">自动模式</span>
            </label>
          )
        }
      >
        {workflows.error && !workflows.data ? (
          <Failed what="自动模式规则" error={workflows.error} onRetry={workflows.reload} />
        ) : workflows.loading && !workflows.data ? (
          <Loading />
        ) : rules.length === 0 ? (
          <Empty hint="规则文件为空；仍可在下方「临时跑一次」手动触发。">
            没有配置任何规则。
          </Empty>
        ) : (
          <>
            {workflows.data.autorun !== false && !workflows.data.enabled && (
              <p className="pipeline-note pipeline-note-alert">
                总开关已关：规则不会自动开火。
              </p>
            )}

            <div className="pipeline-rules" data-muted={rowsLive ? undefined : "true"}>
              {orderedRules.map((rule) => (
                <RuleRow
                  key={rule.id}
                  rule={rule}
                  muted={!rowsLive}
                  scheduled={workflows.data.autorun !== false}
                  lastRun={
                    (runsByKind[rule.kind] || []).find(
                      (t) => rule.source === '*' || t.source === rule.source,
                    ) || null
                  }
                  healthLast={health.data?.stages?.[rule.kind]?.latest || null}
                  stageNext={stageMap[rule.kind]?.next || null}
                  intervalOverride={health.data?.stages?.[rule.kind]?.interval_min ?? null}
                  stageStale={Boolean(health.data?.stages?.[rule.kind]?.stale)}
                  onPatch={(patch) => patchRule(rule, patch)}
                  onRun={() => runRule(rule)}
                />
              ))}
            </div>

            <details className="pipeline-disclosure">
              <summary>
                <span>临时跑一次</span>
              </summary>
              <div className="pipeline-disclosure-body">
                <OneOff
                  sources={sources.data?.fetchers || []}
                  quotaExhausted={quotaExhausted}
                  notify={notify}
                  onStarted={() => tasks.reload()}
                />
              </div>
            </details>
          </>
        )}
      </Section>

      {/* ---------------- 5. 维护 ---------------- */}
      <Section title="维护" count={curationCount(curation.data)}>
        <ul className="pipeline-loops" aria-label="低频维护">
          {sideLoops.map((loop) => (
            <li className="pipeline-loop" data-state={loop.state} key={loop.kind}>
              <span className="pipeline-loop-name">{loop.label}</span>
              <span className="pipeline-loop-fact">
                {loop.when} · {loop.fact}
              </span>
              <span className="pipeline-loop-cadence">
                {loop.cadence}
                {loop.next ? ` · ${loop.next}` : ""}
              </span>
            </li>
          ))}
        </ul>

        {curation.error && !curation.data ? (
          <Failed what="内容整理状态" error={curation.error} onRetry={curation.reload} />
        ) : curation.loading && !curation.data ? (
          <Loading />
        ) : curation.data ? (
          <Upkeep
            curation={curation.data}
            curBusy={curBusy}
            curReport={curReport}
            purge={purge}
            onScan={scanJunk}
            onMark={markJunk}
            onRestore={restoreMarked}
            enrich={enrich}
            enrichBusy={enrichBusy}
            onEnrich={runEnrich}
            backfill={backfill}
            remaining={remaining}
            remainingTotal={remainingTotal}
            backfillBusy={backfillBusy}
            onToggleBackfill={toggleBackfill}
          />
        ) : null}
      </Section>

      {/* ---------------- 6. 台账 ---------------- */}
      <Section
        title="台账"
        count={taskList.length > 0 ? `${n(taskList.length)} 条` : undefined}
        tools={
          taskList.length > ledgerLimit ? (
            <button
              type="button"
              className="btn btn-sm btn-quiet"
              onClick={() => {
                if (showAllEffective) {
                  if (openIndex >= ledgerLimit) setOpenTask(null)
                  setShowAllTasks(false)
                } else {
                  setShowAllTasks(true)
                }
              }}
            >
              {showAllEffective
                ? `只看最近 ${ledgerLimit} 条`
                : `展开更早的 ${n(taskList.length - ledgerLimit)} 条`}
            </button>
          ) : null
        }
      >
        {tasks.error && !tasks.data ? (
          <Failed what="台账" error={tasks.error} onRetry={tasks.reload} />
        ) : tasks.loading && !tasks.data ? (
          <Loading />
        ) : taskList.length === 0 ? (
          <Empty hint="抓取或分类跑过一次后，台账会记下每个阶段。">还没有任何运行记录。</Empty>
        ) : (
          <Ledger
            rows={ledgerTasks}
            openTask={openTask}
            setOpenTask={setOpenTask}
            notify={notify}
            onRetried={tasks.reload}
          />
        )}
      </Section>
    </div>
  )
}

/* ------------------------------------------------------------------ */
/* the item list                                                       */
/* ------------------------------------------------------------------ */

/** The live classify run: one line, one bar, no card. */
function LiveClassify({ run }) {
  const pct = run.total ? Math.min(100, Math.round(((run.processed || 0) / run.total) * 100)) : 0
  const amount = run.total
    ? `${n(run.processed || 0)} / ${n(run.total)}`
    : run.processed
      ? `${n(run.processed)} 条`
      : null
  return (
    <div className="pipeline-live" role="status">
      <span className="pipeline-live-dot" aria-hidden="true" />
      <span className="pipeline-live-name">分类中 · {run.source}</span>
      {amount && <span className="pipeline-live-fact num">{amount}</span>}
      {run.total > 0 && (
        <span className="pipeline-live-bar" aria-hidden="true">
          <span style={{ width: `${pct}%` }} />
        </span>
      )}
    </div>
  )
}

/**
 * One article through the three item-level steps. Desktop is a ruled table;
 * on the phone the title takes the full width and the three states sit in a
 * row of three with their labels drawn above each value.
 */
function ItemRow({ item }) {
  const classify = item.stages?.classify || {}
  const score = item.stages?.score || {}
  const cluster = item.stages?.cluster || {}
  const classifyState = classify.state || 'pending'
  const category = classify.value || item.category
  const scorePct = score.state === 'done' ? pct(score.value) : null
  const clusterDone = cluster.state === 'done'
  const clusterLabel = clusterName(cluster.value || item.cluster?.hint)
  const failText = classify.error ? shortFail(classify.error) : null

  const classifyText =
    classifyState === 'done'
      ? category || '已分类'
      : classifyState === 'failed'
        ? '失败'
        : classifyState === 'running'
          ? '分类中'
          : classifyState === 'skipped'
            ? '跳过'
            : '待分类'

  return (
    <div className="pipeline-entry" data-state={item.item_state} role="row">
      <span className="pipeline-entry-id" role="cell">
        #{item.id}
      </span>
      <span className="pipeline-entry-main" role="cell">
        <Link className="pipeline-entry-title" to={`/reading/${item.id}`}>
          {item.title || '（无标题）'}
        </Link>
        <span className="pipeline-entry-meta">
          <span>{item.source}</span>
          <span aria-hidden="true">·</span>
          <span>{item.created_at ? `${entryTime(item.created_at)} 入库` : "入库时间未知"}</span>
          {!item.has_body && (
            <>
              <span aria-hidden="true">·</span>
              <span>无原文</span>
            </>
          )}
        </span>
      </span>
      <span
        className="pipeline-entry-cell"
        role="cell"
        data-label="分类"
        data-state={classifyState}
      >
        <span className="pipeline-entry-value">{classifyText}</span>
        {failText && (
          <span className="pipeline-entry-sub" data-alert="true">
            {failText}
          </span>
        )}
      </span>
      <span
        className="pipeline-entry-cell pipeline-entry-score"
        role="cell"
        data-label="评分"
        data-state={score.state}
      >
        {scorePct == null ? (
          <span className="pipeline-entry-value" data-empty="true">
            待评分
          </span>
        ) : (
          <>
            <span className="pipeline-entry-value num">{scorePct}</span>
            <span className="pipeline-entry-meter" aria-hidden="true">
              <span style={{ width: `${scorePct}%` }} />
            </span>
          </>
        )}
      </span>
      <span
        className="pipeline-entry-cell"
        role="cell"
        data-label="聚类"
        data-state={cluster.state}
      >
        {!clusterDone ? (
          <span className="pipeline-entry-value" data-empty="true">
            待入组
          </span>
        ) : (
          <>
            <span
              className="pipeline-entry-value num"
              title={clusterLabel || undefined}
            >
              {cluster.members != null ? `${n(cluster.members)} 条` : '已入组'}
            </span>
            {cluster.members > 1 && item.cluster?.rank != null && (
              <span className="pipeline-entry-sub">
                {item.cluster.rank === 1 ? '主条' : `组内 #${item.cluster.rank}`}
              </span>
            )}
          </>
        )}
      </span>
    </div>
  )
}


/* ------------------------------------------------------------------ */
/* building blocks                                                    */
/* ------------------------------------------------------------------ */

const curationCount = (c) => {
  if (!c) return '—'
  const total = c.has_content + c.missing_content + (c.missing_terminal || 0)
  return `原文 ${n(c.has_content)} / ${n(total)}`
}

function Readout({ label, value, note, alert }) {
  return (
    <div className="pipeline-readout">
      <span className="pipeline-readout-label">{label}</span>
      <span className="pipeline-readout-value" data-alert={alert ? 'true' : undefined}>
        {value}
      </span>
      {note && <span className="pipeline-readout-note">{note}</span>}
    </div>
  )
}

function SubHead({ title, meta }) {
  return (
    <div className="pipeline-subhead">
      <span>{title}</span>
      {meta != null && <span>{meta}</span>}
    </div>
  )
}

function ScanReport({ report }) {
  const reasons = Object.entries(report.by_reason || {})
  const samples = Object.entries(report.samples || {})
  return (
    <div className="pipeline-report">
      <div className="pipeline-report-head">
        <span>只读扫描 · 什么都没写</span>
        <span>
          候选 {n(report.scanned)} 篇 · 命中 {n(report.total)} 篇
        </span>
      </div>
      {reasons.length > 0 ? (
        <div className="pipeline-report-reasons">
          {reasons.map(([reason, count]) => (
            <div className="pipeline-report-reason" key={reason}>
              <span>{REASON_LABEL[reason] || reason}</span>
              <span>{n(count)} 篇</span>
            </div>
          ))}
        </div>
      ) : (
        <p className="pipeline-hint">没有发现明显的垃圾行。</p>
      )}
      {samples.map(([reason, rows]) => (
        <div className="pipeline-report-samples" key={reason}>
          <div className="pipeline-detail-micro">{REASON_LABEL[reason] || reason} · 示例</div>
          {rows.slice(0, 4).map((r) => (
            <div className="pipeline-report-sample" key={r.id}>
              <span className="pipeline-report-sample-title">{r.title || '（无标题）'}</span>
              <span className="pipeline-report-sample-meta">
                #{r.id} · {r.source} · {r.note}
              </span>
            </div>
          ))}
          {rows.length > 4 && <p className="pipeline-hint">只列前 4 条示例。</p>}
        </div>
      ))}
      <p className="pipeline-hint">确认无误后再点「标记无意义 / 原文丢失」；标记是软删除，可恢复。</p>
    </div>
  )
}

function Upkeep({
  curation,
  curBusy,
  curReport,
  purge,
  onScan,
  onMark,
  onRestore,
  enrich,
  enrichBusy,
  onEnrich,
  backfill,
  remaining,
  remainingTotal,
  backfillBusy,
  onToggleBackfill,
}) {
  const c = curation
  const ed = enrich.data || {}
  const enrichResult = ed.result
  const contentTotal = c.has_content + c.missing_content + (c.missing_terminal || 0)
  const contentPct = contentTotal ? Math.round((c.has_content / contentTotal) * 100) : 0
  const bf = backfill?.data || null

  return (
    <>
      <div className="pipeline-upkeep">
      <div className="pipeline-upkeep-main">
        <SubHead title="内容整理" />
        <Readout label="已标记删除" value={`${n(c.deleted)} 篇`} />
        {Object.entries(c.by_reason || {}).map(([reason, count]) => (
          <Readout
            key={reason}
            label={REASON_LABEL[reason] || reason}
            value={`${n(count)} 篇`}
          />
        ))}
        <Readout label="超过宽限期、可物理删除" value={`${n(c.purgeable)} 篇`} />
        {(c.held_for_recovery || 0) > 0 && (
          <Readout label="待抢救后再删" value={`${n(c.held_for_recovery)} 篇`} />
        )}
        <Readout label="已判定无法抓取" value={`${n(c.missing_terminal || 0)} 篇`} />
        <div className="pipeline-coverage">
          <span className="pipeline-coverage-label">原文已存</span>
          <span className="pipeline-bar">
            <span style={{ width: `${contentPct}%` }} />
          </span>
          <span className="pipeline-coverage-num">
            {n(c.has_content)} / {n(contentTotal)}
          </span>
        </div>

        <div className="pipeline-actions">
          <button type="button" className="btn btn-sm" onClick={onScan} disabled={curBusy !== null}>
            {curBusy === '扫描' ? '扫描中…' : '扫描（只读预览）'}
          </button>
          <button
            type="button"
            className="btn btn-sm btn-quiet"
            onClick={onMark}
            disabled={curBusy !== null}
          >
            {curBusy === '标记' ? '标记中…' : '标记无意义 / 原文丢失'}
          </button>
        </div>

        {curReport && <ScanReport report={curReport} />}

        <details className="pipeline-disclosure pipeline-disclosure-inline">
          <summary>
            <span>恢复标记</span>
          </summary>
          <div className="pipeline-disclosure-body">
            <button
              type="button"
              className="btn btn-sm btn-quiet"
              onClick={onRestore}
              disabled={curBusy !== null || !c.deleted}
            >
              {curBusy === '恢复' ? '恢复中…' : `恢复全部标记（${n(c.deleted)} 篇）`}
            </button>
          </div>
        </details>
      </div>

      <aside className="pipeline-upkeep-side">
        <SubHead title="补原文" />
        {enrich.error && !enrich.data ? (
          <Failed what="抓原文状态" error={enrich.error} onRetry={enrich.reload} />
        ) : enrich.loading && !enrich.data ? (
          <Loading />
        ) : (
          <>
            {!ed.running && !enrichResult && <Readout label="抓取状态" value="本班未跑" />}
            {ed.running && (
              <Readout label="抓取状态" value={`运行中 · 每次 ${ed.limit || 10} 篇`} alert />
            )}
            {ed.running && ed.started_at && <Readout label="开始于" value={stamp(ed.started_at)} />}
            {!ed.running && enrichResult && (
              <Readout
                label="上次结果"
                value={
                  enrichResult.error
                    ? '失败'
                    : `成功 ${n(enrichResult.ok || 0)} · 失败 ${n(enrichResult.failed || 0)} · 只有导航 ${n(enrichResult.nav_only || 0)}`
                }
                note={enrichResult.error || undefined}
                alert={Boolean(enrichResult.error)}
              />
            )}
            <div className="pipeline-actions">
              <button
                type="button"
                className="btn btn-sm"
                onClick={() => onEnrich(false)}
                disabled={enrichBusy || ed.running}
              >
                {enrichBusy ? '提交中…' : '抓取原文（10 篇）'}
              </button>
              <button
                type="button"
                className="btn btn-sm btn-quiet"
                onClick={() => onEnrich(true)}
                disabled={enrichBusy || ed.running}
              >
                抢救已标记（10 篇）
              </button>
            </div>
          </>
        )}

        <div className="pipeline-side-gap" />
        <SubHead title="回填" meta={bf?.running ? '运行中' : null} />
        {backfill.error && !bf ? (
          <Failed what="回填状态" error={backfill.error} onRetry={backfill.reload} />
        ) : !bf ? (
          <Loading />
        ) : (
          <>
            <Readout
              label="剩余待回填"
              value={remainingTotal > 0 ? `${n(remainingTotal)} 篇` : '无剩余'}
            />
            {remaining.length > 0 && (
              <div className="pipeline-remaining">
                {remaining.map(([src, count]) => (
                  <div className="pipeline-remaining-row" key={src}>
                    <span>{src}</span>
                    <span>{n(count)} 篇</span>
                  </div>
                ))}
              </div>
            )}
            <div className="pipeline-actions">
              {bf.running ? (
                <button
                  type="button"
                  className="btn btn-sm"
                  onClick={onToggleBackfill}
                  disabled={backfillBusy}
                >
                  {backfillBusy ? '暂停中…' : '暂停回填'}
                </button>
              ) : (
                <button
                  type="button"
                  className="btn btn-sm btn-primary"
                  onClick={onToggleBackfill}
                  disabled={backfillBusy}
                >
                  {backfillBusy ? '提交中…' : remainingTotal > 0 ? '继续回填' : '开始回填'}
                </button>
              )}
            </div>
          </>
        )}
      </aside>
      </div>

      {/* The one irreversible action, isolated across the whole section and
          behind a second press. Never adjacent to a high-frequency button. */}
      <div className="pipeline-danger">
        <button
          type="button"
          className={`btn btn-sm btn-danger${purge.armed ? ' btn-armed' : ''}`}
          onClick={purge.press}
          onBlur={purge.disarm}
          disabled={curBusy !== null || !c.purgeable}
          title={c.purgeable ? '不可撤销，需要按两次' : '当前没有标记满 7 天的行'}
        >
          {curBusy === '物理删除'
            ? '删除中…'
            : purge.armed
              ? `再按一次：永久删除 ${n(c.purgeable)} 篇`
              : '物理删除（超过 7 天）'}
        </button>
        <p className="pipeline-hint" role={purge.armed ? 'status' : undefined}>
          {purge.armed
            ? '已武装：4 秒内再按一次才执行；按 Esc 或点别处取消。只删标记满 7 天的行。'
            : '不可撤销，只会删除标记满 7 天的行。'}
        </p>
      </div>
    </>
  )
}

/* ------------------------------------------------------------------ */
/* 运行台 — one rule on one line, parameters on demand                 */
/* ------------------------------------------------------------------ */

function RuleRow({
  rule,
  muted,
  scheduled,
  lastRun,
  healthLast,
  stageNext,
  intervalOverride,
  stageStale,
  onPatch,
  onRun,
}) {
  const [open, setOpen] = useState(false)
  const [saving, setSaving] = useState(false)
  const [running, setRunning] = useState(false)

  const params = RULE_PARAMS[rule.kind] || []
  const flags = RULE_FLAGS[rule.kind] || []
  const stage = STAGE_LABEL[rule.kind] || rule.kind
  const source = rule.source === '*' ? '全部来源' : rule.source
  const interval = intervalOverride || rule.interval_min
  // Daily rules fall out of the 120-task ledger window; the health read still
  // knows when the stage last fired, and "早于台账窗口" says where the fact
  // went instead of pretending it never ran.
  const lastAt = lastRun?.started_at || healthLast || null
  const next =
    stageNext && stageNext.getTime() > Date.now()
      ? stageNext
      : nextRunOf(lastAt, interval)
  // A late source-level row is not automatically a failure: another source's
  // run may have satisfied the stage. "已到点" is neutral; only the server's
  // stale verdict turns the cue red.
  const elapsed = lastAt != null ? Date.now() - new Date(lastAt).getTime() : null
  const due =
    lastRun?.status !== 'running' &&
    interval &&
    elapsed != null &&
    elapsed > interval * 60000
  const bad = lastRun && ((lastRun.failed || 0) > 0 || lastRun.status === 'error')

  const patch = async (p) => {
    setSaving(true)
    try {
      await onPatch(p)
    } finally {
      setSaving(false)
    }
  }
  const run = async () => {
    setRunning(true)
    try {
      await onRun()
    } finally {
      setRunning(false)
    }
  }
  // Running the cleanup rule is itself irreversible, so it gets the same
  // second press as the curation purge button.
  const armedRun = useArmedAction(run)
  const purgeRule = rule.kind === 'purge'

  return (
    <div
      className="pipeline-rule"
      data-open={open ? 'true' : undefined}
      data-muted={muted ? 'true' : undefined}
      data-off={rule.enabled ? undefined : 'true'}
    >
      <button
        type="button"
        className="pipeline-rule-summary"
        aria-expanded={open}
        onClick={() => setOpen((v) => !v)}
      >
        <span className="pipeline-rule-name">{rule.id}</span>
        <span className="pipeline-rule-meta">
          {stage} · {source}
        </span>
        <span className="pipeline-rule-interval">
          {rule.interval_min ? cadenceText(rule.interval_min) : '—'}
          {intervalOverride && intervalOverride !== rule.interval_min && (
            <span className="pipeline-rule-interval-sub">
              实际 {cadenceText(intervalOverride)}
            </span>
          )}
        </span>
        <span className="pipeline-rule-last" data-alert={bad ? 'true' : undefined}>
          {lastRun
            ? lastRun.status === 'running'
              ? '运行中'
              : `上次 ${relTime(lastRun.started_at)}`
            : lastAt
              ? `上次 ${relTime(lastAt)}`
              : '无记录'}
          {lastRun ? (
            <span className="pipeline-rule-last-sub">
              {bad
                ? taskFailure(lastRun) || `${n(lastRun.failed || 0)} 失败`
                : tagOf(lastRun) || runFact(lastRun)}
            </span>
          ) : lastAt ? (
            <span className="pipeline-rule-last-sub">早于台账窗口</span>
          ) : null}
        </span>
        <span
          className="pipeline-rule-next"
          data-state={due && stageStale ? 'alert' : undefined}
        >
          {lastRun?.status === 'running'
            ? '跑完再排'
            : next
              ? `下次 ${nextText(next)}`
              : due
                ? stageStale
                  ? '断流待跑'
                  : '已到点'
                : '—'}
        </span>
        <span className="pipeline-rule-state" data-off={rule.enabled ? undefined : 'true'}>
          {rule.enabled ? '启用' : '已停用'}
        </span>
        <span className="pipeline-rule-chev" aria-hidden="true">
          <Icon name={open ? 'down' : 'chevron'} size={12} />
        </span>
      </button>

      {open && (
        <div className="pipeline-rule-editor">
          <div className="pipeline-rule-fields">
            {params.map((f) => (
              <label className="field" key={f.key}>
                <span className="field-label">{f.label}</span>
                <input
                  className="input"
                  type="number"
                  key={`${f.key}-${rule[f.key]}`}
                  defaultValue={rule[f.key] ?? ''}
                  disabled={saving || muted}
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
                  className="input"
                  type="number"
                  key={`interval-${rule.interval_min}`}
                  defaultValue={rule.interval_min ?? ''}
                  disabled={saving || muted}
                  onBlur={(e) => {
                    const v = parseInt(e.target.value, 10)
                    if (!Number.isNaN(v) && v > 0 && v !== rule.interval_min)
                      patch({ interval_min: v })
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
                    disabled={saving || muted}
                    aria-label={f.label}
                    onChange={(e) => patch({ [f.key]: e.target.checked })}
                  />
                  <span className="switch-track" />
                </span>
              </label>
            ))}
            <label className="field">
              <span className="field-label">规则启用</span>
              <span className="switch">
                <input
                  type="checkbox"
                  checked={rule.enabled}
                  disabled={saving || muted}
                  aria-label={`${rule.id} 启用`}
                  onChange={(e) => patch({ enabled: e.target.checked })}
                />
                <span className="switch-track" />
              </span>
            </label>
          </div>
          <div className="pipeline-rule-actions">
            <button
              type="button"
              className={`btn btn-sm ${
                purgeRule ? (armedRun.armed ? 'btn-armed' : 'btn-danger') : 'btn-primary'
              }`}
              onClick={purgeRule ? armedRun.press : run}
              onBlur={purgeRule ? armedRun.disarm : undefined}
              disabled={running || saving || muted || !rule.enabled}
              title={
                purgeRule
                  ? '清理会物理删除超过宽限期的行，需要按两次'
                  : rule.enabled
                    ? '按这条规则现在的参数跑一次'
                    : '规则已停用，先启用'
              }
            >
              {running ? '提交中…' : purgeRule && armedRun.armed ? '再按一次：执行清理' : '跑一次'}
            </button>
            {muted && (
              <span className="pipeline-hint">总开关关闭时不能触发。</span>
            )}
          </div>
        </div>
      )}
    </div>
  )
}

/** Next beat computed from a real last-run instant and a promised interval. */
function nextRunOf(lastAt, interval) {
  if (!interval || !lastAt) return null
  const t = new Date(lastAt)
  if (Number.isNaN(t.getTime())) return null
  const next = new Date(t.getTime() + interval * 60000)
  return next.getTime() > Date.now() ? next : null
}

/* ------------------------------------------------------------------ */
/* 临时跑一次 — manual triggers, without touching the rules            */
/* ------------------------------------------------------------------ */

function OneOff({ sources, quotaExhausted, notify, onStarted }) {
  const [source, setSource] = useState(sources[0] || 'SAP-RSS')
  const [limit, setLimit] = useState(20)
  const [busy, setBusy] = useState(null)

  useEffect(() => {
    if (sources.length && !sources.includes(source)) setSource(sources[0])
  }, [sources, source])

  const send = async (label, url, init) => {
    setBusy(label)
    try {
      const data = await apiFetch(url, init)
      notify('ok', describe(label, data))
      onStarted?.(data?.task_id)
    } catch (e) {
      const d = e?.detail
      if (d && typeof d === 'object' && d.quota_exhausted) {
        notify(
          'alert',
          `${label}触发失败：额度耗尽（${QUOTA_KIND[d.kind] || d.kind || '未知'}），预计 ${full(d.reset_at)} 恢复。`,
        )
      } else {
        notify('alert', `${label}触发失败：${e.message || e}`)
      }
    } finally {
      setBusy(null)
    }
  }

  const post = (label, url, body) => send(label, url, jsonInit(body))
  const postQuery = (label, url, params) => {
    const qs = new URLSearchParams()
    Object.entries(params).forEach(([k, v]) => {
      if (v != null && v !== '') qs.set(k, String(v))
    })
    return send(label, `${url}?${qs}`, { method: 'POST' })
  }

  return (
    <div className="pipeline-oneoff">
      <label className="field">
        <span className="field-label">来源</span>
        <select
          className="select"
          value={source}
          disabled={sources.length === 0}
          onChange={(e) => setSource(e.target.value)}
        >
          {sources.map((s) => (
            <option key={s}>{s}</option>
          ))}
        </select>
      </label>
      <label className="field">
        <span className="field-label">条数</span>
        <input
          className="input pipeline-oneoff-limit"
          type="number"
          min="1"
          value={limit}
          onChange={(e) => setLimit(parseInt(e.target.value, 10) || 1)}
        />
      </label>
      <div className="pipeline-oneoff-actions">
        <button
          type="button"
          className="btn btn-sm btn-quiet"
          disabled={busy !== null || sources.length === 0}
          onClick={() =>
            post('抓取', '/api/fetch', { source, limit_per_feed: limit, days_lookback: 30 })
          }
        >
          {busy === '抓取' ? '抓取中…' : '抓取'}
        </button>
        <button
          type="button"
          className="btn btn-sm"
          disabled={busy !== null || quotaExhausted || sources.length === 0}
          onClick={() => post('分类', '/api/classify', { source, limit, only_unclassified: true })}
        >
          {busy === '分类' ? '提交中…' : '分类'}
        </button>
        <button
          type="button"
          className="btn btn-sm btn-quiet"
          disabled={busy !== null || sources.length === 0}
          onClick={() => postQuery('评分', '/api/attention', { source, limit })}
        >
          {busy === '评分' ? '计算中…' : '评分'}
        </button>
        <button
          type="button"
          className="btn btn-sm btn-quiet"
          disabled={busy !== null || sources.length === 0}
          onClick={() => postQuery('聚类', '/api/cluster', { source, limit })}
        >
          {busy === '聚类' ? '聚类中…' : '聚类'}
        </button>
      </div>
      {quotaExhausted && (
        <p className="pipeline-hint pipeline-oneoff-note">
          额度耗尽期间「分类」被禁用；抓取、评分与聚类不调用 LLM，仍然可用。
        </p>
      )}
    </div>
  )
}

/* ------------------------------------------------------------------ */
/* 台账 — the run log                                                  */
/* ------------------------------------------------------------------ */

function Ledger({ rows, openTask, setOpenTask, notify, onRetried }) {
  return (
    <table className="table pipeline-ledger">
      <thead>
        <tr>
          <th>任务</th>
          <th>状态</th>
          <th>阶段 · 来源</th>
          <th>进度 / 产出</th>
          <th>失败</th>
          <th>开始</th>
          <th>用时</th>
        </tr>
      </thead>
      <tbody>
        {rows.map((t) => {
          const open = openTask === t.id
          const failure = taskFailure(t)
          return (
            <Fragment key={t.id}>
              <tr id={`pipeline-task-${t.id}`} data-open={open ? 'true' : undefined}>
                <td data-label="任务">
                  <button
                    type="button"
                    className="pipeline-task-id"
                    aria-expanded={open}
                    onClick={() => setOpenTask(open ? null : t.id)}
                  >
                    #{t.id}
                    <Icon name={open ? 'down' : 'chevron'} size={11} />
                  </button>
                </td>
                <td data-label="状态">
                  <span className="pipeline-cell">
                    <span className="pipeline-status" data-state={t.status}>
                      {statusLabel(t.status)}
                    </span>
                    {tagOf(t) && <span className="pipeline-tag">{tagOf(t)}</span>}
                  </span>
                </td>
                <td data-label="阶段 · 来源">
                  <span className="pipeline-cell">
                    {STAGE_LABEL[t.kind] || t.kind} · {t.source}
                    <span className="pipeline-ledger-sub">
                      {t.workflow_name || `触发 ${t.extra?.trigger || '未知'}`}
                    </span>
                  </span>
                </td>
                <td data-label="进度 / 产出" className="pipeline-ledger-num">
                  <span className="pipeline-cell">{progressText(t)}</span>
                </td>
                <td data-label="失败">
                  <span className="pipeline-cell">
                    {t.status === 'error' || (t.failed || 0) > 0 ? (
                      <span className="pipeline-fail">{failure || '任务失败'}</span>
                    ) : (
                      <span className="pipeline-quiet-word">—</span>
                    )}
                  </span>
                </td>
                <td data-label="开始" className="pipeline-ledger-num">
                  <span className="pipeline-cell">{stamp(t.started_at)}</span>
                </td>
                <td data-label="用时" className="pipeline-ledger-num">
                  <span className="pipeline-cell">{durationOf(t)}</span>
                </td>
              </tr>
              {open && (
                <tr className="pipeline-detail-row">
                  <td colSpan={7}>
                    <TaskDetail
                      taskId={t.id}
                      notify={notify}
                      onRetried={onRetried}
                      onClose={() => setOpenTask(null)}
                    />
                  </td>
                </tr>
              )}
            </Fragment>
          )
        })}
      </tbody>
    </table>
  )
}

/* ------------------------------------------------------------------ */
/* One task, item by item, plus the attempts ledger                    */
/* ------------------------------------------------------------------ */

function TaskDetail({ taskId, notify, onRetried, onClose }) {
  const [data, setData] = useState(null)
  const [error, setError] = useState(null)
  const [tick, setTick] = useState(0)
  const [onlyFailures, setOnlyFailures] = useState(false)

  useEffect(() => {
    let alive = true
    setData(null)
    setError(null)
    fetch(`/api/tasks/${taskId}`)
      .then((r) => (r.ok ? r.json() : Promise.reject(new Error(`HTTP ${r.status}`))))
      .then((d) => {
        if (alive) setData(d)
      })
      .catch((e) => {
        if (alive) setError(e.message || String(e))
      })
    return () => {
      alive = false
    }
  }, [taskId, tick])

  // A running task keeps its detail view live without an SSE dependency.
  const running = data?.task?.status === 'running'
  useEffect(() => {
    if (!running) return undefined
    const t = setInterval(() => setTick((v) => v + 1), 8000)
    return () => clearInterval(t)
  }, [running])

  const task = data?.task
  const attempts = data?.attempts || []
  const allItems = data?.items || []
  const items = allItems.filter((it) => !onlyFailures || it.status !== 'ok')

  return (
    <div className="pipeline-task-detail">
      <div className="pipeline-detail-head">
        <span className="pipeline-detail-title">#{taskId}</span>
        {task && (
          <span className="pipeline-detail-facts">
            {STAGE_LABEL[task.kind] || task.kind} · {task.source} · {statusLabel(task.status)} ·{' '}
            {task.total > 0
              ? `${n(task.processed || 0)} / ${n(task.total)}`
              : tagOf(task) || runFact(task)}
            {task.failed > 0 ? ` · 失败 ${n(task.failed)}` : ''}
          </span>
        )}
        <span className="pipeline-detail-actions">
          {task && (task.status === 'error' || (task.failed || 0) > 0) && (
            <RetryAction task={task} notify={notify} onDone={onRetried} />
          )}
          {allItems.length > 0 && (
            <button
              type="button"
              className="btn btn-sm btn-quiet"
              onClick={() => setOnlyFailures((v) => !v)}
            >
              {onlyFailures ? '看全部条目' : '只看失败'}
            </button>
          )}
          <button
            type="button"
            className="btn btn-sm btn-quiet"
            onClick={() => setTick((v) => v + 1)}
          >
            刷新
          </button>
          <button type="button" className="btn btn-sm btn-quiet" onClick={onClose}>
            收起
          </button>
        </span>
      </div>

      {error ? (
        <Failed what={`#${taskId} 的任务记录`} error={error} onRetry={() => setTick((v) => v + 1)} />
      ) : !data ? (
        <Loading>{`正在读取 #${taskId} 的条目…`}</Loading>
      ) : (
        <>
          {task?.error && <p className="pipeline-detail-error">{String(task.error)}</p>}

          {attempts.length > 1 && (
            <div className="pipeline-attempts">
              <div className="pipeline-detail-micro">尝试台账 · {n(attempts.length)} 次</div>
              {attempts.map((a) => (
                <div className="pipeline-attempt" key={a.id}>
                  <span className="pipeline-attempt-no">第 {a.attempt_no} 次</span>
                  <span
                    className="pipeline-attempt-state"
                    data-state={a.status === 'error' ? 'error' : undefined}
                  >
                    {statusLabel(a.status)}
                  </span>
                  <span className="pipeline-attempt-time">
                    {full(a.started_at)} → {a.finished_at ? full(a.finished_at) : '进行中'}
                  </span>
                  {a.error && (
                    <span className="pipeline-attempt-error">{String(a.error).slice(0, 220)}</span>
                  )}
                </div>
              ))}
            </div>
          )}

          {items.length > 0 ? (
            <div className="pipeline-items">
              <div className="pipeline-detail-micro">
                条目 · {n(items.length)}
                {onlyFailures ? `（只看失败 / 共 ${n(allItems.length)}）` : ''}
              </div>
              {items.slice(0, 60).map((it, i) => (
                <div className="pipeline-item" key={it.id ?? i}>
                  <span className="pipeline-item-cue">{String(i + 1).padStart(2, '0')}</span>
                  <span className="pipeline-item-main">
                    <span className="pipeline-item-title">{it.title || '（无标题）'}</span>
                    <span className="pipeline-item-meta">
                      {it.category || '未分类'} · 关注 {scoreText(it.score_attention)} · 推荐{' '}
                      {scoreText(it.score_rec)}
                      {it.error && (
                        <span className="pipeline-item-error"> · {String(it.error).slice(0, 160)}</span>
                      )}
                    </span>
                  </span>
                  <span
                    className="pipeline-item-state"
                    data-state={
                      it.status === 'error' ? 'error' : it.status === 'ok' ? 'ok' : undefined
                    }
                  >
                    {it.status === 'ok' ? '完成' : it.status === 'error' ? '失败' : '等待'}
                  </span>
                </div>
              ))}
              {items.length > 60 && (
                <p className="pipeline-hint">共 {n(items.length)} 条，只列前 60 条。</p>
              )}
            </div>
          ) : (
            <p className="pipeline-empty-line">
              {allItems.length === 0
                ? '这次运行没有逐条明细（产出见上方进度）。'
                : onlyFailures
                  ? '这一批没有失败条目。'
                  : '还没有处理到第一条。'}
            </p>
          )}
        </>
      )}
    </div>
  )
}

/* ------------------------------------------------------------------ */
/* 失败信箱 — retry is itself a double press when the target deletes    */
/* ------------------------------------------------------------------ */

function RetryAction({ task, notify, onDone }) {
  const [busy, setBusy] = useState(false)

  const run = async () => {
    setBusy(true)
    try {
      const data = await apiFetch(`/api/tasks/${task.id}/retry`, { method: 'POST' })
      if (data?.task_id) {
        notify('ok', data.message || `已重试任务 #${task.id}，新任务 #${data.task_id}。`)
      } else {
        notify('ok', data?.message || `没有可重试的条目：任务 #${task.id} 已在后续运行里处理完。`)
      }
      onDone?.()
    } catch (e) {
      notify('alert', `重试 #${task.id} 失败：${e.message}`)
    } finally {
      setBusy(false)
    }
  }

  const armedAction = useArmedAction(run)
  const isPurge = task.kind === 'purge'
  const onClick = isPurge ? armedAction.press : run

  return (
    <button
      type="button"
      className={`btn btn-sm ${isPurge && armedAction.armed ? 'btn-armed' : 'btn-quiet'}`}
      onClick={onClick}
      onBlur={isPurge ? armedAction.disarm : undefined}
      disabled={busy}
      title={
        isPurge ? '重试清理会再次物理删除，需要按两次' : '按这个任务自己的来源与失败条目重跑'
      }
    >
      {busy ? '重试中…' : isPurge && armedAction.armed ? '再按一次' : '重试'}
    </button>
  )
}
