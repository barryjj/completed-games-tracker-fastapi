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

Settings -> Artwork picks what's cached (everything / large files only /
off; see MODES). Tools -> Artwork cache shows its size and can clear it or
retry the failures.
"""

from __future__ import annotations

import hashlib
import io
import json
import logging
import os
import queue
import re
import threading
import time
import warnings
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
# A guard against a runaway download, not a judgement on art: SGDB's animated
# grids and heroes run past 40 MB (26 of them did on the first full run), and
# those are the files that stutter worst without a local copy.
_MAX_BYTES = 200 * 1024 * 1024
# Above this many pixels an image is kept as it came: decoding one to re-encode
# would take hundreds of MB of memory for a file that's already the original.
_REENCODE_MAX_PIXELS = 40_000_000
_TIMEOUT = 30.0
# A gone image. Anything else (timeouts, 429, 5xx) is worth another try.
_PERMANENT_HTTP = {401, 403, 404, 410}
_USER_AGENT = "completed-games-tracker/1.0 (artwork cache)"

# What gets cached, set in Settings -> Artwork. Machine-wide, like the folder
# itself, so it lives in a file beside the folder rather than on a user: two
# users of one machine share one cache. Outside the folder so Clear can't
# take it with the files.
#   all   -- everything a page shows
#   large -- only files of LARGE_BYTES or more: animated art and SGDB's big
#            PNGs, the ones that glitch while they stream in. Steam's ~75 KB
#            JPEGs load fine from Steam and aren't worth the disk.
#   off   -- remote URLs, as before #142. Files already saved stay until
#            cleared, but aren't used.
MODES = ("all", "large", "off")
DEFAULT_MODE = "all"
LARGE_BYTES = 500 * 1024

_lock = threading.Lock()
_refresh_lock = threading.Lock()
_mode: str | None = None
_index: dict[str, str] = {}  # key -> file name
_failed: set[str] = set()
_small: set[str] = set()  # skipped as small under "large"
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
    global _dir_stamp, _checked_at, _mode
    with _lock:
        _index.clear()
        _failed.clear()
        _small.clear()
        _queued.clear()
        _dir_stamp = None
        _checked_at = 0.0
        _mode = None


def _settings_path() -> str:
    return os.path.join(os.path.dirname(CACHE_DIR), "artcache.json")


def _read_mode() -> str:
    try:
        with open(_settings_path(), encoding="utf-8") as f:
            mode = json.load(f).get("mode")
    except (OSError, ValueError, AttributeError):
        return DEFAULT_MODE
    return mode if mode in MODES else DEFAULT_MODE


def get_mode() -> str:
    """The current setting. Re-read with the listing, so a change made in
    another process (or by hand) is picked up within a few seconds."""
    _refresh()
    if _mode is None:
        return _read_mode()
    return _mode


def set_mode(mode: str) -> None:
    global _mode
    if mode not in MODES:
        raise ValueError(f"unknown artwork cache mode {mode!r}")
    path = _settings_path()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path + ".part", "w", encoding="utf-8") as f:
        json.dump({"mode": mode}, f)
    os.replace(path + ".part", path)
    with _lock:
        _mode = mode


def _refresh(force: bool = False) -> None:
    """Re-list the folder if it changed. Cheap: one stat per few seconds.

    One thread lists while the rest wait. They used to carry on with the old
    listing, which right after a start is empty, so covers asked for together
    were all reported missing but the first.
    """
    global _checked_at
    if not force and time.monotonic() - _checked_at < _RECHECK_SECONDS:
        return
    with _refresh_lock:
        if force or time.monotonic() - _checked_at >= _RECHECK_SECONDS:
            _relist()
            _checked_at = time.monotonic()


def _relist() -> None:
    global _dir_stamp, _mode, _index, _failed, _small
    _mode = _read_mode()
    index: dict[str, str] = {}
    failed: set[str] = set()
    small: set[str] = set()
    try:
        stamp = os.stat(CACHE_DIR).st_mtime_ns
    except FileNotFoundError:
        stamp = None
    else:
        if stamp == _dir_stamp:
            return
        for name in os.listdir(CACHE_DIR):
            stem, _, ext = name.partition(".")
            if ext == "failed":
                failed.add(stem)
            elif ext == "small":
                small.add(stem)
            elif _NAME_RE.match(name):
                index[stem] = name
    # Swapped whole, never emptied and refilled: readers don't take the lock.
    with _lock:
        _index, _failed, _small, _dir_stamp = index, failed, small, stamp


def local_name(url: str) -> str | None:
    """The cached file's name for this URL, or None."""
    _refresh()
    return _index.get(key_for(url))


def is_failed(url: str) -> bool:
    _refresh()
    return key_for(url) in _failed


def is_small(url: str) -> bool:
    _refresh()
    return key_for(url) in _small


def serve(url: str | None) -> str | None:
    """The URL a page should use for this image.

    The local copy once it's fully downloaded; until then the remote URL,
    exactly as before, with the URL queued so a later render has it. With
    the cache off, always the remote URL.
    """
    if not url or not _cacheable(url):
        return url
    mode = get_mode()
    if mode == "off":
        return url
    name = local_name(url)
    if name:
        return ROUTE + name
    if is_failed(url) or (mode == "large" and is_small(url)):
        return url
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


def _sniff_ext(data: bytes) -> str | None:
    """The image type from a file's first bytes, without decoding it."""
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if data.startswith(b"\xff\xd8\xff"):
        return "jpg"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    return None


def shrink(data: bytes) -> tuple[bytes, str]:
    """(bytes to store, extension). Raises _Failed for a non-image.

    A file Pillow won't open but whose first bytes say PNG/JPEG/GIF/WebP is
    kept exactly as it came: browsers show it fine. Two real cases from the
    first full run -- SGDB logos of 200-280 million pixels, which Pillow
    refuses as possible "decompression bombs", and a 600x900 grid whose
    embedded Photoshop metadata block Pillow rejects. Huge images that do
    open are kept as they came too, rather than decoded to re-encode.
    """
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", Image.DecompressionBombWarning)
            im = Image.open(io.BytesIO(data))
            fmt = im.format
            animated = bool(getattr(im, "is_animated", False))
    except (UnidentifiedImageError, OSError, ValueError, Image.DecompressionBombError) as e:
        ext = _sniff_ext(data)
        if ext is None:
            raise _Failed(f"not an image: {e}") from e
        _logger.debug("artcache: kept as-is, Pillow refused it: %s", e)
        return data, ext
    ext = _FORMAT_EXT.get(fmt or "")
    if ext is None:
        raise _Failed(f"unsupported image format {fmt}")
    if animated or fmt in ("JPEG", "WEBP") or im.width * im.height > _REENCODE_MAX_PIXELS:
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


class _Small(Exception):
    """Under "large": below LARGE_BYTES, so not worth keeping."""


def _mark(url: str, kind: str, reason: str) -> None:
    """Leave a {key}.failed / {key}.small marker so the URL isn't fetched again."""
    key = key_for(url)
    os.makedirs(CACHE_DIR, exist_ok=True)
    with open(os.path.join(CACHE_DIR, f"{key}.{kind}"), "w", encoding="utf-8") as f:
        f.write(f"{url}\n{reason}\n")
    with _lock:
        (_failed if kind == "failed" else _small).add(key)


def _declared_size(r: httpx.Response) -> int | None:
    try:
        return int(r.headers["content-length"])
    except (KeyError, ValueError):
        return None


def new_client() -> httpx.Client:
    return httpx.Client(timeout=_TIMEOUT, follow_redirects=True, headers={"User-Agent": _USER_AGENT})


def download(url: str, client: httpx.Client) -> dict:
    """Fetch, shrink and store one URL.

    Returns {"status": "cached"|"exists"|"small"|"failed"|"retry"|"off",
    "original": n, "stored": n, "reason": str}. Never raises for a bad URL
    or a network error -- the caller is a loop over thousands of them.

    Under "large", a file the server says is small is left alone before its
    body is read; without a size header it's read, then dropped if small.
    """
    key = key_for(url)
    mode = get_mode()
    if mode == "off":
        return {"status": "off", "original": 0, "stored": 0, "reason": ""}
    if local_name(url):
        return {"status": "exists", "original": 0, "stored": 0, "reason": ""}
    large_only = mode == "large"
    try:
        with client.stream("GET", url) as r:
            if r.status_code in _PERMANENT_HTTP:
                raise _Failed(f"HTTP {r.status_code}")
            if r.status_code != 200:
                return {"status": "retry", "original": 0, "stored": 0, "reason": f"HTTP {r.status_code}"}
            declared = _declared_size(r)
            if large_only and declared is not None and declared < LARGE_BYTES:
                raise _Small(f"{declared} bytes")
            chunks, size = [], 0
            for chunk in r.iter_bytes():
                size += len(chunk)
                if size > _MAX_BYTES:
                    raise _Failed(f"larger than {_MAX_BYTES // (1024 * 1024)} MB")
                chunks.append(chunk)
        data = b"".join(chunks)
        if large_only and len(data) < LARGE_BYTES:
            raise _Small(f"{len(data)} bytes")
        body, ext = shrink(data)
    except _Small as e:
        _mark(url, "small", str(e))
        return {"status": "small", "original": 0, "stored": 0, "reason": str(e)}
    except _Failed as e:
        _mark(url, "failed", str(e))
        return {"status": "failed", "original": 0, "stored": 0, "reason": str(e)}
    except httpx.HTTPError as e:
        return {"status": "retry", "original": 0, "stored": 0, "reason": type(e).__name__}

    os.makedirs(CACHE_DIR, exist_ok=True)
    name = f"{key}.{ext}"
    part = os.path.join(CACHE_DIR, f"{name}.part")
    with open(part, "wb") as f:
        f.write(body)
    os.replace(part, os.path.join(CACHE_DIR, name))
    for kind in ("failed", "small"):
        stale_marker = os.path.join(CACHE_DIR, f"{key}.{kind}")
        if os.path.exists(stale_marker):
            os.remove(stale_marker)
    with _lock:
        _index[key] = name
        _failed.discard(key)
        _small.discard(key)
    return {"status": "cached", "original": len(data), "stored": len(body), "reason": ""}


def read(url: str, client: httpx.Client) -> bytes | None:
    """An image's bytes, for drawing with (the mosaic). From the saved copy,
    saving it first if everything is cached; otherwise fetched and not kept."""
    if not _cacheable(url) or is_failed(url):
        return None
    if local_name(url) is None and get_mode() == "all":
        download(url, client)
    found = path_for(local_name(url) or "")
    try:
        if found:
            with open(found[0], "rb") as f:
                return f.read()
        if get_mode() == "all":
            return None
        chunks, size = [], 0
        with client.stream("GET", url) as r:
            if r.status_code != 200:
                return None
            for chunk in r.iter_bytes():
                size += len(chunk)
                if size > _MAX_BYTES:
                    return None
                chunks.append(chunk)
        return b"".join(chunks)
    except (OSError, httpx.HTTPError) as e:
        _logger.debug("artcache: could not read %s (%s)", url, e)
        return None


# ── Settings / Tools ──────────────────────────────────────────────────────────

_OWN_FILE_RE = re.compile(r"^[0-9a-f]{32}\.(jpg|png|webp|gif|failed|small)(\.part)?$")


def stats() -> dict:
    """Counts for the Tools card. One pass over the folder: ~50k entries
    is a fraction of a second, which is why the card loads it separately."""
    out = {"files": 0, "bytes": 0, "failed": 0, "small": 0, "mode": get_mode()}
    try:
        it = os.scandir(CACHE_DIR)
    except FileNotFoundError:
        return out
    with it:
        for e in it:
            if e.name.endswith(".failed"):
                out["failed"] += 1
            elif e.name.endswith(".small"):
                out["small"] += 1
            elif _NAME_RE.match(e.name):
                out["files"] += 1
                out["bytes"] += e.stat().st_size
    return out


def human_size(n: float) -> str:
    """1,234,567,890 -> "1.1 GB" (binary units, one decimal from MB up)."""
    if n < 1024:
        return f"{int(n)} B"
    for unit in ("KB", "MB", "GB", "TB"):
        n /= 1024
        if n < 1024 or unit == "TB":
            return f"{n:.0f} {unit}" if unit == "KB" else f"{n:.1f} {unit}"
    return f"{n:.1f} TB"


def _remove(predicate) -> int:
    """Delete this module's own files that match; nothing else in the folder."""
    removed = 0
    try:
        names = os.listdir(CACHE_DIR)
    except FileNotFoundError:
        return 0
    for name in names:
        if _OWN_FILE_RE.match(name) and predicate(name):
            try:
                os.remove(os.path.join(CACHE_DIR, name))
                removed += 1
            except FileNotFoundError:
                pass
    with _lock:
        _queued.clear()
    _refresh(force=True)
    return removed


def clear() -> int:
    """Delete every cached file and marker. Pages fall back to remote URLs
    and refill the cache as they're viewed (unless it's off)."""
    return _remove(lambda name: True)


def retry_failed() -> int:
    """Drop the failure markers, so those URLs are tried again."""
    return _remove(lambda name: name.endswith(".failed"))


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
