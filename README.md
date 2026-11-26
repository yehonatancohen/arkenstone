# Arkenstone

Measurement and inference for visibility in AI answer engines. See `CLAUDE.md` for context and rules,
`docs/architecture.md` for design, `docs/roadmap.md` for the current tasks.

## Setup

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -e .
cp .env.example .env   # add provider keys
python scripts/smoke_test.py --dry-check
python scripts/smoke_test.py --project tachles-mashkanta --provider cloro --reps 3 --limit 5
```

## Dashboard

Local, read-only, no login (binds to 127.0.0.1 only): roadmap, V0 providers + calibration, a page per client
(our site vs competitors), and the raw tables.

```bash
pip install -e ".[web]"
python scripts/dashboard.py        # http://127.0.0.1:8050
```
