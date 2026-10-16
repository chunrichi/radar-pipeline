"""Fetcher registry: source name → fetch_and_upsert(days_lookback, limit_per_feed).

Every fetcher has the same signature and returns a stats dict, so the scheduler,
`POST /api/fetch` and the frontend's manual trigger treat all sources alike.

    SAP-RSS      — SAP Community RSS (Technology + Blog feeds)
    Vibe-Coding  — dev.to public API (AI coding / agent tags)
"""
from . import devto, sap_rss

REGISTRY = {
    "SAP-RSS": sap_rss.fetch_and_upsert,
    "Vibe-Coding": devto.fetch_and_upsert,
}
