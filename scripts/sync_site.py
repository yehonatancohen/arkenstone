"""Pull the latest data from each project's site admin (read-only) into data/geo.db.

  python scripts/sync_site.py
  python scripts/sync_site.py --project tachles-mashkanta
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from dotenv import load_dotenv  # noqa: E402

from geo.connectors.site_admin import ConnectorError, sync  # noqa: E402
from geo.core import db  # noqa: E402
from geo.web import data  # noqa: E402

if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--project")
    a = ap.parse_args()
    load_dotenv(ROOT / ".env")
    conn = db.connect(str(data.db_path()))
    failed = False
    for p in data.projects():
        if (a.project and p["id"] != a.project) or not (p["cfg"].get("connectors") or {}).get("admin_api"):
            continue
        try:
            r = sync(conn, p["id"], p["cfg"])
            print(f"{p['id']}: synced {r['from']} to {r['to']}")
        except (ConnectorError, OSError, ValueError) as e:
            failed = True
            print(f"{p['id']}: FAILED: {e}")
    sys.exit(1 if failed else 0)
