"""Daily backup of data/ (geo.db + provider call logs) to a second physical disk.

Owner rule (2026-12-19): this data is irreplaceable, so it is backed up every day.
- geo.db is copied with SQLite's online backup API, so the copy is consistent even while a run writes.
- The copy is checked (PRAGMA quick_check + row counts) before it is compressed and kept.
- Retention: the last 14 daily copies, plus the first copy of every month forever.

Usage: python scripts/backup.py [--dest D:\\arkenstone-backup]
"""
import argparse
import gzip
import json
import shutil
import sqlite3
import sys
from datetime import date, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "data"
KEEP_DAILY = 14


def log(msg: str) -> None:
    print(f"{datetime.now():%H:%M:%S} {msg}", flush=True)


def gzip_file(src: Path, dst: Path) -> None:
    tmp = dst.with_suffix(dst.suffix + ".part")
    with open(src, "rb") as f, gzip.open(tmp, "wb", compresslevel=6) as g:
        shutil.copyfileobj(f, g, 16 * 1024 * 1024)
    tmp.replace(dst)


def main() -> int:
    sys.stdout.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser()
    ap.add_argument("--dest", default=r"D:\arkenstone-backup")
    args = ap.parse_args()

    today = date.today().isoformat()
    dest = Path(args.dest)
    day_dir = dest / "daily" / today
    day_dir.mkdir(parents=True, exist_ok=True)

    # 1. consistent snapshot of geo.db on the backup disk
    snap = day_dir / "geo.db"
    log(f"snapshot geo.db -> {snap}")
    src = sqlite3.connect(f"file:{DATA / 'geo.db'}?mode=ro", uri=True)
    dst = sqlite3.connect(snap)
    src.backup(dst, pages=65536)
    src.close()

    # 2. verify before trusting it
    ok = dst.execute("PRAGMA quick_check").fetchone()[0]
    counts = {t: dst.execute(f'SELECT COUNT(*) FROM "{t}"').fetchone()[0]
              for (t,) in dst.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")}
    dst.close()
    if ok != "ok":
        log(f"FAILED integrity check: {ok}")
        return 1
    log(f"verified: {counts}")

    # 3. compress, then drop the uncompressed snapshot
    gzip_file(snap, day_dir / "geo.db.gz")
    snap.unlink()
    for f in DATA.glob("*.jsonl"):
        gzip_file(f, day_dir / (f.name + ".gz"))
    (day_dir / "manifest.json").write_text(json.dumps(
        {"date": today, "made_at": datetime.now().isoformat(timespec="seconds"), "integrity": ok, "rows": counts,
         "files": {p.name: p.stat().st_size for p in day_dir.iterdir()}}, indent=2), encoding="utf-8")
    log(f"saved {day_dir} ({sum(p.stat().st_size for p in day_dir.iterdir()) / 1e9:.2f} GB)")

    # 4. first backup of each month is kept forever
    month_dir = dest / "monthly" / today[:7]
    if not month_dir.exists():
        shutil.copytree(day_dir, month_dir)
        log(f"monthly copy {month_dir}")

    # 5. keep only the newest KEEP_DAILY daily copies (only after today's succeeded)
    days = sorted(p for p in (dest / "daily").iterdir() if p.is_dir())
    for old in days[:-KEEP_DAILY]:
        shutil.rmtree(old)
        log(f"removed old daily {old.name}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
