import { BrowserRouter, Routes, Route, Navigate } from 'react-router-dom'
import Layout from './Layout'
import Today from './pages/Today'
import TodayArchive from './pages/TodayArchive'
import Reading from './pages/Reading'
import ReadingDetail from './pages/ReadingDetail'
import Pipeline from './pages/Pipeline'
import Data from './pages/Data'
import Access from './pages/Access'

/**
 * One shell for every route, organised by job:
 *   今日   — the day's programme and what is waiting to be read
 *   阅读   — the archive the programme is drawn from
 *   管线   — the broadcast-safety board: what ran, what failed, what is next
 *   数据   — the station log
 *   接入   — the outgoing signal (MCP), reached from the masthead utility
 *
 * Old bookmarks redirect into the new structure rather than 404.
 */
export default function App() {
  return (
    <BrowserRouter future={{ v7_startTransition: true, v7_relativeSplatPath: true }}>
      <Routes>
        <Route element={<Layout />}>
          <Route path="/" element={<Navigate to="/today" replace />} />
          <Route path="/today" element={<Today />} />
          <Route path="/today/archive" element={<TodayArchive />} />
          <Route path="/reading" element={<Reading />} />
          <Route path="/reading/:id" element={<ReadingDetail />} />
          <Route path="/pipeline" element={<Pipeline />} />
          <Route path="/data" element={<Data />} />
          <Route path="/access" element={<Access />} />

          {/* the previous information architecture, kept as redirects */}
          <Route path="/dashboard" element={<Navigate to="/today" replace />} />
          <Route path="/briefing" element={<Navigate to="/today" replace />} />
          <Route path="/briefing/archive" element={<Navigate to="/today/archive" replace />} />
          <Route path="/articles" element={<Navigate to="/reading" replace />} />
          <Route path="/articles/:id" element={<RedirectReading />} />
          <Route path="/jobs" element={<Navigate to="/pipeline" replace />} />
          <Route path="/stats" element={<Navigate to="/data" replace />} />
          <Route path="/mcp" element={<Navigate to="/access" replace />} />
          <Route path="/m" element={<Navigate to="/reading" replace />} />
          <Route path="/m/*" element={<Navigate to="/reading" replace />} />
          <Route path="*" element={<Navigate to="/today" replace />} />
        </Route>
      </Routes>
    </BrowserRouter>
  )
}

/** /articles/:id → /reading/:id, keeping the id. */
function RedirectReading() {
  const path = window.location.pathname
  const id = path.split('/').filter(Boolean).pop()
  return <Navigate to={`/reading/${id}`} replace />
}
