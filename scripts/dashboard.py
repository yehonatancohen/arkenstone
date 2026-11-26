"""Local dashboard: roadmap, V0 measurement, a page per client, and the raw tables. Read-only over data/geo.db.

  python scripts/dashboard.py              # http://127.0.0.1:8050
  python scripts/dashboard.py --port 9000
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from geo.web.app import create_app  # noqa: E402

if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8050)
    ap.add_argument("--db", help="path to the SQLite file (default data/geo.db or GEO_DB_PATH)")
    a = ap.parse_args()
    import threading
    from geo.web import data  # noqa: E402

    # warm the cache in the background so the first page view is not the slow one
    threading.Thread(target=data.warm, args=(Path(a.db).resolve() if a.db else None,), daemon=True).start()
    # 127.0.0.1 only: the data is private and there is no login.
    create_app(a.db).run(host="127.0.0.1", port=a.port, debug=False, threaded=True)
