"""Parse docs/roadmap.md live, so the roadmap file stays the single source of truth.

  ## V0 – name (נוכחי)     a phase; the one marked "(נוכחי)" / "(current)" is where we are
  ### צעד 3 – name         a step (number + name; "Step 3" also works)
  - [ ] / - [x]            tasks; indented lines continue the task above; "עליך:" / "Owner:" = owner's task
  - סגור כש: ...           the step's exit condition ("Done when:" also works)
  - other bullets / text   notes
"""
from __future__ import annotations

import json
import re
from pathlib import Path

TASK = re.compile(r"^- \[( |x|X)\] (.*)$")
CURRENT = ("(נוכחי)", "(current)")
OWNER = ("עליך:", "owner:")
DONE_WHEN = ("- סגור כש:", "- Done when:")
STEP = re.compile(r"^(?:צעד|step)\s+(\d+)\s*[–-]?\s*(.*)$", re.IGNORECASE)


def _strip_prefix(text: str, prefixes) -> tuple[bool, str]:
    for p in prefixes:
        if text.lower().startswith(p.lower()):
            return True, text[len(p):].strip()
    return False, text


def parse(text: str) -> list[dict]:
    phases: list[dict] = []
    step = None
    last = None  # the item a continuation line belongs to: (list, index)
    in_comment = False
    for raw in text.splitlines():
        line = raw.rstrip()
        if in_comment or line.lstrip().startswith("<!--"):
            in_comment = "-->" not in line
            continue
        if line.startswith("## "):
            title = line[3:].strip()
            current = any(c in title for c in CURRENT)
            for c in CURRENT:
                title = title.replace(c, "").strip()
            phases.append({"title": title, "current": current, "notes": [], "steps": []})
            step, last = None, None
            continue
        if not phases:
            continue
        ph = phases[-1]
        if line.startswith("### "):
            title = line[4:].strip()
            m = STEP.match(title)
            step = {"title": title, "num": int(m.group(1)) if m else None, "name": m.group(2) if m else title,
                    "notes": [], "tasks": [], "done_when": None}
            ph["steps"].append(step)
            last = None
            continue
        if not line.strip():
            last = None
            continue
        if raw.startswith("  ") and last is not None:  # continuation
            lst, i = last
            if isinstance(lst[i], dict):
                lst[i]["text"] += " " + line.strip()
            else:
                lst[i] += " " + line.strip()
            continue
        holder = step if step is not None else ph
        m = TASK.match(line)
        is_dw, dw = _strip_prefix(line, DONE_WHEN)
        if m and step is not None:
            owner, body = _strip_prefix(m.group(2).strip(), OWNER)
            step["tasks"].append({"done": m.group(1) != " ", "text": body, "owner": owner})
            last = (step["tasks"], len(step["tasks"]) - 1)
        elif is_dw:
            holder["done_when"] = dw
            last = None
        elif line.startswith("- "):
            holder["notes"].append(line[2:].strip())
            last = (holder["notes"], len(holder["notes"]) - 1)
        else:
            holder["notes"].append(line.strip())
            last = (holder["notes"], len(holder["notes"]) - 1)

    for ph in phases:
        ph.setdefault("done_when", None)
        ph["slug"] = slug(ph["title"])
        for s in ph["steps"]:
            s["total"] = len(s["tasks"])
            s["closed"] = sum(t["done"] for t in s["tasks"])
            s["finished"] = s["total"] > 0 and s["closed"] == s["total"]
        ph["total"] = sum(s["total"] for s in ph["steps"])
        ph["closed"] = sum(s["closed"] for s in ph["steps"])
    return phases


def where_am_i(phases: list[dict], focus: str | None = None) -> dict:
    """Current phase and step, and that step's open tasks.
    The step is the one named in the focus file (e.g. "Step 3") when there is one, else the first step with open tasks.
    Open tasks left in earlier steps are returned separately, so they are not lost."""
    cur = next((p for p in phases if p["current"]), phases[0] if phases else None)
    if not cur:
        return {"phase": None, "step": None, "next": [], "behind": [], "from_focus": False}
    step = None
    num = re.search(r"\d+", focus or "")
    if num:
        step = next((s for s in cur["steps"] if s["num"] == int(num.group())), None)
    from_focus = step is not None
    step = step or next((s for s in cur["steps"] if s["total"] and not s["finished"]), None)
    open_ = sorted((t for t in (step["tasks"] if step else []) if not t["done"]), key=lambda t: not t["owner"])
    idx = cur["steps"].index(step) if step else len(cur["steps"])
    behind = [(s, t) for s in cur["steps"][:idx] for t in s["tasks"] if not t["done"]]
    return {"phase": cur, "step": step, "next": open_, "behind": behind, "from_focus": from_focus}


def focus_step(path: Path) -> str | None:
    """The step the owner marked as current (.claude/roadmap-focus.json: {"step": "Step 3", ...})."""
    try:
        return json.loads(path.read_text(encoding="utf-8")).get("step")
    except (OSError, ValueError, AttributeError):
        return None


def slug(title: str) -> str | None:
    """'V1 – אבחון' -> 'v1'. Phases without a V-number (open questions) get no page of their own."""
    m = re.match(r"^V(\d+)", title.strip())
    return f"v{m.group(1)}" if m else None


def name(title: str) -> str:
    """'V1 – אבחון' -> 'אבחון'."""
    return re.sub(r"^V\d+\s*[–-]\s*", "", title).strip()


def load(path: Path) -> list[dict]:
    return parse(path.read_text(encoding="utf-8")) if path.exists() else []
