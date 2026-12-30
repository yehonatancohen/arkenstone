"""Everything the dashboard shows, computed from the database and the project files. Read-only.

Rules kept here (CLAUDE.md):
- every rate comes with a Wilson interval (rule 1);
- a field a provider did not return is "unknown", never 0 (rules 2 and 8);
- client numbers come only from calibration batches, which run on each engine's primary provider, one engine at a time
  (rules 4 and 7). Exploration runs on other providers are never folded in.
- never SELECT raw_json in bulk: it is ~2 MB per run.
"""
from __future__ import annotations

import json
import math
import sqlite3
from collections import Counter, defaultdict
from datetime import date, datetime
from pathlib import Path
from statistics import mean, median
from urllib.parse import quote

import yaml

from geo.estimator import variance
from geo.estimator.clustered import MIN_QUESTIONS as MIN_CLUSTERS
from geo.estimator.rates import wilson
from geo.parser.normalize import brand_entities, find_mentions
from geo.report import breaks, calibration, changes as engine_changes, client_extra, funnel, site_loop

ROOT = Path(__file__).resolve().parents[2]

# Account quotas as recorded in docs/providers.md (2026-11-15). Update there and here together.
QUOTAS = {
    "brightdata": {"unit": "records", "limit": 5000, "period": "month", "note": "free tier, failed records are free"},
    "scrapellm": {"unit": "credits", "limit": 1500, "period": "trial", "note": "3 credits per run, failed refunded"},
    "cloro": {"unit": "credits", "limit": 500, "period": "trial", "note": "free plan"},
}
SCRAPELLM_CREDITS_PER_RUN = 3

# What a normalized response can carry. Known = the provider reported the field (even if empty).
FIELDS = [
    ("answer_text", "תשובה"),
    ("sources", "מקורות"),
    ("retrieved", "מה נקרא"),
    ("search_queries", "שאילתות חיפוש"),
    ("web_search_triggered", "האם חיפש"),
    ("model", "מודל"),
    ("entities", "עסקים שסימן"),
    ("user_location", "מיקום המשתמש"),
]

ENGINE_NAMES = {"chatgpt": "ChatGPT", "gemini": "Gemini", "perplexity": "Perplexity", "ai_mode": "AI Mode",
                "ai_overview": "AI Overview", "copilot": "Copilot", "grok": "Grok", "claude": "Claude"}


# ---------- connection and project files ----------

def db_path() -> Path:
    import os
    return Path(os.getenv("GEO_DB_PATH", str(ROOT / "data" / "geo.db"))).resolve()


def connect_ro(path: Path | None = None) -> sqlite3.Connection | None:
    """Read-only: the scheduled calibration may be writing at the same time, and the dashboard must never change data."""
    path = path or db_path()
    if not path.exists():
        return None
    conn = sqlite3.connect(f"file:{quote(path.as_posix())}?mode=ro", uri=True, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    return conn


def _yaml(p: Path):
    return yaml.safe_load(p.read_text(encoding="utf-8")) if p.exists() else None


def projects(root: Path = ROOT) -> list[dict]:
    out = []
    for d in sorted((root / "projects").iterdir()):
        cfg = _yaml(d / "project.yaml")
        if not cfg:
            continue
        bank = _yaml(d / "intents.yaml") or {}
        out.append({"id": d.name, "cfg": cfg, "plan": _yaml(d / "calibration.yaml"),
                    "monitor": _yaml(d / "monitor.yaml"), "bank": bank,
                    "page_map": _yaml(d / "page_map.yaml")})
    return out


def project(pid: str, root: Path = ROOT) -> dict | None:
    return next((p for p in projects(root) if p["id"] == pid), None)


# ---------- cache: recompute only when the run table changes ----------

_cache: dict = {}


def fingerprint(conn) -> tuple:
    """Changes when runs change OR when a project file is edited (new competitors, aliases, plan)."""
    r = conn.execute("SELECT COUNT(*) n, MAX(updated_at) u FROM run").fetchone()
    b = conn.execute("SELECT COUNT(*) n FROM batch").fetchone()
    files = tuple(f.stat().st_mtime for f in sorted((ROOT / "projects").glob("*/*.yaml")))
    return (r["n"], r["u"], b["n"], files)


def cached(conn, key: str, fn):
    fp = fingerprint(conn)
    hit = _cache.get(key)
    if hit and hit[0] == fp:
        return hit[1]
    val = fn()
    _cache[key] = (fp, val)
    return val


# ---------- helpers ----------

def rate(hits: int, n: int) -> dict:
    p, lo, hi = wilson(hits, n)
    ok = n > 0 and not math.isnan(p)
    return {"hits": hits, "n": n, "p": p if ok else None, "lo": lo if ok else None, "hi": hi if ok else None}


def day_of(label: str) -> str:
    return "-".join(label.rsplit("-", 3)[-3:])


def primaries(projs: list[dict]) -> dict[str, str]:
    """engine -> primary provider, taken from the calibration plans (owner decision 2026-11-15: calibrate on what we
    measure with, so the calibration plan IS the primary-provider list)."""
    out = {}
    for p in projs:
        for e, spec in ((p["plan"] or {}).get("engines") or {}).items():
            out[e] = spec["provider"]
    return out


def prompts_per_round(bank: dict, spec: dict) -> int:
    variants = spec.get("variants", "all")
    n = 0
    for it in bank.get("intents") or []:
        k = len(it["prompts"])
        n += k if variants == "all" else len([i for i in variants if i < k])
    return n * spec.get("reps", 1)


# ---------- V0: providers ----------

def provider_stats(conn, projs: list[dict]) -> list[dict]:
    return cached(conn, "providers", lambda: _provider_stats(conn, projs))


def warm(path: Path | None = None) -> None:
    """Fill the cache once at start-up. Cold pages are slow (normalized_json sits after ~2 MB of raw_json in each row,
    so SQLite walks the raw pages to reach it); after this, pages load from memory until the data changes."""
    conn = connect_ro(path)
    if conn is None:
        return
    projs = projects()
    provider_stats(conn, projs)
    for p in projs:
        if p["plan"]:
            noise(conn, p)
            power_plan(conn, p)
            client_report(conn, p)
            engine_breaks(conn, p)
            if p["page_map"]:
                cached(conn, f"site_runs:{p['id']}", lambda: site_loop.ai_runs(conn, p["id"], p["cfg"]["domain"]))
    conn.close()


def _provider_stats(conn, projs: list[dict]) -> list[dict]:
    prim = primaries(projs)
    groups: dict[tuple, dict] = {}
    rows = conn.execute("SELECT provider, engine, surface, status, latency_ms, credits, created_at, "
                        "CASE WHEN status = 'parsed' THEN normalized_json END nj FROM run").fetchall()
    for r in rows:
        g = groups.setdefault((r["provider"] or "?", r["engine"]), {
            "provider": r["provider"] or "?", "engine": r["engine"], "surfaces": set(), "status": Counter(),
            "lat": [], "credits": 0, "last": None, "known": Counter(), "nonempty": Counter(), "models": Counter()})
        g["surfaces"].add(r["surface"])
        g["status"][r["status"]] += 1
        if r["latency_ms"]:
            g["lat"].append(r["latency_ms"])
        g["credits"] += r["credits"] or 0
        g["last"] = max(g["last"] or "", r["created_at"] or "")
        if r["nj"]:
            n = json.loads(r["nj"])
            for f, _ in FIELDS:
                v = n.get(f)
                if v is not None:
                    g["known"][f] += 1
                    if v not in ("", [], {}) and v is not False:
                        g["nonempty"][f] += 1
            if n.get("model"):
                g["models"][n["model"]] += 1
    out = []
    for g in groups.values():
        parsed, failed = g["status"]["parsed"], g["status"]["failed"]
        g["parsed"], g["failed"] = parsed, failed
        g["pending"] = sum(v for k, v in g["status"].items() if k not in ("parsed", "failed"))
        g["success"] = rate(parsed, parsed + failed)
        g["latency_s"] = median(g["lat"]) / 1000 if g["lat"] else None
        g["fields"] = [{"key": f, "label": lab,
                        "known": rate(g["known"][f], parsed) if parsed else None,
                        "nonempty": g["nonempty"][f]} for f, lab in FIELDS]
        # primary = runs this engine's series; secondary = diagnosis next to another primary; none = no series yet
        g["role"] = ("primary" if prim.get(g["engine"]) == g["provider"]
                     else "secondary" if g["engine"] in prim else "none")
        g["surfaces"] = sorted(g["surfaces"])
        out.append(g)
    out.sort(key=lambda g: (g["provider"], g["role"] != "primary", g["engine"]))
    return out


def budget(conn) -> list[dict]:
    month = date.today().strftime("%Y-%m")
    bd = conn.execute("SELECT COUNT(*) n FROM run WHERE provider = 'brightdata' AND status = 'parsed' "
                      "AND substr(created_at, 1, 7) = ?", (month,)).fetchone()["n"]
    sl = conn.execute("SELECT COUNT(*) n FROM run WHERE provider = 'scrapellm' AND status = 'parsed'").fetchone()["n"]
    cl = conn.execute("SELECT COALESCE(SUM(credits), 0) n FROM run WHERE provider = 'cloro'").fetchone()["n"]
    used = {"brightdata": bd, "scrapellm": sl * SCRAPELLM_CREDITS_PER_RUN, "cloro": cl}
    return [{"provider": k, **q, "used": used[k], "share": used[k] / q["limit"]} for k, q in QUOTAS.items()]


# ---------- V0: calibration ----------

def calibration_status(conn, p: dict) -> dict | None:
    plan = p["plan"]
    if not plan:
        return None
    today = date.today().isoformat()
    engines = []
    for e, spec in plan["engines"].items():
        rows = conn.execute(
            "SELECT b.label, b.id, r.status, COUNT(*) n FROM batch b LEFT JOIN run r ON r.batch_id = b.id "
            "WHERE b.project = ? AND b.label LIKE ? GROUP BY b.id, r.status ORDER BY b.label",
            (p["id"], f"calib-{e}-%")).fetchall()
        rounds: dict[str, dict] = {}
        for r in rows:
            d = rounds.setdefault(r["label"], {"day": day_of(r["label"]), "batch": r["id"], "status": Counter()})
            if r["status"]:
                d["status"][r["status"]] += r["n"]
        for d in rounds.values():
            s = d["status"]
            d["total"] = sum(s.values())
            d["open"] = s["planned"] + s["submitted"] + s["collected"]
            d["state"] = "running" if d["open"] else ("failed" if s["failed"] else "done")
        engines.append({"engine": e, "provider": spec["provider"], "reps": spec.get("reps", 1),
                        "variants": spec.get("variants", "all"), "expected": prompts_per_round(p["bank"], spec),
                        "rounds": list(rounds.values()), "done": len(rounds), "planned": plan["rounds"],
                        "today": any(d["day"] == today for d in rounds.values())})
    done = min((e["done"] for e in engines), default=0)
    return {"engines": engines, "rounds": plan["rounds"], "done": done, "finished": done >= plan["rounds"]}


def focus_domains(cfg: dict) -> list[str]:
    return [cfg["domain"]] + list(cfg.get("competitor_domains") or [])


MIN_RUNS_PER_PROMPT = 3  # below this the within-question noise share is not measured, just two results that matched


def noise(conn, p: dict) -> dict[str, dict]:
    """engine -> calibration.build output (read / cited per domain, with noise shares).
    `per_prompt` = runs per question so far (reps x days); the noise share is shown only from MIN_RUNS_PER_PROMPT."""
    focus = focus_domains(p["cfg"])
    engines = ((p["plan"] or {}).get("engines") or {})

    def build():
        out = {}
        for e, spec in engines.items():
            rep = calibration.build(conn, p["id"], e, focus, top=8)
            rep["per_prompt"] = spec.get("reps", 1) * len(rep["days"])
            rep["enough"] = rep["per_prompt"] >= MIN_RUNS_PER_PROMPT
            out[e] = rep
        return out
    return cached(conn, f"noise:{p['id']}", build)


def latest_log(n: int = 40) -> dict | None:
    logs = sorted((ROOT / "data" / "logs").glob("calibrate-*.log"))
    if not logs:
        return None
    lines = logs[-1].read_text(encoding="utf-8-sig", errors="replace").splitlines()
    return {"name": logs[-1].name, "modified": datetime.fromtimestamp(logs[-1].stat().st_mtime), "tail": lines[-n:]}


def _snapshot(conn, pid: str, kind: str) -> dict | None:
    try:
        r = conn.execute("SELECT raw_json, range_from, range_to, fetched_at FROM site_snapshot WHERE project = ? AND kind = ? "
                         "ORDER BY id DESC LIMIT 1", (pid, kind)).fetchone()
    except sqlite3.OperationalError:  # the table appears with the first sync; the dashboard itself never writes
        return None
    return {**json.loads(r["raw_json"]), "_range": (r["range_from"], r["range_to"]), "_at": r["fetched_at"]} if r else None


ALERT_DAYS = 14   # a break in the last two weeks is an alert; older ones are history


def engine_breaks(conn, p: dict) -> list[dict]:
    """Detected changes in the engine or the provider, newest first. Proposed only: nothing is written to monitor.yaml."""
    today = date.today()   # not cached: an alert has to age while the data stands still
    return [{**e, "recent": (today - date.fromisoformat(e["day"])).days <= ALERT_DAYS} for e in _detected(conn, p)[0]]


def engine_checks(conn, p: dict) -> dict:
    """Which series the detector could not check, so that no alert is not read as fine. days = usable days."""
    series, need = _detected(conn, p)[1], engine_changes.MIN_BEFORE + engine_changes.MIN_AFTER
    unchecked = [{**s, "need": need} for s in series if s["days"] < need or
                 (date.today() - date.fromisoformat(s["last"])).days > ALERT_DAYS]
    return {"checked": len(series) - len(unchecked), "unchecked": unchecked}


def _detected(conn, p: dict) -> tuple[list[dict], list[dict]]:
    return cached(conn, f"breaks:{p['id']}", lambda: _detect(conn, p))


def _detect(conn, p: dict) -> tuple[list[dict], list[dict]]:
    listed, out, series = breaks.by_series(p.get("plan"), p.get("monitor")), [], []
    for (engine, provider, _surface, _version), rows in engine_changes.load(conn, p["id"], p["cfg"]["domain"]).items():
        days = engine_changes.usable_days(rows)
        series.append({"engine": engine, "provider": provider, "days": len(days), "last": days[-1] if days else None})
        for e in engine_changes.events(engine_changes.scan(rows)):
            near = [b for b in listed.get((engine, provider), []) if abs((date.fromisoformat(b) - date.fromisoformat(e["day"])).days) <= 1]
            out.append({**e, "engine": engine, "provider": provider, "listed": bool(near)})
    return sorted(out, key=lambda e: e["day"], reverse=True), series


def site_report(conn, p: dict) -> dict:
    """Where each question breaks, the fix, and whether shipped changes moved ChatGPT."""
    state, metrics = _snapshot(conn, p["id"], "state"), _snapshot(conn, p["id"], "metrics")
    changes = (state or {}).get("changes") or []
    runs = cached(conn, f"site_runs:{p['id']}", lambda: site_loop.ai_runs(conn, p["id"], p["cfg"]["domain"]))
    monitored = ((p.get("monitor") or {}).get("engines") or {}).get(site_loop.ENGINE) or {}
    plan_spec = ((p.get("plan") or {}).get("engines") or {}).get(site_loop.ENGINE) or {}
    provider = monitored.get("provider") or plan_spec.get("provider")
    read_breaks = breaks.by_series(p.get("plan"), p.get("monitor")).get((site_loop.ENGINE, provider))
    citation_breaks = breaks.by_series(p.get("plan"), p.get("monitor"), key="citation_breaks").get((site_loop.ENGINE, provider))
    qs = site_loop.questions(runs, p["page_map"] or {}, p["bank"], metrics, changes, read_breaks, citation_breaks)
    fixes = [q for q in qs if q["stage"] != "cited"]
    found = [e for e in engine_breaks(conn, p) if (e["engine"], e["provider"]) == (site_loop.ENGINE, provider)]
    judged = site_loop.evaluate(runs, p["page_map"] or {}, changes, read_breaks, monitored.get("pages_from"),
                                citation_breaks)
    checks = engine_checks(conn, p)
    checks["unchecked"] = [u for u in checks["unchecked"] if (u["engine"], u["provider"]) == (site_loop.ENGINE, provider)]
    for c in judged:
        c["breaks"] = [e["day"] for e in found if c["status"] == "measured" and
                       abs((date.fromisoformat(e["day"]) - date.fromisoformat(c["shipped"])).days) <= site_loop.WINDOW_DAYS]
    funnel = {e["name"]: e["sessions"] for e in (metrics or {}).get("events") or []}
    stale = []
    for source in (state or {}).get("sources") or []:
        run = source.get("lastRun") or {}
        status = run.get("status")
        # The admin's Clarity quota guard skips retries only after a successful run that day.
        if (
            source.get("id") == "clarity"
            and status == "skipped"
            and run.get("error") == "already ran successfully today — quota guard"
        ):
            continue
        if status != "ok":
            stale.append(source["label"])
    return {"connected": bool(state and metrics), "synced": (state or {}).get("_at"), "range": (metrics or {}).get("_range"),
            "totals": (metrics or {}).get("totals"), "funnel": funnel, "stale": stale, "questions": qs,
            "top": fixes[:5], "rest": fixes[5:], "stages": Counter(q["label"] for q in qs),
            "changes": judged, "breaks": found, "checks": checks,
            "ai_runs": len(runs),
            "min_days": site_loop.MIN_DAYS, "window_days": site_loop.WINDOW_DAYS,
            "min_questions": MIN_CLUSTERS, "monitor": _monitor_days(conn, p["id"])}


def _monitor_days(conn, pid: str) -> dict:
    days = [r["d"] for r in conn.execute("SELECT DISTINCT substr(b.label, -10) d FROM batch b CROSS JOIN run r ON r.batch_id = b.id "
                                         "WHERE b.project = ? AND b.label LIKE ? AND r.status = 'parsed' ORDER BY d",
                                         (pid, f"monitor-{site_loop.ENGINE}-%"))]
    return {"days": len(days), "last": days[-1] if days else None}


def power_settings() -> dict:
    """The settings behind 'runs for a 10-point change', plus worked examples by baseline rate."""
    from geo.estimator import rates
    return {"mde": rates.MDE, "alpha": rates.ALPHA, "power": rates.POWER, "ci": rates.CI,
            "examples": [{"p": p, "runs": rates.runs_for_mde(p)} for p in (0.05, 0.2, 0.5)]}


PRICE_PER_RECORD = {"brightdata": 0.0015}  # docs/providers.md; a provider missing here has no known paid price
FREE_RECORDS = {"brightdata": 5000}        # per month
MIN_QUESTIONS = 20                         # below this a site's numbers rest on too few questions
BREAK_RATIO = 1.5                          # cited sites per answer moving this much between days = the engine changed


def _series_break(by_day: dict[str, list]) -> bool:
    """True when the engine itself changed during calibration: another dominant model, or far more sites per answer."""
    models = {Counter((m or "").replace("‎", "").strip() for _, m in v).most_common(1)[0][0] for v in by_day.values()}
    sizes = [mean(len(s) for s, _ in v) for v in by_day.values()]
    return len(models) > 1 or (min(sizes) > 0 and max(sizes) / min(sizes) >= BREAK_RATIO)


def power_plan(conn, p: dict) -> dict[str, dict]:
    return cached(conn, f"power:{p['id']}", lambda: _power_plan(conn, p))


def _power_plan(conn, p: dict) -> dict[str, dict]:
    """Engine -> how many days and runs a before/after test on the same questions needs. No number when the data
    cannot support one (too few questions, no repeats, or the engine changed mid-calibration)."""
    plan = p["plan"] or {}
    out = {}
    for e, spec in (plan.get("engines") or {}).items():
        runs = []
        for r in calibration._runs(conn, p["id"], e):
            s = calibration.stage_sets(conn, r)["cited"]
            if s is not None:
                runs.append((r["prompt_id"], day_of(r["label"]), s, json.loads(r["normalized_json"]).get("model")))
        bank = prompts_per_round(p["bank"], spec) // spec.get("reps", 1)
        expected = bank * spec.get("reps", 1) * plan.get("rounds", 1)
        usable = len(runs) / expected if expected else 0
        res = {"provider": spec["provider"], "questions": bank, "usable": usable, "status": "none", "options": []}
        out[e] = res
        if not runs:
            continue
        by_day = defaultdict(list)
        for _, d, s, m in runs:
            by_day[d].append((s, m))
        counts = Counter(d for _, _, s, _ in runs for d in s)
        fits = []
        for dom, hits in calibration.most_common(counts):
            if 0.10 <= hits / len(runs) <= 0.90:
                c = variance.components([(q, d, int(dom in s)) for q, d, s, _ in runs])
                if c:
                    fits.append((dom, c))
        if not fits:
            continue
        if spec.get("reps", 1) < 2:
            res["status"] = "no_reps"
        elif bank < MIN_QUESTIONS:
            res["status"] = "few_questions"
        elif _series_break(by_day):
            res["status"] = "changed"
        else:
            res["status"] = "ok"
            for K, R in ((bank, 1), (bank, 2), (max(MIN_QUESTIONS, bank // 3), 1)):
                days = max(variance.days_needed(variance.per_day_variance(c, K, R)) for _, c in fits)
                records = math.ceil(2 * K * R * days / usable)
                price = PRICE_PER_RECORD.get(spec["provider"])
                res["options"].append({"questions": K, "reps": R, "days": days, "per_side": K * R * days,
                                       "records": records, "cost": None if price is None else records * price,
                                       "free": records <= FREE_RECORDS.get(spec["provider"], 0)})
            hard_dom, hard = max(fits, key=lambda x: variance.days_needed(variance.per_day_variance(x[1], bank, 1)))
            res["hardest"] = hard_dom
            res["check"] = variance.observed_days(hard)
            res["sites"] = len(fits)
    return out


def engine_summary(noise_by_engine: dict, domain: str) -> dict[str, dict]:
    """Per engine, from calibration: median noise share and runs for a 10-point change over the domains that appear."""
    out = {}
    for e, rep in noise_by_engine.items():
        cited = rep["stages"].get("cited") or []
        ns = [x["noise_share_prompt"] for x in cited if x["noise_share_prompt"] is not None]
        rr = [x["runs_for_10pt"] for x in cited if x["runs_for_10pt"]]
        out[e] = {"runs": rep["runs"], "days": len(rep["days"]), "enough": rep.get("enough", True),
                  "per_prompt": rep.get("per_prompt"),
                  "noise_share": median(ns) if ns and rep.get("enough", True) else None,
                  "runs_for_10pt": int(median(rr)) if rr else None,
                  "rr_range": (min(rr), max(rr)) if rr else None}
    return out


# ---------- client page: our site vs competitors ----------

def _client_runs(conn, pid: str, engine: str, provider: str):
    """Calibration + daily monitor batches on the engine's primary provider only (rules 4 & 7: never fold in
    exploration runs from another provider or surface)."""
    return conn.execute(
        "SELECT r.id, r.intent_id, r.prompt_id, r.normalized_json, b.label FROM batch b CROSS JOIN run r ON r.batch_id = b.id "
        "WHERE b.project = ? AND (b.label LIKE ? OR b.label LIKE ?) AND r.provider = ? AND r.status = 'parsed'",
        (pid, f"calib-{engine}-%", f"monitor-{engine}-%", provider)).fetchall()


def client_report(conn, p: dict) -> dict:
    return cached(conn, f"client:{p['id']}", lambda: _client_report(conn, p))


def _client_report(conn, p: dict) -> dict:
    cfg = p["cfg"]
    me, my_name = cfg["domain"], cfg["name"]
    focus = focus_domains(cfg)
    brands = [my_name] + [c["name"] for c in cfg.get("competitors") or []]
    entities = brand_entities(cfg)
    answers, pages_from = [], {}  # for the pages cited where we are not (client_extra)
    intents = {it["id"]: it for it in (p["bank"].get("intents") or [])}
    plan_engines = (p["plan"] or {}).get("engines") or {}
    mon_engines = (p.get("monitor") or {}).get("engines") or {}
    engines = list(dict.fromkeys([*plan_engines.keys(), *mon_engines.keys()]))
    out = {"engines": [], "brands": brands, "focus": focus}
    read_breaks = breaks.by_series(p["plan"], p.get("monitor"))
    citation_breaks = breaks.by_series(p["plan"], p.get("monitor"), key="citation_breaks")
    out["min_days"] = site_loop.MIN_DAYS
    for e in engines:
        provider = (plan_engines.get(e) or mon_engines.get(e) or {}).get("provider")
        rows = _client_runs(conn, p["id"], e, provider) if provider else []
        if not rows:
            out["engines"].append({"engine": e, "runs": 0})
            continue
        batch_ids = [r["id"] for r in conn.execute(
            "SELECT DISTINCT b.id FROM batch b CROSS JOIN run r ON r.batch_id = b.id "
            "WHERE b.project = ? AND (b.label LIKE ? OR b.label LIKE ?) AND r.provider = ? AND r.status = 'parsed'",
            (p["id"], f"calib-{e}-%", f"monitor-{e}-%", provider))]
        fun = funnel.build(conn, batch_ids, me, read_breaks, citation_breaks).get(e)
        first_pages = ((mon_engines.get(e) or {}).get("pages_from"))
        if first_pages:
            pages_from[(e, provider)] = str(first_pages)
        calib_days = {day_of(r["label"]) for r in rows if r["label"].startswith(f"calib-{e}-")}
        monitor_days = {day_of(r["label"]) for r in rows if r["label"].startswith(f"monitor-{e}-")}
        ids = [r["id"] for r in rows]
        engine_named_us = _engine_named(conn, ids)

        per = []
        for r in rows:
            n = json.loads(r["normalized_json"])
            st = calibration.stage_sets(conn, r)
            # Brands are matched against the CURRENT project.yaml (same matcher as the orchestrator), not the
            # stored mention table: a competitor added after the runs were parsed would otherwise show a false 0.
            named = _named(n, st, entities, my_name if r["id"] in engine_named_us else None)
            it = intents.get(r["intent_id"]) or {}
            answers.append({"bank": None, "question": r["intent_id"], "prompt": _plain_question(it) or r["intent_id"],
                            "engine": e, "provider": provider, "day": day_of(r["label"]), "cited": st["cited"],
                            "pages": calibration.cited_pages(conn, r)})
            per.append({"intent": r["intent_id"], "day": day_of(r["label"]), "cited": st["cited"], "read": st["read"],
                        "named": named})

        # Pooled citation rates count only since the latest citation break; with too few days since it, none at all.
        cite_since, cite_short = breaks.citation_window({x["day"] for x in per}, citation_breaks.get((e, provider)),
                                                        site_loop.MIN_DAYS)
        if cite_short:
            counted = []
        else:
            counted = [x for x in per if not cite_since or x["day"] >= cite_since]

        # who gets cited at all, and where we rank
        cited_known = [x for x in counted if x["cited"] is not None]
        counts = Counter(d for x in cited_known for d in x["cited"] if d)
        rank = 1 + sum(n > counts[me] for n in counts.values()) if counts[me] else None   # ties share the better place

        named_known = [x for x in per if x["named"] is not None]
        if fun:  # the stored mention table predates later name rules; the page must not show two different numbers
            stage = fun.stages["named"]
            stage.hits, stage.known = sum(my_name in x["named"] for x in named_known), len(named_known)
            stage.unknown = len(per) - stage.known
        brand_rates = [{"name": b, "me": b == my_name, **rate(sum(b in x["named"] for x in named_known),
                                                              len(named_known))} for b in brands]

        # per intent: our cited / named, and the domain that does best there
        by_intent = defaultdict(list)
        for x in per:
            by_intent[x["intent"]].append(x)
        citable = defaultdict(list)
        for x in cited_known:
            citable[x["intent"]].append(x)
        grid = []
        for iid, xs in by_intent.items():
            ck = citable[iid]
            nk = [x for x in xs if x["named"] is not None]
            c = Counter(d for x in ck for d in x["cited"] if d and d != me)
            best = calibration.most_common(c, 1)[0] if c else None
            it = intents.get(iid) or {}
            grid.append({"intent": iid, "category": it.get("category"),
                         "prompt": _plain_question(it),
                         "n": len(xs),
                         "cited": rate(sum(me in x["cited"] for x in ck), len(ck)),
                         "named": rate(sum(my_name in x["named"] for x in nk), len(nk)),
                         "best": {"domain": best[0], **rate(best[1], len(ck))} if best else None})
        grid.sort(key=lambda g: (-(g["cited"]["p"] or 0), -((g["best"] or {}).get("p") or 0)))

        # per day: is anything moving?
        by_day = defaultdict(list)
        for x in per:
            by_day[x["day"]].append(x)
        days = []
        for d in sorted(by_day):
            xs = by_day[d]
            ck = [x for x in xs if x["cited"] is not None]
            nk = [x for x in xs if x["named"] is not None]
            comp = {dom: rate(sum(dom in x["cited"] for x in ck), len(ck)) for dom in focus[1:]}
            days.append({"day": d, "n": len(xs), "cited": rate(sum(me in x["cited"] for x in ck), len(ck)),
                         "named": rate(sum(my_name in x["named"] for x in nk), len(nk)), "comp": comp})

        recent_cut = set(sorted(by_day)[-7:])
        recent_ck = [x for x in cited_known if x["day"] in recent_cut]
        recent_cited = rate(sum(me in x["cited"] for x in recent_ck), len(recent_ck))

        out["engines"].append({
            "engine": e, "provider": provider, "runs": len(rows),
            "days": sorted(by_day), "calib_days": len(calib_days), "monitor_days": len(monitor_days),
            "funnel": fun, "read_since": breaks.since(by_day, read_breaks.get((e, provider))),
            "recent_cited": recent_cited, "recent_window": len(recent_cut),
            "rank": rank, "ranked": sum(n > 0 for n in counts.values()), "top_cited": calibration.most_common(counts, 10), "cited_n": len(cited_known),
            "brands": brand_rates, "grid": grid, "by_day": days, "cite_since": cite_since, "cite_short": cite_short,
            "_per": per, "_cited": [x["cited"] for x in cited_known]})
    out["domains"] = _domain_matrix(out["engines"], me, focus)
    for e in out["engines"]:
        e.pop("_per", None)
        e.pop("_cited", None)
    out["brand_matrix"] = [{"name": b, "me": b == my_name,
                            "by": {e["engine"]: next((x for x in e.get("brands", []) if x["name"] == b), None)
                                   for e in out["engines"]}} for b in brands]

    season = []
    rows = client_extra.round_runs(conn, p["id"])
    engine_named_us = _engine_named(conn, [r["id"] for r in rows])
    for r in rows:
        n = json.loads(r["normalized_json"])
        st = calibration.stage_sets(conn, r)
        named = _named(n, st, entities, my_name if r["id"] in engine_named_us else None)
        first_pages = (mon_engines.get(r["engine"]) or {}).get("pages_from")
        if first_pages:
            pages_from[(r["engine"], r["provider"])] = str(first_pages)
        season.append({"bank": r["intent_version"], "question": r["prompt_id"], "prompt": r["prompt"],
                       "engine": r["engine"], "provider": r["provider"], "surface": r["surface"],
                       "day": r["created_at"][:10], "cited": st["cited"],
                       "named": None if named is None else my_name in named, "pages": calibration.cited_pages(conn, r)})
    names = cfg.get("bank_names") or {}
    out["rounds"] = client_extra.rounds(season, me, names)
    # A list pools days, so like the tables above it starts at the latest citation break of its series (rules 7, 8).
    seen = defaultdict(set)
    for a in answers + season:
        seen[(a["bank"], a["engine"], a["provider"])].add(a["day"])
    starts = {k: breaks.since(days, citation_breaks.get(k[1:])) or "" for k, days in seen.items()}
    current = [a for a in answers + season if a["day"] >= starts[(a["bank"], a["engine"], a["provider"])]]
    out["instead"] = client_extra.instead(current, me, pages_from, names)
    return out


def _plain_question(intent: dict) -> str:
    prompts = intent.get("prompts") or [""]
    return prompts[1] if len(prompts) > 1 else prompts[0]  # the plain-question variant


def _engine_named(conn, ids: list[str]) -> set[str]:
    """Runs where the engine itself tagged our business as an entity."""
    found: set[str] = set()
    for chunk in range(0, len(ids), 500):
        part = ids[chunk:chunk + 500]
        q = ",".join("?" * len(part))
        found |= {m["run_id"] for m in conn.execute(
            f"SELECT run_id FROM engine_entity WHERE is_target = 1 AND run_id IN ({q})", part)}
    return found


def _named(norm: dict, stages: dict, entities: dict, also: str | None) -> set[str] | None:
    """Brands one answer names; None without an answer text. `also` = our name when the engine tagged us itself."""
    text = norm.get("answer_text")
    if text is None:
        return None
    named = {name for name, _ in find_mentions(text, entities, stages["cited"])}
    return named | {also} if also else named


def _domain_matrix(engines: list[dict], me: str, focus: list[str], top: int = 8) -> list[dict]:
    """Rows = domains (ours, listed competitors, then the most cited others), columns = engines: read and cited.
    Every cell is computed over that engine's runs, so a domain absent from an engine's answers shows 0 there,
    while a stage the engine does not expose stays unknown (None). Reads count only from the engine's read_since on, and
    citations come from `_cited` (already limited to the days since the latest citation break)."""
    domains = list(focus)
    for e in engines:
        domains += [d for d, _ in e.get("top_cited", [])[:top]]
    domains = list(dict.fromkeys(domains))
    rows = []
    for d in domains:
        by = {}
        for e in engines:
            per = e.get("_per")
            if not per:
                continue
            ck = e["_cited"] if "_cited" in e else [x["cited"] for x in per if x["cited"] is not None]
            since = e.get("read_since")
            rk = [x["read"] for x in per if x["read"] is not None and (not since or x["day"] >= since)]
            by[e["engine"]] = {"cited": rate(sum(d in s for s in ck), len(ck)) if ck else None,
                               "read": rate(sum(d in s for s in rk), len(rk)) if rk else None, "read_since": since}
        rows.append({"domain": d, "me": d == me, "competitor": d in focus[1:], "by": by})

    def pooled(r):  # share of all runs (every engine) that cited it: small engines do not dominate the order
        cs = [c["cited"] for c in r["by"].values() if c.get("cited")]
        n = sum(c["n"] for c in cs)
        return sum(c["hits"] for c in cs) / n if n else 0
    return sorted(rows, key=lambda r: (not r["me"], -pooled(r)))


def funnel_rows(f) -> list[dict]:
    """funnel.EngineFunnel -> rows with intervals; unknown stays unknown."""
    if f is None:
        return []
    out = []
    for s in funnel.STAGES:
        st = f.stages[s]
        r = rate(st.hits, st.known) if st.known else None
        out.append({"stage": s, "label": funnel.LABEL[s], "rate": r, "unknown": st.unknown,
                    "since": f.read_since if s == "read" else f.cited_since if s == "cited" else None,
                    "short": s == "cited" and f.cited_short})
    return out


# ---------- questions (prompts) ----------

CATEGORY_NAMES = {"recommend": "המלצה", "tool": "כלי וחישוב", "cost": "עלות", "decide": "החלטה",
                  "process": "תהליך", "rules": "כללים"}
VARIANT_NAMES = ["חיפוש קצר", "שאלה", "אישי"]  # order of variants in the intent recipe: search, question, personal


def questions(conn, p: dict) -> dict:
    """The current intent bank, with how many parsed runs each exact prompt text has per engine."""
    counts: dict[str, Counter] = defaultdict(Counter)
    for r in conn.execute("SELECT prompt, engine, COUNT(*) n FROM run WHERE project = ? AND status = 'parsed' "
                          "GROUP BY prompt, engine", (p["id"],)):
        counts[r["prompt"]][r["engine"]] = r["n"]
    groups: dict[str, list] = defaultdict(list)
    in_bank = set()
    for it in p["bank"].get("intents") or []:
        variants = []
        for i, text in enumerate(it["prompts"]):
            in_bank.add(text)
            variants.append({"text": text, "style": VARIANT_NAMES[i] if i < len(VARIANT_NAMES) else f"נוסח {i + 1}",
                             "runs": dict(counts.get(text, {})), "total": sum(counts.get(text, {}).values())})
        groups[it.get("category") or "other"].append({"id": it["id"], "weight": it.get("weight"), "variants": variants})
    other = [{"text": t, "runs": dict(c), "total": sum(c.values())} for t, c in counts.items() if t not in in_bank]
    order = list(CATEGORY_NAMES) + [g for g in groups if g not in CATEGORY_NAMES]
    return {"version": p["bank"].get("version"),
            "groups": [{"id": g, "name": CATEGORY_NAMES.get(g, g), "intents": groups[g]} for g in order if g in groups],
            "count": sum(len(v) for v in groups.values()),
            "other": sorted(other, key=lambda x: -x["total"])}


def answers(conn, p: dict, prompt: str, limit: int = 300) -> list[dict]:
    """Every parsed answer to one exact prompt text: engine, date, whether we were cited / named, a snippet."""
    cfg = p["cfg"]
    me, my_name = cfg["domain"], cfg["name"]
    rows = conn.execute(
        "SELECT r.id, r.engine, r.provider, r.created_at, r.normalized_json, b.label FROM run r "
        "LEFT JOIN batch b ON b.id = r.batch_id WHERE r.project = ? AND r.prompt = ? AND r.status = 'parsed' "
        "ORDER BY r.created_at DESC LIMIT ?", (p["id"], prompt, limit)).fetchall()
    out = []
    for r in rows:
        n = json.loads(r["normalized_json"])
        st = calibration.stage_sets(conn, r)
        text = n.get("answer_text")
        named = None if text is None else bool(find_mentions(text, {my_name: brand_entities(cfg)[my_name]}, st["cited"]))
        out.append({"id": r["id"], "engine": r["engine"], "provider": r["provider"], "at": r["created_at"],
                    "label": r["label"], "cited": None if st["cited"] is None else me in st["cited"],
                    "read": None if st["read"] is None else me in st["read"], "named": named,
                    "snippet": (text or "")[:240]})
    return out


# ---------- tables ----------

BIG = 300  # characters shown per text cell in the list view


def tables(conn) -> list[dict]:
    names = [r["name"] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name")]
    return [{"name": n, "rows": conn.execute(f'SELECT COUNT(*) n FROM "{n}"').fetchone()["n"]} for n in names]


def columns(conn, table: str) -> list[str]:
    return [r["name"] for r in conn.execute(f'PRAGMA table_info("{table}")')]


def table_page(conn, table: str, filters: dict[str, str], order: str | None, desc: bool, page: int, size: int = 50):
    cols = columns(conn, table)
    sel = ", ".join(f'CASE WHEN typeof("{c}") = \'text\' AND length("{c}") > {BIG} '
                    f'THEN substr("{c}", 1, {BIG}) || \' …[\' || length("{c}") || \' תווים]\' ELSE "{c}" END AS "{c}"'
                    for c in cols)
    where, args = [], []
    for c, v in filters.items():
        if c in cols and v != "":
            if v == "NULL":
                where.append(f'"{c}" IS NULL')
            else:  # plain equality keeps the indexes usable (CAST would scan ~1 GB of raw rows)
                where.append(f'"{c}" = ?')
                args.append(v)
    w = (" WHERE " + " AND ".join(where)) if where else ""
    total = conn.execute(f'SELECT COUNT(*) n FROM "{table}"{w}', args).fetchone()["n"]
    sortable = [c for c in cols if c not in ("raw_json", "normalized_json")]
    ob = f'"{order}" {"DESC" if desc else "ASC"}' if order in sortable else "rowid DESC"
    rows = conn.execute(f'SELECT rowid AS _rowid, {sel} FROM "{table}"{w} ORDER BY {ob} LIMIT ? OFFSET ?',
                        [*args, size, (page - 1) * size]).fetchall()
    return cols, rows, total


def table_row(conn, table: str, rowid: int, limit: int = 200_000):
    cols = columns(conn, table)
    sel = ", ".join(f'substr("{c}", 1, {limit}) AS "{c}", length("{c}") AS "_len_{c}"' for c in cols)
    return cols, conn.execute(f'SELECT {sel} FROM "{table}" WHERE rowid = ?', (rowid,)).fetchone()


def run_detail(conn, run_id: str) -> dict | None:
    r = conn.execute("SELECT r.id, r.project, r.batch_id, r.intent_id, r.prompt_id, r.prompt, r.intent_version, r.engine, "
                     "r.surface, r.country, r.language, r.web_search, r.provider, r.status, r.error, r.created_at, "
                     "r.updated_at, r.model, r.latency_ms, r.credits, r.attempts, r.normalized_json, "
                     "length(r.raw_json) raw_len, b.label FROM run r LEFT JOIN batch b ON b.id = r.batch_id "
                     "WHERE r.id = ?", (run_id,)).fetchone()
    if not r:
        return None
    n = json.loads(r["normalized_json"]) if r["normalized_json"] else {}
    q = lambda sql: conn.execute(sql, (run_id,)).fetchall()  # noqa: E731
    return {"run": r, "n": n,
            "retrieval": q("SELECT * FROM retrieval WHERE run_id = ? ORDER BY position"),
            "citation": q("SELECT * FROM citation WHERE run_id = ? ORDER BY position"),
            "mention": q("SELECT * FROM mention WHERE run_id = ? ORDER BY position"),
            "queries": q("SELECT * FROM search_query WHERE run_id = ? ORDER BY position"),
            "entities": q("SELECT * FROM engine_entity WHERE run_id = ? ORDER BY position")}


def overview(conn) -> dict:
    s = {r["status"]: r["n"] for r in conn.execute("SELECT status, COUNT(*) n FROM run GROUP BY status")}
    last = conn.execute("SELECT MAX(updated_at) u FROM run").fetchone()["u"]
    return {"status": s, "total": sum(s.values()), "last": last}
