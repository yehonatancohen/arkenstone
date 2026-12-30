"""Parsing helpers: domain normalization and simple mention detection.

V0 mention detection is alias matching against project config. An LLM-based extractor
(entities, position, tone) replaces it in V1; keep this as a fallback/baseline to compare against.
"""
from __future__ import annotations

import re

import tldextract


def domain_of(url: str) -> str:
    if not url:
        return ""
    ext = tldextract.extract(url)
    return ".".join(p for p in (ext.domain, ext.suffix) if p).lower()


def brand_entities(cfg: dict) -> dict[str, dict]:
    """project.yaml -> {brand: {aliases, ambiguous, domain}} for find_mentions; ours first.
    `ambiguous_aliases` are names that are also ordinary words."""
    return {b["name"]: {"aliases": b.get("aliases") or [b["name"]], "ambiguous": b.get("ambiguous_aliases") or [],
                        "domain": b.get("domain")} for b in [cfg, *(cfg.get("competitors") or [])]}


def cited_domains(norm: dict) -> set[str]:
    """Domains one normalized answer cited: pages marked cited, and listed sources not marked as left out of the text."""
    pages = [x for x in norm.get("retrieved") or [] if x.get("cited")]
    pages += [x for x in norm.get("sources") or [] if x.get("cited_inline") is not False]
    return {domain_of(x.get("url", "")) for x in pages}


def find_mentions(text: str | None, entities: dict, cited: set[str] | None = None) -> list[tuple[str, int]]:
    """entities: {canonical_name: [aliases...] or brand_entities()} -> [(canonical_name, char_position)] by position.
    An ambiguous alias counts only when the same answer also has the brand's domain, in its text or among `cited`
    (the sites it cited), or one of the brand's other aliases, which counts anyway."""
    if not text:
        return []
    hits = []
    lowered = text.lower()

    def found(aliases):
        return [m.start() for a in aliases for m in re.finditer(re.escape(a.lower()), lowered)]

    for name, e in entities.items():
        if isinstance(e, list):
            e = {"aliases": e}
        positions = found(e["aliases"])
        domain = (e.get("domain") or "").lower()
        if positions or (domain and (domain in lowered or domain in (cited or ()))):
            positions += found(e.get("ambiguous") or [])
        if positions:
            hits.append((name, min(positions)))
    return sorted(hits, key=lambda h: h[1])
