"""Two client-page sections: single rounds of the seasonal question banks, and the pages cited where we are not.

Both work on one "answer" dict per run: bank (None = the general bank), question, engine, provider, surface, day,
cited (domains), named (bool), pages (addresses); None = unknown.
"""
from __future__ import annotations

import json
from collections import defaultdict
from urllib.parse import parse_qsl, unquote, urlencode, urlsplit, urlunsplit

from geo.estimator import clustered
from geo.parser.normalize import domain_of

MAIN_BANK_FILE = "intents.yaml"


def round_runs(conn, project: str) -> list:
    """Parsed runs of real seasonal rounds. Such rounds are labelled `smoke`, like trials of a provider; the batch
    parameters tell them apart: a round names a bank file other than the main one and ran it with no cut (limit 0).
    A trial cut short (limit N) or of the main bank is not a round."""
    batches = []
    for b in conn.execute("SELECT id, params_json FROM batch WHERE project = ? AND label = 'smoke'", (project,)):
        params = json.loads(b["params_json"] or "{}")
        if params.get("intents_file") not in (None, MAIN_BANK_FILE) and params.get("limit") == 0:
            batches.append(b["id"])
    q = ",".join("?" * len(batches))
    return conn.execute(
        f"SELECT id, prompt, prompt_id, intent_version, engine, provider, surface, created_at, normalized_json "
        f"FROM run WHERE batch_id IN ({q}) AND status = 'parsed'", batches).fetchall()


def rounds(answers: list[dict], me: str, names: dict[str, str]) -> list[dict]:
    """Bank -> day -> one row per engine. Nothing is pooled across banks, days, engines, providers or surfaces."""
    cells: dict[tuple, list] = defaultdict(list)
    for a in answers:
        cells[(a["bank"], a["day"], a["engine"], a["provider"], a["surface"])].append(a)
    out: dict[str, dict] = {}
    for (bank, day, engine, provider, surface), xs in sorted(cells.items()):
        row = {"engine": engine, "provider": provider, "surface": surface, "n": len(xs),
               "questions": len({x["question"] for x in xs}),
               "cited": clustered.rate([(x["question"], me in x["cited"]) for x in xs if x["cited"] is not None]),
               "named": clustered.rate([(x["question"], x["named"]) for x in xs if x["named"] is not None])}
        out.setdefault(bank, {"bank": bank, "name": names.get(bank, bank), "days": {}})["days"].setdefault(day, []).append(row)
    return list(out.values())


def page_address(url: str) -> str | None:
    """The same page without tracking tags and highlighted-text anchors. None for anything that is not a web link."""
    u = urlsplit(url)
    if u.scheme not in ("http", "https") or not u.netloc:
        return None
    query = urlencode([(k, v) for k, v in parse_qsl(u.query, keep_blank_values=True) if not k.startswith("utm_")])
    return urlunsplit((u.scheme, u.netloc, u.path or "/", query, "" if u.fragment.startswith(":~:") else u.fragment))


def readable(url: str) -> str:
    u = urlsplit(url)
    text = u.netloc.removeprefix("www.") + unquote(u.path).rstrip("/") + (f"?{unquote(u.query)}" if u.query else "")
    return text


def instead(answers: list[dict], me: str, pages_from: dict[tuple[str, str], str], names: dict[str, str]) -> list[dict]:
    """Bank -> question -> engines that never cited us on it, and the pages they cited instead. Counted per engine.
    Pages count only from the day the provider reports page addresses (`pages_from`); before it only sites are known."""
    by_q: dict[tuple, list] = defaultdict(list)
    for a in answers:
        by_q[(a["bank"], a["question"])].append(a)
    out: dict[str | None, list] = defaultdict(list)
    for (bank, _), xs in by_q.items():
        engines, cited_us, unknown = {}, {}, 0
        pages: dict[str, dict] = {}
        for engine in sorted({x["engine"] for x in xs}):
            known = [x for x in xs if x["engine"] == engine and x["cited"] is not None]
            hits = sum(me in x["cited"] for x in known)
            unknown += sum(x["engine"] == engine and x["cited"] is None for x in xs)
            if hits:
                cited_us[engine] = {"hits": hits, "n": len(known)}
            if hits or not known:
                continue
            listed = [x for x in known if x["pages"] is not None and x["day"] >= pages_from.get((engine, x["provider"]), "")]
            engines[engine] = {"n": len(known), "with_pages": len(listed)}
            for x in listed:
                for url in {page_address(p) for p in x["pages"]} - {None}:
                    if domain_of(url) == me:
                        continue
                    page = pages.setdefault(url, {"url": url, "text": readable(url), "by": defaultdict(int), "days": set()})
                    page["by"][engine] += 1
                    page["days"].add(x["day"])
        if not engines:
            continue
        ranked = sorted(pages.values(), key=lambda p: (-sum(p["by"].values()), p["url"]))
        for p in ranked:
            p["by"], p["days"] = dict(sorted(p["by"].items())), sorted(p["days"])
        out[bank].append({"prompt": xs[0]["prompt"], "engines": engines, "cited_us": cited_us, "unknown": unknown,
                          "pages": ranked})
    return [{"bank": b, "name": names.get(b, b) if b else None, "questions": sorted(qs, key=lambda q: q["prompt"])}
            for b, qs in sorted(out.items(), key=lambda kv: kv[0] or "")]
