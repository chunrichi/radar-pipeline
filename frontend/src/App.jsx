import { BrowserRouter, Routes, Route, Navigate } from 'react-router-dom'
import Layout from './Layout'
import Dashboard from './pages/Dashboard'
import Stats from './pages/Stats'
import Jobs from './pages/Jobs'
import Articles from './pages/Articles'
import ArticleDetail from './pages/ArticleDetail'
import Briefing from './pages/Briefing'
import BriefingArchive from './pages/BriefingArchive'

/**
 * One shell for every route.
 *
 * The old split — a desktop sidebar app plus a separate dark mobile
 * app at /m — is gone. The band shell is phone-first, so the mobile
 * routes collapse back into the real ones; /m* redirects so an
 * existing phone bookmark still lands somewhere.
 */
export default function App() {
  return (
    <BrowserRouter future={{ v7_startTransition: true, v7_relativeSplatPath: true }}>
      <Routes>
        <Route element={<Layout />}>
          <Route path="/" element={<Navigate to="/dashboard" replace />} />
          <Route path="/dashboard" element={<Dashboard />} />
          <Route path="/stats" element={<Stats />} />
          <Route path="/jobs" element={<Jobs />} />
          <Route path="/articles" element={<Articles />} />
          <Route path="/articles/:id" element={<ArticleDetail />} />
          <Route path="/briefing" element={<Briefing />} />
          <Route path="/briefing/archive" element={<BriefingArchive />} />
          <Route path="/m" element={<Navigate to="/articles" replace />} />
          <Route path="/m/*" element={<Navigate to="/articles" replace />} />
          <Route path="*" element={<Navigate to="/dashboard" replace />} />
        </Route>
      </Routes>
    </BrowserRouter>
  )
}
