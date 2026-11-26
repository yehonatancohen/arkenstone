"""Read-only connector to a site's admin API (project.yaml: connectors.admin_api).

Only GET /api/agent/state/ and GET /api/agent/metrics/. It never writes: the admin's own agent keeps its memory in the
newest report and its backlog in the change log, so a write from here would corrupt them. /api/export is skipped
because it carries lead journeys. Auth is a Cloudflare Access service token from .env.
"""
from __future__ import annotations

import json
import os
from datetime import date, timedelta

import httpx

GSC_LAG_DAYS = 3     # Search Console is not final for 2-3 days
WINDOW_DAYS = 28


class ConnectorError(RuntimeError):
    pass


def window(today: date | None = None, days: int = WINDOW_DAYS) -> tuple[str, str]:
    end = (today or date.today()) - timedelta(days=GSC_LAG_DAYS)
    return (end - timedelta(days=days - 1)).isoformat(), end.isoformat()


def _get(client: httpx.Client, url: str, params: dict | None = None) -> str:
    r = client.get(url, params=params)
    # Cloudflare Access answers an unauthorized call with a redirect to its login page, or with HTML.
    if r.status_code != 200 or "json" not in r.headers.get("content-type", ""):
        raise ConnectorError(f"admin API refused {url.rsplit('/api/', 1)[-1]}: HTTP {r.status_code}. Check the service token.")
    return r.text


def sync(conn, project_id: str, cfg: dict, env=None, transport=None, today: date | None = None) -> dict:
    """Fetch state + metrics and store both responses raw. Nothing is stored unless both succeed."""
    env = os.environ if env is None else env
    base = ((cfg.get("connectors") or {}).get("admin_api") or "").rstrip("/")
    if not base:
        raise ConnectorError("project.yaml has no connectors.admin_api")
    cid, secret = env.get("CF_ACCESS_CLIENT_ID"), env.get("CF_ACCESS_CLIENT_SECRET")
    if not cid or not secret:
        raise ConnectorError("CF_ACCESS_CLIENT_ID / CF_ACCESS_CLIENT_SECRET are not set in .env")
    frm, to = window(today)
    headers = {"CF-Access-Client-Id": cid, "CF-Access-Client-Secret": secret}
    with httpx.Client(headers=headers, timeout=60, follow_redirects=False, transport=transport) as c:
        state = _get(c, f"{base}/api/agent/state/")
        metrics = _get(c, f"{base}/api/agent/metrics/", {"from": frm, "to": to})
    json.loads(state), json.loads(metrics)
    conn.executemany("INSERT INTO site_snapshot (project, kind, range_from, range_to, raw_json) VALUES (?,?,?,?,?)",
                     [(project_id, "state", None, None, state), (project_id, "metrics", frm, to, metrics)])
    conn.commit()
    return {"from": frm, "to": to}
