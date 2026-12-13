"""Local artwork cache (#142).

Art was hotlinked from Steam/SGDB/IGDB on every render, so the desktop app's
web cache was holding the library's art -- and a ~10k-game library does not
fit in it. It evicts, then re-downloads whatever part of the library you
scroll back to (an animated cover playing like a slideshow as it streams in).

Here each remote image is downloaded once into ``data/artwork/`` and served
from this server. The folder IS the record: no table, no migration.

  - A file is named by a hash of its remote URL: ``{key}.{ext}``. A page asks
    ``serve(url)`` and gets ``/artwork/{key}.{ext}`` once the file exists,
    otherwise the remote URL back unchanged (and the URL is queued, so a
    later render has it). Replaced art has a new URL, so a new name: nothing
    to invalidate, and the route can tell browsers to keep files forever.
  - A file appears only once fully written (``.part`` then a rename), so a
    page never points at half an animated cover.
  - ``{key}.failed`` marks a URL that answered 404/403/410 or wasn't an
    image, so it isn't retried on every render. Network errors, 429s and 5xx
    leave no marker -- they're retried next time.

Images are shrunk once, when saved. Still PNGs (SGDB's grids and heroes are
mostly large PNGs) become WebP: lossy for opaque art, lossless where there's
transparency (logos). JPEG, WebP and anything animated are stored as they
came -- re-encoding those costs quality or time for little gain. The smaller
of the two versions is kept.

New art needs nothing special: any art a page shows that isn't cached is
queued then. ``scripts/cache_artwork.py`` fills the cache for art that's
already in the database, as a one-off.
"""

from __future__ import annotations

import hashlib
import io
import logging
import os
import queue
import re
import threading
import time
from urllib.parse import urlsplit

import httpx
from PIL import Image, UnidentifiedImageError

_logger = logging.getLogger(__name__)

# Beside data/psn_snapshot_*.json; the server always runs from the repo root
# (the desktop shell sets cwd there too). .gitignore already covers data/.
CACHE_DIR = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", "data", "artwork"))
ROUTE = "/artwork/"

# The queue a render feeds. conftest turns it off: tests must never fetch.
AUTO_DOWNLOAD = True

_NAME_RE = re.compile(r"^[0-9a-f]{32}\.(jpg|png|webp|gif)$")
_MEDIA_TYPES = {"jpg": "image/jpeg", "png": "image/png", "webp": "image/webp", "gif": "image/gif"}
_FORMAT_EXT = {"JPEG": "jpg", "PNG": "png", "WEBP": "webp", "GIF": "gif"}
_MAX_BYTES = 40 * 1024 * 1024  # an animated SGDB hero can be ~20 MB
_TIMEOUT = 30.0
# A gone image. Anything else (timeouts, 429, 5xx) is worth another try.
_PERMANENT_HTTP = {401, 403, 404, 410}
_USER_AGENT = "completed-games-tracker/1.0 (artwork cache)"

_lock = threading.Lock()
_index: dict[str, str] = {}  # key -> file name
_failed: set[str] = set()
_dir_stamp: int | None = None
_checked_at = 0.0
# How stale the in-memory listing may get. The one-off script writes from
# another process; the server notices within this long.
_RECHECK_SECONDS = 5.0

_queue: queue.Queue[str] = queue.Queue()
_queued: set[str] = set()
_worker: threading.Thread | None = None


class _Failed(Exception):
    """A URL that will never give us an image: mark it, don't retry."""


def key_for(url: str) -> str:
    return hashlib.sha256(url.encode("utf-8")).hexdigest()[:32]


def _cacheable(url: str) -> bool:
    return urlsplit(url).scheme in ("http", "https")


def reset() -> None:
    """Forget the listing (tests, after pointing CACHE_DIR elsewhere)."""
    global _dir_stamp, _checked_at
    with _lock:
        _index.clear()
        _failed.clear()
        _queued.clear()
        _dir_stamp = None
        _checked_at = 0.0


def _refresh(force: bool = False) -> None:
    """Re-list the folder if it changed. Cheap: one stat per few seconds."""
    global _dir_stamp, _checked_at
    now = time.monotonic()
    if not force and now - _checked_at < _RECHECK_SECONDS:
        return
    _checked_at = now
    try:
        stamp = os.stat(CACHE_DIR).st_mtime_ns
    except FileNotFoundError:
        with _lock:
            _index.clear()
            _failed.clear()
            _dir_stamp = None
        return
    if stamp == _dir_stamp:
        return
    index: dict[str, str] = {}
    failed: set[str] = set()
    for name in os.listdir(CACHE_DIR):
        stem, _, ext = name.partition(".")
        if ext == "failed":
            failed.add(stem)
        elif _NAME_RE.match(name):
            index[stem] = name
    with _lock:
        _index.clear()
        _index.update(index)
        _failed.clear()
        _failed.update(failed)
        _dir_stamp = stamp


def local_name(url: str) -> str | None:
    """The cached file's name for this URL, or None."""
    _refresh()
    return _index.get(key_for(url))


def is_failed(url: str) -> bool:
    _refresh()
    return key_for(url) in _failed


def serve(url: str | None) -> str | None:
    """The URL a page should use for this image.

    The local copy once it's fully downloaded; until then the remote URL,
    exactly as before, with the URL queued so a later render has it.
    """
    if not url or not _cacheable(url):
        return url
    name = local_name(url)
    if name:
        return ROUTE + name
    if not is_failed(url):
        enqueue(url)
    return url


def path_for(name: str) -> tuple[str, str] | None:
    """(path, media type) for a served name, or None.

    The path is built from the cache's own listing, never from the request:
    the name only selects an entry, and must be exactly that entry's name.
    So a request can reach nothing but files this module wrote -- and pages
    are only ever handed names from the same listing.
    """
    if not _NAME_RE.match(name):
        return None
    _refresh()
    stored = _index.get(name.partition(".")[0])
    if stored is None or stored != name:
        return None
    path = os.path.join(CACHE_DIR, stored)
    if not os.path.isfile(path):
        return None
    return path, _MEDIA_TYPES[stored.rsplit(".", 1)[1]]


def shrink(data: bytes) -> tuple[bytes, str]:
    """(bytes to store, extension). Raises _Failed for a non-image."""
    try:
        im = Image.open(io.BytesIO(data))
        fmt = im.format
        animated = bool(getattr(im, "is_animated", False))
    except (UnidentifiedImageError, OSError, Image.DecompressionBombError) as e:
        raise _Failed(f"not an image: {e}") from e
    ext = _FORMAT_EXT.get(fmt or "")
    if ext is None:
        raise _Failed(f"unsupported image format {fmt}")
    if animated or fmt in ("JPEG", "WEBP"):
        return data, ext
    try:
        alpha = im.mode in ("RGBA", "LA", "PA") or (im.mode == "P" and "transparency" in im.info)
        out = io.BytesIO()
        if alpha:
            im.convert("RGBA").save(out, "WEBP", lossless=True, method=4)
        else:
            im.convert("RGB").save(out, "WEBP", quality=88, method=4)
    except (OSError, ValueError, Image.DecompressionBombError) as e:
        _logger.debug("artcache: kept original, re-encode failed: %s", e)
        return data, ext
    if out.tell() < len(data):
        return out.getvalue(), "webp"
    return data, ext


def _mark_failed(url: str, reason: str) -> None:
    key = key_for(url)
    os.makedirs(CACHE_DIR, exist_ok=True)
    with open(os.path.join(CACHE_DIR, f"{key}.failed"), "w", encoding="utf-8") as f:
        f.write(f"{url}\n{reason}\n")
    with _lock:
        _failed.add(key)


def new_client() -> httpx.Client:
    return httpx.Client(timeout=_TIMEOUT, follow_redirects=True, headers={"User-Agent": _USER_AGENT})


def download(url: str, client: httpx.Client) -> dict:
    """Fetch, shrink and store one URL.

    Returns {"status": "cached"|"exists"|"failed"|"retry", "original": n,
    "stored": n, "reason": str}. Never raises for a bad URL or a network
    error -- the caller is a loop over thousands of them.
    """
    key = key_for(url)
    if local_name(url):
        return {"status": "exists", "original": 0, "stored": 0, "reason": ""}
    try:
        with client.stream("GET", url) as r:
            if r.status_code in _PERMANENT_HTTP:
                raise _Failed(f"HTTP {r.status_code}")
            if r.status_code != 200:
                return {"status": "retry", "original": 0, "stored": 0, "reason": f"HTTP {r.status_code}"}
            chunks, size = [], 0
            for chunk in r.iter_bytes():
                size += len(chunk)
                if size > _MAX_BYTES:
                    raise _Failed(f"larger than {_MAX_BYTES // (1024 * 1024)} MB")
                chunks.append(chunk)
        data = b"".join(chunks)
        body, ext = shrink(data)
    except _Failed as e:
        _mark_failed(url, str(e))
        return {"status": "failed", "original": 0, "stored": 0, "reason": str(e)}
    except httpx.HTTPError as e:
        return {"status": "retry", "original": 0, "stored": 0, "reason": type(e).__name__}

    os.makedirs(CACHE_DIR, exist_ok=True)
    name = f"{key}.{ext}"
    part = os.path.join(CACHE_DIR, f"{name}.part")
    with open(part, "wb") as f:
        f.write(body)
    os.replace(part, os.path.join(CACHE_DIR, name))
    stale_marker = os.path.join(CACHE_DIR, f"{key}.failed")
    if os.path.exists(stale_marker):
        os.remove(stale_marker)
    with _lock:
        _index[key] = name
        _failed.discard(key)
    return {"status": "cached", "original": len(data), "stored": len(body), "reason": ""}


def enqueue(url: str) -> None:
    """Queue a URL for the background downloader (deduplicated)."""
    global _worker
    if not AUTO_DOWNLOAD:
        return
    with _lock:
        if url in _queued:
            return
        _queued.add(url)
        if _worker is None or not _worker.is_alive():
            _worker = threading.Thread(target=_drain, name="artcache", daemon=True)
            _worker.start()
    _queue.put(url)


def _drain() -> None:
    """One gentle downloader for art seen on pages: one at a time, a short
    pause between. A grid page queues its tiles; they arrive over seconds,
    and the next visit is local. Touches no database, so it never competes
    with the SQLite writer."""
    with new_client() as client:
        while True:
            url = _queue.get()
            try:
                result = download(url, client)
                if result["status"] == "retry":
                    _logger.debug("artcache: will retry %s (%s)", url, result["reason"])
            except Exception:
                _logger.exception("artcache: download crashed for %s", url)
            finally:
                with _lock:
                    _queued.discard(url)
            time.sleep(0.2)
