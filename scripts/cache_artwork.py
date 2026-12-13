"""Download the art already in the database into the local artwork cache (#142).

A one-off. From now on the app caches art as pages show it; this fills the
cache for the ~50k URLs saved before that existed, so scrolling the library
doesn't have to do it piecemeal. Nothing is looked up again: it only fetches
URLs the database already has.

Safe to stop (Ctrl-C) and run again: files already cached are skipped, and
so are URLs that answered 404/403 or weren't images (pass --retry-failed to
try those again). The app can stay running; it notices new files within a
few seconds.

Each site downloads in parallel with the others, two at a time per site;
within a site, covers first, then heroes, then logos.

    .venv/bin/python scripts/cache_artwork.py --dry-run     # counts only
    .venv/bin/python scripts/cache_artwork.py               # everything
    .venv/bin/python scripts/cache_artwork.py --types cover_v,cover_h
"""

import argparse
import os
import queue
import sqlite3
import sys
import threading
import time
from collections import defaultdict, deque
from urllib.parse import urlsplit

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, ROOT)

from backend import artcache  # noqa: E402

DB = os.path.join(ROOT, "backend", "app.db")
ORDER = ("cover_v", "cover_h", "hero", "logo")
PER_HOST = 2

# Exactly the URLs the pages can show: a user's pick, or GameArtwork that
# passed the URL check (the resolvers skip is_valid = 0).
QUERY = """
SELECT url, artwork_type FROM user_artwork WHERE url LIKE 'http%'
UNION ALL
SELECT url, artwork_type FROM game_artwork WHERE is_valid = 1 AND url LIKE 'http%'
"""


def collect(db_path: str, types: set[str] | None) -> list[str]:
    """Distinct URLs, covers first. A URL used as both cover and hero is
    fetched once, in the earlier group."""
    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        rows = con.execute(QUERY).fetchall()
    finally:
        con.close()
    rank = {t: i for i, t in enumerate(ORDER)}
    best: dict[str, int] = {}
    for url, kind in rows:
        if types and kind not in types:
            continue
        r = rank.get(kind, len(ORDER))
        if url not in best or r < best[url]:
            best[url] = r
    return sorted(best, key=lambda u: best[u])


def by_host(urls: list[str]) -> dict[str, deque]:
    """The URLs split by site, each site's in their original order."""
    groups: dict[str, deque] = defaultdict(deque)
    for url in urls:
        groups[urlsplit(url).netloc].append(url)
    return dict(groups)


def human(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} GB"


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--db", default=DB, help="database file (default: backend/app.db)")
    ap.add_argument("--types", default="", help="comma-separated: cover_v,cover_h,hero,logo (default: all)")
    ap.add_argument("--limit", type=int, default=0, help="stop after this many downloads")
    ap.add_argument("--retry-failed", action="store_true", help="try URLs marked failed again")
    ap.add_argument("--dry-run", action="store_true", help="show what would be fetched, fetch nothing")
    args = ap.parse_args()

    artcache._refresh(force=True)
    mode = artcache.get_mode()
    if mode == "off":
        print("The artwork cache is off (Settings -> Artwork), so there's nothing to fetch.")
        return 0
    types = {t.strip() for t in args.types.split(",") if t.strip()} or None
    urls = collect(args.db, types)
    if args.retry_failed:
        artcache.retry_failed()
    have = sum(1 for u in urls if artcache.local_name(u))
    failed = sum(1 for u in urls if artcache.is_failed(u))
    small = sum(1 for u in urls if artcache.is_small(u)) if mode == "large" else 0
    todo = [u for u in urls if not artcache.local_name(u) and not artcache.is_failed(u) and not (mode == "large" and artcache.is_small(u))]
    if args.limit:
        todo = todo[: args.limit]
    print(f"{len(urls)} art URLs: {have} cached, {failed} marked failed, {small} skipped as small, {len(todo)} to fetch")
    if mode == "large":
        print(f"large files only (Settings -> Artwork): anything under {artcache.LARGE_BYTES // 1024} KB is skipped")
    print(f"cache folder: {artcache.CACHE_DIR}")
    if args.dry_run or not todo:
        return 0

    tally = defaultdict(int)
    sizes = {"original": 0, "stored": 0}
    start = time.monotonic()
    client = artcache.new_client()
    results: queue.Queue[dict] = queue.Queue()
    stop = threading.Event()

    def worker(pending: deque) -> None:
        while not stop.is_set():
            try:
                url = pending.popleft()
            except IndexError:
                return
            try:
                results.put(artcache.download(url, client))
            except Exception as e:  # never leave the counter waiting
                results.put({"status": "retry", "original": 0, "stored": 0, "reason": repr(e)})

    # Each site gets its own queue and its own PER_HOST downloaders. A shared
    # pool sized from the first URLs ran the whole job 2 at a time: the list
    # opens with thousands of SGDB covers, and Steam's 32k waited behind them.
    threads = [threading.Thread(target=worker, args=(pending,), daemon=True) for pending in by_host(todo).values() for _ in range(PER_HOST)]
    for t in threads:
        t.start()
    try:
        for i in range(1, len(todo) + 1):
            res = results.get()
            tally[res["status"]] += 1
            sizes["original"] += res["original"]
            sizes["stored"] += res["stored"]
            if i % 100 == 0 or i == len(todo):
                rate = i / max(time.monotonic() - start, 0.001)
                left = (len(todo) - i) / rate if rate else 0
                print(
                    f"{i}/{len(todo)}  cached {tally['cached']}  small {tally['small']}  failed {tally['failed']}  "
                    f"retry later {tally['retry']}  |  {human(sizes['original'])} downloaded, "
                    f"{human(sizes['stored'])} stored  |  ~{left / 60:.0f} min left",
                    flush=True,
                )
    except KeyboardInterrupt:
        print("\nstopping after the downloads in flight -- run again to carry on where this left off")
        return 130
    finally:
        stop.set()
        for t in threads:
            t.join(timeout=40)
        client.close()
    if tally["retry"]:
        print(f"{tally['retry']} hit a network error or a busy server; run again later to retry them")
    return 0


if __name__ == "__main__":
    sys.exit(main())
