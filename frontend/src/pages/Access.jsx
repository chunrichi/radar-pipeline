import { useEffect, useRef, useState } from 'react'
import { Empty, Failed, Loading, PageHead, Section, useApi, useCopy } from '../ui'

/**
 * 对外信号 — the station's outgoing signal.
 *
 * Everything an AI client needs to pick the radar up, on one sheet: the
 * transmitter (HTTP endpoint), the two ways of listening (HTTP / stdio), the
 * twelve things it can ask for, and the boundary it must not cross. The only
 * editable value is the endpoint — everything else (tool list, paths, protocol)
 * comes from `GET /api/mcp`, so the page cannot drift from the server.
 *
 * Same world as the rest of the station: paper, ink, hairlines, mono for every
 * command and URI. Copy is the only action; it reports success and failure, and
 * never pretends to have copied what it did not.
 */

const STORE_KEY = 'radar.mcp.endpoint'
const API_PORT = '9090'

/** The page may be opened from 8080/8181 (frontend) or a phone; the API is on 9090. */
function defaultEndpoint() {
  if (typeof window === 'undefined') return 'http://127.0.0.1:9090/mcp'
  const { protocol, hostname } = window.location
  return `${protocol}//${hostname}:${API_PORT}/mcp`
}

function storedEndpoint() {
  try {
    return localStorage.getItem(STORE_KEY)
  } catch {
    return null
  }
}

/* ------------------------------------------------------------------ */
/* copy feedback                                                      */
/* ------------------------------------------------------------------ */

/**
 * One feedback state for the whole sheet: which key was copied, and — because
 * a failed copy must say so — which key failed. Success clears quickly; a
 * failure stays long enough to read the "select it yourself" remedy.
 */
function useCopyFeedback() {
  const { copied, copy } = useCopy()
  const [failed, setFailed] = useState('')
  const [announce, setAnnounce] = useState('')
  const timer = useRef(null)
  useEffect(() => () => clearTimeout(timer.current), [])

  const run = async (id, text, context) => {
    const ok = await copy(text, id)
    clearTimeout(timer.current)
    if (ok) {
      setFailed('')
      setAnnounce(`${context || '内容'}已复制到剪贴板`)
    } else {
      setFailed(id)
      setAnnounce(`${context || '内容'}复制失败，请手动选择文本`)
      timer.current = setTimeout(() => {
        setFailed('')
        setAnnounce('')
      }, 4600)
    }
  }

  return { copied, failed, announce, run }
}

/**
 * One copyable value. The visible label stays short; `context` is the
 * accessible name and the announcement, because "复制 JSON" appears four
 * times on this page and an unnamed button is no name at all.
 */
function CopyButton({ id, text, label = '复制', context, feedback, className = '' }) {
  const isCopied = feedback.copied === id
  const isFailed = feedback.failed === id
  const name = context || label
  return (
    <button
      type="button"
      className={`btn btn-quiet btn-sm access-copy ${className}`}
      data-copied={isCopied || undefined}
      data-failed={isFailed || undefined}
      aria-label={
        isCopied ? `${name}已复制` : isFailed ? `${name}复制失败，请手动选择文本` : name
      }
      onClick={() => feedback.run(id, text, name)}
    >
      {isCopied ? '已复制' : isFailed ? '复制失败 · 手动选择' : label}
    </button>
  )
}

/** A code plate: what it is, one copy action, and the bytes. */
function Code({ id, text, note, copyLabel = '复制', context, feedback }) {
  return (
    <div className="access-plate">
      <div className="access-plate-head">
        <span className="access-plate-note">{note}</span>
        <CopyButton
          id={id}
          text={text}
          label={copyLabel}
          context={context}
          feedback={feedback}
        />
      </div>
      <pre className="access-code" tabIndex={0} aria-label={context || '可复制的配置'}>
        {text}
      </pre>
    </div>
  )
}

/** One label + value row with its own copy action (endpoint, tunnel, paths). */
function KeyRow({ label, code, copyId, text, copyLabel = '复制', context, feedback, note }) {
  return (
    <div className="access-kv">
      <span className="access-kv-label">{label}</span>
      {code != null ? <code className="access-kv-code">{code}</code> : null}
      {note ? <span className="access-kv-note">{note}</span> : null}
      {text != null && (
        <CopyButton
          id={copyId}
          text={text}
          label={copyLabel}
          context={context}
          feedback={feedback}
        />
      )}
    </div>
  )
}

/* ------------------------------------------------------------------ */
/* the signal path                                                    */
/* ------------------------------------------------------------------ */

/**
 * The sheet's masthead figure: source, outlet, listener, on one hairline.
 * The connector turns 2px signal red while HTTP is mounted — the only colour
 * on the page, and it means exactly one thing.
 */
function SignalBus({ info, enabled, readCount, writeCount, allowActions }) {
  const protocol = info.protocol || {}
  return (
    <div className="access-bus" role="group" aria-label="信号路径">
      <div className="access-node">
        <span className="access-node-kicker">源 · Source</span>
        <span className="access-node-name display">Radar</span>
        <span className="access-node-meta">
          {info.server?.name || 'radar-mcp'} v{info.server?.version || '—'}
        </span>
      </div>

      <span className="access-link" data-state={enabled ? 'live' : 'off'} aria-hidden="true">
        <span className="access-link-note">{enabled ? 'Streamable HTTP' : 'HTTP 未挂载'}</span>
      </span>

      <div className="access-node" data-live={enabled || undefined}>
        <span className="access-node-kicker">出口 · Outlet</span>
        <span className="access-node-name display">/MCP</span>
        <span className="access-node-meta">{enabled ? 'HTTP 已挂载' : '仅 stdio'}</span>
      </div>

      <span className="access-link" aria-hidden="true">
        <span className="access-link-note">{enabled ? 'SSH 隧道 · WireGuard' : '本地进程'}</span>
      </span>

      <div className="access-node">
        <span className="access-node-kicker">收听 · Listener</span>
        <span className="access-node-name display">AI Client</span>
        <span className="access-node-meta">
          {readCount} 只读 · {writeCount} 写{allowActions ? '（已开启）' : '（默认关闭）'}
        </span>
      </div>

      <span className="access-bus-flag">
        <span className="access-bus-flag-label">协议</span>
        <span className="access-bus-flag-value num">{protocol.latest || '—'}</span>
      </span>
    </div>
  )
}

/* ------------------------------------------------------------------ */
/* the sheet                                                          */
/* ------------------------------------------------------------------ */

const SECURITY_NOTES = [
  {
    title: '没有鉴权。',
    text: '/mcp 与 /api 一样没有登录：只绑 loopback，或经 SSH 隧道 / WireGuard 访问，不要把 9090 直接暴露到公网。',
  },
  {
    title: '写操作默认关闭。',
    text: '抓取、分类、按规则触发都不在默认工具里；分类会消耗 LLM 额度，确认要用才设 MCP_ALLOW_ACTIONS=1。',
  },
  {
    title: 'stdio 不是远程传输。',
    text: '它是客户端在本地拉起的进程，必须能读到 backend/.env 与依赖；远程场景请用 HTTP 端点。',
  },
]

export default function Access() {
  const { data, error, loading, reload } = useApi('/api/mcp')
  const [endpoint, setEndpoint] = useState(() => storedEndpoint() || defaultEndpoint())
  const feedback = useCopyFeedback()

  useEffect(() => {
    try {
      localStorage.setItem(STORE_KEY, endpoint)
    } catch {
      /* private mode: the page still works for this session */
    }
  }, [endpoint])

  if (error && !data) {
    return (
      <div className="wrap access-page">
        <PageHead title="对外信号" meta="SIGNAL OUT · MCP · 接入" />
        <Failed what="MCP 状态" error={error} onRetry={reload} />
      </div>
    )
  }
  if (!data) {
    return (
      <div className="wrap access-page">
        <PageHead title="对外信号" meta="SIGNAL OUT · MCP · 接入" />
        <Loading>正在读取对外信号…</Loading>
      </div>
    )
  }

  const info = data || {}
  if (info.available === false) {
    return (
      <div className="wrap access-page">
        <PageHead title="对外信号" meta="SIGNAL OUT · MCP · 接入" />
        <Empty hint="部署时确认 backend/radar/mcp/ 已同步；本地可运行 python -m radar.mcp 验证。">
          服务端没有可用的 MCP 子包（{info.error || '未知原因'}）。
        </Empty>
      </div>
    )
  }

  const tools = info.tools || []
  const stats = info.stats || {}
  const stdio = info.stdio || {}
  const protocol = info.protocol || {}
  const allowActions = info.allow_actions === true
  const enabled = info.enabled === true
  const readTools = tools.filter((t) => !t.requires_actions)
  const writeTools = tools.filter((t) => t.requires_actions)
  const isLocal = ['localhost', '127.0.0.1', '::1'].includes(
    typeof window === 'undefined' ? '' : window.location.hostname,
  )

  // The input may be edited while empty; every config and copy uses the
  // effective value, so an empty field can never produce a broken URL.
  const effectiveEndpoint = endpoint.trim() || defaultEndpoint()

  // An absolute PYTHONPATH: not every client honours a cwd field.
  const python = stdio.python || 'python'
  const cwd = stdio.cwd || ''
  const vendor = stdio.vendor === true
  const pythonpath = vendor ? `${cwd}:${cwd}/_vendor` : cwd
  const stdioJson = JSON.stringify(
    {
      mcpServers: {
        radar: {
          command: python,
          args: ['-m', 'radar.mcp'],
          env: { PYTHONPATH: pythonpath },
        },
      },
    },
    null,
    2,
  )
  const stdioShell =
    stdio.command || `cd ${cwd} && PYTHONPATH=${stdio.pythonpath || '.'} ${python} -m radar.mcp`
  const httpJson = JSON.stringify(
    { mcpServers: { radar: { type: 'http', url: effectiveEndpoint } } },
    null,
    2,
  )
  const httpCommand = `claude mcp add --transport http radar ${effectiveEndpoint}`
  const curl = [
    `curl -sS -X POST ${effectiveEndpoint} \\`,
    `  -H 'Content-Type: application/json' \\`,
    `  -d '{"jsonrpc":"2.0","id":1,"method":"tools/list"}'`,
  ].join('\n')
  const tunnel = 'ssh -f -N -L 9090:127.0.0.1:9090 aliyun'
  const toolNames = tools.map((t) => t.name).join('\n')
  const resourceCount =
    (stats.resources || 0) + (stats.resource_templates || 0) + (stats.prompts || 0)

  const allowActionsNote = allowActions
    ? {
        title: '写操作当前已开启。',
        text: '抓取、分类、按规则触发都已出现在 tools/list 里；分类会消耗 LLM 额度，用完记得把 MCP_ALLOW_ACTIONS 关回 0。',
      }
    : SECURITY_NOTES[1]
  const securityNotes = [SECURITY_NOTES[0], allowActionsNote, SECURITY_NOTES[2]]
  const securityCopy = securityNotes.map((n, i) => `${i + 1}. ${n.title}${n.text}`).join('\n')

  const facts = [
    { label: '状态', value: !enabled ? '仅 stdio' : 'HTTP 已挂载' },
    { label: '工具', value: `${stats.tools ?? tools.length} 个` },
    { label: '写操作', value: allowActions ? '已开启' : '默认关闭' },
    { label: '协议', value: protocol.latest || '—' },
  ]

  return (
    <div className="wrap access-page">
      <PageHead
        title="对外信号"
        meta="SIGNAL OUT · MCP · 接入"
        lede={
          enabled
            ? '电台的对外信号：把文章、早报与运行状态打包成一组 MCP 工具，从 HTTP 端点播发给 AI 客户端。下面每一条都可以原样拿走。'
            : '电台的对外信号：服务端目前只开 stdio，客户端拉起本地进程收听。下面每一条都可以原样拿走。'
        }
        facts={facts}
      />

      <SignalBus
        info={info}
        enabled={enabled}
        readCount={readTools.length}
        writeCount={writeTools.length}
        allowActions={allowActions}
      />

      <p className="sr-only access-announce" role="status" aria-live="polite">
        {feedback.announce}
      </p>

      {/* 01 ── the outlet */}
      <Section
        title={
          <>
            <span className="access-no">01</span>端点
            <span className="access-en">Endpoint</span>
          </>
        }
        count={enabled ? 'Streamable HTTP' : 'MCP_HTTP=0 · 未挂载'}
        tools={<span className="access-tool">信号出口</span>}
      >
        <div className="access-entry">
          <div className="access-entry-side">
            <div className="access-side-block">
              <span className="access-side-label">协议</span>
              <span className="access-side-value num">{protocol.latest || '—'}</span>
              <span className="access-side-note">
                兼容 {(protocol.versions || []).join(' · ') || '—'}
              </span>
            </div>
            <div className="access-side-block">
              <span className="access-side-label">MCP 路径</span>
              <span className="access-side-value access-side-value-mono num">
                {info.http_path || '/mcp'}
              </span>
            </div>
            <p className="access-side-copy">
              {enabled
                ? '端点是一个普通的 HTTP JSON-RPC 入口：客户端能访问到它，就能用。服务和数据集都不经过第三方。'
                : 'HTTP 端点没有挂载；stdio 客户端不受影响，配置见下一节。'}
            </p>
          </div>

          <div className="access-entry-main">
            {enabled ? (
              <>
                <div className="access-field">
                  <label className="access-label" htmlFor="mcp-endpoint">
                    HTTP 端点
                  </label>
                  <div className="access-field-row">
                    <input
                      id="mcp-endpoint"
                      className="input access-endpoint-input"
                      value={endpoint}
                      onChange={(e) => setEndpoint(e.target.value)}
                      spellCheck={false}
                      autoComplete="off"
                      aria-describedby="access-endpoint-hint"
                    />
                    <CopyButton
                      id="endpoint"
                      text={effectiveEndpoint}
                      label="复制地址"
                      context="MCP HTTP 端点"
                      feedback={feedback}
                    />
                  </div>
                  <p className="access-hint" id="access-endpoint-hint">
                    {isLocal
                      ? '这个地址是给客户端的：能访问到后端的客户端都能用。后端不在本机时，需要在 9090 上建一条 SSH 隧道（见下）。'
                      : '这个地址是给客户端的：手机经 WireGuard 时用当前地址即可，能访问到后端的客户端都能用。'}
                  </p>
                </div>

                {isLocal && (
                  <div className="access-block access-tunnel">
                    <KeyRow
                      label="本机隧道"
                      code={tunnel}
                      copyId="tunnel"
                      text={tunnel}
                      copyLabel="复制命令"
                      context="SSH 隧道命令"
                      feedback={feedback}
                    />
                    <p className="access-hint">
                      本机已经能访问 9090 时可跳过这条命令；<code>aliyun</code>{' '}
                      是本项目的服务器别名，按你的 SSH 配置替换。
                    </p>
                  </div>
                )}

                <div className="access-block">
                  <Code
                    id="curl"
                    text={curl}
                    note="验证端点 · 在能访问端点的那台机器上执行；返回的 tools 数组即已挂载的工具。"
                    copyLabel="复制 curl"
                    context="curl 验证命令"
                    feedback={feedback}
                  />
                </div>
              </>
            ) : (
              <Empty hint="在 backend/.env 里设 MCP_HTTP=1 并重启 radar-api 即可启用；stdio 客户端不受影响。">
                服务端只提供 stdio，没有挂载 HTTP 端点（MCP_HTTP=0）。
              </Empty>
            )}
          </div>
        </div>
      </Section>

      {/* 02 ── the two ways of listening */}
      <Section
        title={
          <>
            <span className="access-no">02</span>客户端配置
            <span className="access-en">Clients</span>
          </>
        }
        count={enabled ? '2 种传输' : 'stdio'}
        tools={<span className="access-tool">取一份即可</span>}
      >
        <div className="access-entry">
          <div className="access-entry-side">
            <div className="access-side-block">
              <span className="access-side-label">传输</span>
              <span className="access-side-value num">{enabled ? 2 : 1}</span>
              <span className="access-side-note">
                {enabled
                  ? 'HTTP（远程）或 stdio（同机），取一份即可。'
                  : 'HTTP 未挂载，这里只有 stdio。'}
              </span>
            </div>
            <div className="access-side-block">
              <span className="access-side-label">配置要点</span>
              <span className="access-side-note">
                两端都是 mcpServers.radar；HTTP 填端点 url，stdio 填解释器、-m radar.mcp 与绝对的
                PYTHONPATH。
              </span>
            </div>
            <p className="access-side-copy">
              HTTP 适合 Mac 经隧道或手机经 WireGuard；stdio 由客户端拉起本机进程，直连雷达的数据库与
              .env，只在能读到 backend/.env 的机器上成立。
            </p>
          </div>

          <div className="access-entry-main">
            {!enabled && (
              <p className="access-hint">
                HTTP 端点未挂载（MCP_HTTP=0），这里只给出 stdio 配置；需要 HTTP
                时在 backend/.env 打开后重启 radar-api。
              </p>
            )}

            {enabled && (
              <div className="access-block">
                <div className="access-block-head">
                  <h3 className="access-subhead">HTTP（远程）</h3>
                  <span className="access-block-why">通用 mcpServers JSON · 复制即用</span>
                </div>
                <Code
                  id="http-json"
                  text={httpJson}
                  note="支持远程 MCP 的客户端（如 Claude Code / Cursor）通用 JSON。"
                  copyLabel="复制 JSON"
                  context="HTTP 客户端配置 JSON"
                  feedback={feedback}
                />
                <KeyRow
                  label="Claude Code"
                  code={httpCommand}
                  copyId="http-cmd"
                  text={httpCommand}
                  copyLabel="复制命令"
                  context="Claude Code 注册命令"
                  feedback={feedback}
                />
              </div>
            )}

            <div className="access-block">
              <div className="access-block-head">
                <h3 className="access-subhead">stdio（与后端同机）</h3>
                <span className="access-block-why">客户端拉起本地进程</span>
              </div>
              <Code
                id="stdio-json"
                text={stdioJson}
                note="Claude Desktop / Claude Code 的 mcpServers 配置；PYTHONPATH 已写成绝对路径，不依赖 cwd。"
                copyLabel="复制 JSON"
                context="stdio 客户端配置 JSON"
                feedback={feedback}
              />
              <KeyRow
                label="解释器"
                code={python}
                copyId="py"
                text={python}
                copyLabel="复制路径"
                context="解释器路径"
                feedback={feedback}
              />
              <KeyRow
                label="目录"
                code={cwd || '—'}
                copyId="cwd"
                text={cwd || null}
                copyLabel="复制路径"
                context="后端目录路径"
                feedback={feedback}
              />
              <div className="access-kv">
                <span className="access-kv-label">依赖</span>
                <span className="access-kv-note">
                  {vendor
                    ? '_vendor/ 已存在：命令里的 PYTHONPATH 需要带上它。'
                    : '没有 _vendor/：按项目自身的 Python 环境运行即可。'}
                </span>
              </div>
              <KeyRow
                label="一行命令"
                code={stdioShell}
                copyId="stdio-shell"
                text={stdioShell}
                copyLabel="复制命令"
                context="stdio 一行命令"
                feedback={feedback}
              />
            </div>
          </div>
        </div>
      </Section>

      {/* 03 ── what can be asked for */}
      <Section
        title={
          <>
            <span className="access-no">03</span>工具
            <span className="access-en">Tools</span>
          </>
        }
        count={
          allowActions
            ? `${tools.length} 个`
            : `${readTools.length} 可用 / ${writeTools.length} 未启用`
        }
        tools={<span className="access-tool">tools/list</span>}
      >
        <div className="access-entry">
          <div className="access-entry-side">
            <div className="access-side-block">
              <span className="access-side-label">只读</span>
              <span className="access-side-value num">{readTools.length}</span>
              <span className="access-side-note">始终出现在 tools/list 里。</span>
            </div>
            <div className="access-side-block">
              <span className="access-side-label">写操作</span>
              <span className="access-side-value num" data-alert={allowActions || undefined}>
                {writeTools.length}
              </span>
              <span className="access-side-note">
                {allowActions
                  ? '已开启（MCP_ALLOW_ACTIONS=1）。'
                  : '默认关闭，MCP_ALLOW_ACTIONS=1 后才会出现。'}
              </span>
            </div>
            <p className="access-side-copy">
              {readTools.length} 个只读工具始终可用；
              {allowActions
                ? ` ${writeTools.length} 个写操作工具已开启，分类会消耗 LLM 额度。`
                : ` ${writeTools.length} 个写操作工具默认关闭。`}
            </p>
            <div className="access-side-block">
              <span className="access-side-label">命名</span>
              <span className="access-side-note">
                工具名以服务端 tools/list 返回为准；复制按钮给出的是这 {tools.length} 个名字，每行一个。
              </span>
            </div>
            <CopyButton
              id="tool-names"
              text={toolNames}
              label={`复制 ${tools.length} 个工具名`}
              context={`${tools.length} 个工具名`}
              feedback={feedback}
              className="access-side-action"
            />
          </div>

          <div className="access-entry-main">
            <div className="access-table-scroll">
              <table className="table access-tools">
                <thead>
                  <tr>
                    <th>工具</th>
                    <th>类型</th>
                    <th>说明</th>
                  </tr>
                </thead>
                <tbody>
                  {tools.map((t, i) => (
                    <tr key={t.name}>
                      <td data-label="工具">
                        <span className="access-tool-cell">
                          <span className="access-cue">{String(i + 1).padStart(2, '0')}</span>
                          <span className="access-tool-name">{t.name}</span>
                          {t.title && <span className="access-tool-title">{t.title}</span>}
                        </span>
                      </td>
                      <td data-label="类型">
                        {t.read_only ? (
                          <span className="tag">只读</span>
                        ) : t.available ? (
                          <span className="tag tag-hot">写</span>
                        ) : (
                          <span className="tag">写 · 未启用</span>
                        )}
                      </td>
                      <td data-label="说明" className="access-tool-desc">
                        {t.description}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          </div>
        </div>
      </Section>

      {/* 04 ── resources and prompts */}
      <Section
        title={
          <>
            <span className="access-no">04</span>资源与提示词
            <span className="access-en">Resources</span>
          </>
        }
        count={`${resourceCount} 个`}
        tools={<span className="access-tool">只读挂载</span>}
      >
        <div className="access-entry">
          <div className="access-entry-side">
            <div className="access-side-block">
              <span className="access-side-label">固定资源</span>
              <span className="access-side-value num">{stats.resources ?? 0}</span>
            </div>
            <div className="access-side-block">
              <span className="access-side-label">资源模板</span>
              <span className="access-side-value num">{stats.resource_templates ?? 0}</span>
            </div>
            <div className="access-side-block">
              <span className="access-side-label">提示词</span>
              <span className="access-side-value num">{stats.prompts ?? 0}</span>
            </div>
            <div className="access-side-block">
              <span className="access-side-label">返回格式</span>
              <span className="access-side-note">
                {[
                  ...new Set(
                    [...(info.resources || []), ...(info.resource_templates || [])]
                      .map((r) => r.mime_type)
                      .filter(Boolean),
                  ),
                ].join(' · ') || '—'}
              </span>
            </div>
            <p className="access-side-copy">
              资源按 URI 读取，模板按 id / 日期取；提示词是客户端可以直接调用的预设问法，都只读。
            </p>
          </div>

          <div className="access-entry-main">
            <div className="access-group">
              <h3 className="access-subhead">固定资源</h3>
              {(info.resources || []).length === 0 && (
                <p className="access-hint">服务端没有挂载固定资源。</p>
              )}
              {(info.resources || []).map((r) => (
                <div className="access-res" key={r.uri}>
                  <span className="access-res-main">
                    <span className="access-res-name">{r.uri}</span>
                    <span className="access-res-desc">{r.description}</span>
                  </span>
                  <CopyButton
                    id={`res-${r.uri}`}
                    text={r.uri}
                    label="复制 URI"
                    context={`资源 URI（${r.name}）`}
                    feedback={feedback}
                  />
                </div>
              ))}
            </div>

            <div className="access-group">
              <h3 className="access-subhead">资源模板</h3>
              {(info.resource_templates || []).length === 0 && (
                <p className="access-hint">服务端没有挂载资源模板。</p>
              )}
              {(info.resource_templates || []).map((r) => (
                <div className="access-res" key={r.uri_template}>
                  <span className="access-res-main">
                    <span className="access-res-name">{r.uri_template}</span>
                    <span className="access-res-desc">{r.description}</span>
                  </span>
                  <CopyButton
                    id={`tpl-${r.uri_template}`}
                    text={r.uri_template}
                    label="复制模板"
                    context={`资源模板（${r.name}）`}
                    feedback={feedback}
                  />
                </div>
              ))}
            </div>

            <div className="access-group">
              <h3 className="access-subhead">提示词</h3>
              {(info.prompts || []).length === 0 && (
                <p className="access-hint">服务端没有挂载提示词。</p>
              )}
              {(info.prompts || []).map((p) => (
                <div className="access-res" key={p.name}>
                  <span className="access-res-main">
                    <span className="access-res-name">{p.name}</span>
                    <span className="access-res-desc">
                      {p.description}
                      {(p.arguments || []).length > 0 && (
                        <>
                          {' '}
                          参数：
                          {(p.arguments || [])
                            .map((a) => `${a.name}${a.required ? '（必填）' : '（可选）'}`)
                            .join(' · ')}
                        </>
                      )}
                    </span>
                  </span>
                </div>
              ))}
            </div>
          </div>
        </div>
      </Section>

      {/* 05 ── the boundary */}
      <Section
        title={
          <>
            <span className="access-no">05</span>安全边界
            <span className="access-en">Boundary</span>
          </>
        }
        count={`${securityNotes.length} 条`}
        tools={
          <span className="access-tool">
            鉴权 {info.auth ? '有' : '无'}
          </span>
        }
      >
        <div className="access-entry">
          <div className="access-entry-side">
            <div className="access-side-block">
              <span className="access-side-label">暴露面</span>
              <span className="access-side-note">
                loopback 或 SSH 隧道 / WireGuard；不把 9090 直接暴露到公网。
              </span>
            </div>
            <div className="access-side-block">
              <span className="access-side-label">写操作</span>
              <span className="access-side-note">
                {allowActions ? '当前已开启，用完记得关回 0。' : '默认关闭，需要时才打开。'}
              </span>
            </div>
            <CopyButton
              id="security"
              text={securityCopy}
              label="复制安全提示"
              context="安全边界（3 条）"
              feedback={feedback}
              className="access-side-action"
            />
          </div>

          <div className="access-entry-main">
            <ol className="access-notes">
              {securityNotes.map((note, i) => (
                <li className="access-note" key={note.title}>
                  <span className="access-note-no">{String(i + 1).padStart(2, '0')}</span>
                  <span className="access-note-body">
                    <strong>{note.title}</strong>
                    {note.text}
                  </span>
                </li>
              ))}
            </ol>
            <p className="access-foot">
              服务端 {info.server?.name || 'radar-mcp'} v{info.server?.version || '—'} · 协议{' '}
              {protocol.latest || '—'} · 本次读取 {tools.length} 个工具 ·{' '}
              {(info.resources || []).length} 个资源 · {(info.resource_templates || []).length}{' '}
              个模板 · {(info.prompts || []).length} 个提示词
            </p>
          </div>
        </div>
      </Section>
    </div>
  )
}
