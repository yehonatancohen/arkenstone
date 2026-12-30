"""Days on which a provider began to report pages read in a new way (`read_breaks` in monitor.yaml, or in
calibration.yaml for a project without daily monitoring). Reads on the two
sides of such a day are different measurements and are never pooled or compared (CLAUDE.md rules 2 and 7).
`citation_breaks`, next to them, are days from which the mix of cited sites changed; before/after citation verdicts
stop there (site_loop.evaluate), and pooled citation rates count only from the latest one (citation_window)."""
from __future__ import annotations

from collections.abc import Iterable


def crosses(days: Iterable[str], breaks: list[str] | None) -> bool:
    """True when the days fall on both sides of a break (= first day of a new way of reporting)."""
    days = set(days)
    return any(min(days) < b <= max(days) for b in breaks or []) if days else False


def since(days: Iterable[str], breaks: list[str] | None) -> str | None:
    """First day of the latest reporting period these days reach. None = no break, all of them can be pooled."""
    last = max(days, default="")
    return max((b for b in breaks or [] if b <= last), default=None)


def citation_window(days: Iterable[str], breaks: list[str] | None, min_days: int) -> tuple[str | None, bool]:
    """(first day a pooled citation rate may count, too few days since it). A break no measured day has reached yet
    hides nothing: until the new series starts, the old days are all there is, and the page states them."""
    days = set(days)
    start = since(days, breaks)
    return start, bool(start) and len([d for d in days if d >= start]) < min_days


def by_series(*plans: dict | None, key: str = "read_breaks") -> dict[tuple[str, str], list[str]]:
    """(engine, provider) -> its read breaks (or the list under `key`), from calibration.yaml and monitor.yaml (the last one given wins)."""
    return {(e, spec.get("provider")): spec[key]
            for plan in plans for e, spec in ((plan or {}).get("engines") or {}).items() if spec.get(key)}
