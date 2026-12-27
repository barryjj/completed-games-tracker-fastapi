# pyright: reportOptionalSubscript=false, reportOptionalMemberAccess=false
"""The local artwork cache (#142): download, shrink, serve, fall back."""

import io
import os
import re
import sqlite3
import sys

import httpx
import pytest
from PIL import Image

from backend import artcache, models

COVER = "https://cdn.example.test/grid/abc.png"


@pytest.fixture
def cache_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(artcache, "CACHE_DIR", str(tmp_path / "artwork"))
    artcache.reset()
    yield tmp_path / "artwork"
    artcache.reset()


def _png(size=(300, 450), alpha=False, noise=True) -> bytes:
    mode = "RGBA" if alpha else "RGB"
    im = Image.new(mode, size, (40, 90, 160, 128) if alpha else (40, 90, 160))
    if noise:
        # Photo-like content, so the PNG is big the way SGDB grids are.
        im = Image.effect_noise(size, 60).convert(mode).resize(size)
        im = Image.blend(im, Image.new(mode, size, (40, 90, 160, 200) if alpha else (40, 90, 160)), 0.5)
    out = io.BytesIO()
    im.save(out, "PNG")
    return out.getvalue()


def _jpeg() -> bytes:
    out = io.BytesIO()
    Image.new("RGB", (460, 215), (10, 20, 30)).save(out, "JPEG", quality=90)
    return out.getvalue()


def _animated_webp() -> bytes:
    frames = [Image.new("RGB", (64, 64), (i * 40, 0, 0)) for i in range(4)]
    out = io.BytesIO()
    frames[0].save(out, "WEBP", save_all=True, append_images=frames[1:], duration=80)
    return out.getvalue()


def _client(routes: dict) -> httpx.Client:
    def handler(request: httpx.Request) -> httpx.Response:
        status, body = routes.get(str(request.url), (404, b""))
        return httpx.Response(status, content=body)

    return httpx.Client(transport=httpx.MockTransport(handler))


def test_a_still_png_is_stored_as_smaller_webp_and_served_locally(cache_dir):
    png = _png()
    res = artcache.download(COVER, _client({COVER: (200, png)}))
    assert res["status"] == "cached"
    assert res["stored"] < res["original"] == len(png)
    name = artcache.local_name(COVER)
    assert name == artcache.key_for(COVER) + ".webp"
    assert artcache.serve(COVER) == f"/artwork/{name}"
    assert Image.open(cache_dir / name).format == "WEBP"
    # Never a half-written file left behind.
    assert not [p for p in os.listdir(cache_dir) if p.endswith(".part")]


def test_transparency_survives_and_jpeg_and_animation_are_kept_as_they_came(cache_dir):
    logo, _ = artcache.shrink(_png(size=(400, 150), alpha=True))
    im = Image.open(io.BytesIO(logo))
    assert im.format == "WEBP" and im.mode == "RGBA"

    jpeg = _jpeg()
    assert artcache.shrink(jpeg) == (jpeg, "jpg")

    anim = _animated_webp()
    assert artcache.shrink(anim) == (anim, "webp")


def test_shrinking_never_makes_a_file_bigger(cache_dir, monkeypatch):
    for data in (_png(), _png(size=(8, 8), noise=False), _png(alpha=True), _jpeg(), _animated_webp()):
        body, _ = artcache.shrink(data)
        assert len(body) <= len(data)
    # When the WebP comes out bigger, the original is what's kept.
    flat = _png(size=(8, 8), noise=False)
    real_save = Image.Image.save

    def padded_save(self, fp, *a, **kw):
        real_save(self, fp, *a, **kw)
        fp.write(b"\0" * 10_000)

    monkeypatch.setattr(Image.Image, "save", padded_save)
    assert artcache.shrink(flat) == (flat, "png")


def test_gone_and_non_image_urls_are_marked_but_network_trouble_is_retried(cache_dir):
    gone, junk, busy = (f"https://cdn.example.test/{n}" for n in ("gone.png", "page.png", "busy.png"))
    client = _client({gone: (404, b""), junk: (200, b"<html>nope</html>"), busy: (503, b"")})
    assert artcache.download(gone, client)["status"] == "failed"
    assert artcache.download(junk, client)["status"] == "failed"
    assert artcache.download(busy, client)["status"] == "retry"
    assert artcache.is_failed(gone) and artcache.is_failed(junk)
    assert not artcache.is_failed(busy)
    # A marked URL is shown remote and not queued again on every render.
    queued = []
    artcache.AUTO_DOWNLOAD = True
    orig = artcache._queue.put
    try:
        artcache._queue.put = queued.append  # pyright: ignore[reportAttributeAccessIssue] -- don't start real downloads
        artcache._worker = type("W", (), {"is_alive": lambda self: True})()
        assert artcache.serve(gone) == gone
        assert artcache.serve(busy) == busy
    finally:
        artcache._queue.put = orig
        artcache._worker = None
        artcache.AUTO_DOWNLOAD = False
    assert queued == [busy]


def test_files_from_another_process_are_noticed(cache_dir, monkeypatch):
    """The one-off script writes from its own process; the server's listing
    picks the files up without a restart."""
    assert artcache.serve(COVER) == COVER
    os.makedirs(cache_dir, exist_ok=True)
    name = artcache.key_for(COVER) + ".jpg"
    (cache_dir / name).write_bytes(_jpeg())
    monkeypatch.setattr(artcache, "_RECHECK_SECONDS", 0.0)
    assert artcache.serve(COVER) == f"/artwork/{name}"


def test_only_web_urls_are_cached(cache_dir):
    assert artcache.serve(None) is None
    assert artcache.serve("") == ""
    assert artcache.serve("/uploads/mine.png") == "/uploads/mine.png"


def test_artwork_route_serves_forever_cacheable_files_and_nothing_else(client, cache_dir):
    artcache.download(COVER, _client({COVER: (200, _png())}))
    name = artcache.local_name(COVER)
    r = client.get(f"/artwork/{name}")
    assert r.status_code == 200
    assert r.headers["content-type"] == "image/webp"
    assert "immutable" in r.headers["cache-control"] and "max-age=31536000" in r.headers["cache-control"]
    for bad in ("..%2Fapp.db", "abc.webp", name.replace(".webp", ".exe"), "0" * 32 + ".png", name.replace(".webp", ".png")):
        assert client.get(f"/artwork/{bad}").status_code == 404, bad


def _entry_with_cover(db_session, url):
    user = models.User(name="u", username="u", api_token="t")
    game = models.Game(title="Celeste")
    db_session.add_all([user, game])
    db_session.flush()
    release = models.GameRelease(game_id=game.id, platform="Steam", source="steam", external_id="504230")
    db_session.add(release)
    db_session.flush()
    db_session.add(models.GameArtwork(release_id=release.id, artwork_type="cover_v", source="steam", url=url, is_valid=True))
    entry = models.UserLibraryEntry(user_id=user.id, release_id=release.id)
    db_session.add(entry)
    db_session.commit()
    db_session.refresh(entry)
    return entry


def test_covers_switch_to_the_local_copy_once_cached(db_session, cache_dir):
    from backend.pages_common import _grid_cover_url

    entry = _entry_with_cover(db_session, COVER)
    assert _grid_cover_url(entry, "grid_v") == COVER
    artcache.download(COVER, _client({COVER: (200, _png())}))
    assert _grid_cover_url(entry, "grid_v") == f"/artwork/{artcache.local_name(COVER)}"


def test_one_off_script_collects_each_shown_url_once_covers_first(tmp_path):
    db = tmp_path / "art.db"
    con = sqlite3.connect(db)
    con.executescript(
        """
        CREATE TABLE user_artwork (url TEXT, artwork_type TEXT);
        CREATE TABLE game_artwork (url TEXT, artwork_type TEXT, is_valid INTEGER);
        INSERT INTO user_artwork VALUES ('https://x/logo.png', 'logo'), ('https://x/both.png', 'hero'),
                                        ('/uploads/mine.png', 'cover_v'), (NULL, 'hero');
        INSERT INTO game_artwork VALUES ('https://x/cover.jpg', 'cover_v', 1), ('https://x/both.png', 'cover_h', 1),
                                        ('https://x/broken.jpg', 'cover_v', 0);
        """
    )
    con.commit()
    con.close()
    sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))
    try:
        import cache_artwork  # pyright: ignore[reportMissingImports] -- scripts/, put on sys.path above
    finally:
        sys.path.pop(0)
    assert cache_artwork.collect(str(db), None) == ["https://x/cover.jpg", "https://x/both.png", "https://x/logo.png"]
    assert cache_artwork.collect(str(db), {"logo"}) == ["https://x/logo.png"]
    # Each site is its own queue, in order, so a slow one can't hold up the rest.
    groups = cache_artwork.by_host(["https://a/1", "https://b/1", "https://a/2", "https://b/2", "https://c/1"])
    assert {h: list(q) for h, q in groups.items()} == {
        "a": ["https://a/1", "https://a/2"],
        "b": ["https://b/1", "https://b/2"],
        "c": ["https://c/1"],
    }


def _sized_client(routes: dict, declare: bool = True) -> httpx.Client:
    """Like _client, but can leave out Content-Length (as some servers do)."""

    def handler(request: httpx.Request) -> httpx.Response:
        status, body = routes.get(str(request.url), (404, b""))
        if declare:
            return httpx.Response(status, content=body)
        return httpx.Response(status, stream=httpx.ByteStream(body), headers={"Transfer-Encoding": "chunked"})

    return httpx.Client(transport=httpx.MockTransport(handler))


def test_large_only_skips_small_files_and_keeps_big_ones(cache_dir):
    small_url, big_url, quiet_url = (f"https://cdn.example.test/{n}" for n in ("small.jpg", "big.png", "quiet.jpg"))
    small, big = _jpeg(), _png(size=(900, 1350))
    assert len(small) < artcache.LARGE_BYTES <= len(big)
    artcache.set_mode("large")
    assert artcache.get_mode() == "large"

    assert artcache.download(small_url, _client({small_url: (200, small)}))["status"] == "small"
    assert artcache.download(big_url, _client({big_url: (200, big)}))["status"] == "cached"
    # No size header: read, then dropped for being small.
    assert artcache.download(quiet_url, _sized_client({quiet_url: (200, small)}, declare=False))["status"] == "small"
    assert artcache.is_small(small_url) and artcache.is_small(quiet_url)

    # A skipped small file isn't queued again on every render...
    queued = []
    artcache.AUTO_DOWNLOAD = True
    orig = artcache._queue.put
    try:
        artcache._queue.put = queued.append  # pyright: ignore[reportAttributeAccessIssue]
        artcache._worker = type("W", (), {"is_alive": lambda self: True})()
        assert artcache.serve(small_url) == small_url
        assert queued == []
        # ...until the setting goes back to everything.
        artcache.set_mode("all")
        assert artcache.serve(small_url) == small_url
        assert queued == [small_url]
    finally:
        artcache._queue.put = orig
        artcache._worker = None
        artcache.AUTO_DOWNLOAD = False
    assert artcache.download(small_url, _client({small_url: (200, small)}))["status"] == "cached"
    assert not artcache.is_small(small_url)


def test_off_serves_remote_urls_and_fetches_nothing(cache_dir):
    artcache.download(COVER, _client({COVER: (200, _png())}))
    assert artcache.serve(COVER).startswith("/artwork/")
    artcache.set_mode("off")
    assert artcache.serve(COVER) == COVER
    other = "https://cdn.example.test/other.png"
    assert artcache.download(other, _client({other: (200, _png())}))["status"] == "off"
    assert not artcache.local_name(other)
    # The setting survives a restart (a fresh listing) and lives outside the
    # folder, so Clear can't take it.
    artcache.reset()
    assert artcache.get_mode() == "off"
    assert not (cache_dir / "artcache.json").exists()


def test_clear_and_retry_failed_touch_only_their_own_files(cache_dir):
    gone = "https://cdn.example.test/gone.png"
    artcache.download(COVER, _client({COVER: (200, _png())}))
    artcache.download(gone, _client({}))
    (cache_dir / "notes.txt").write_text("not ours")
    s = artcache.stats()
    assert (s["files"], s["failed"]) == (1, 1) and s["bytes"] > 0

    assert artcache.retry_failed() == 1
    assert not artcache.is_failed(gone) and artcache.local_name(COVER)

    artcache.download(gone, _client({}))
    assert artcache.clear() == 2
    assert artcache.serve(COVER) == COVER
    assert sorted(os.listdir(cache_dir)) == ["notes.txt"]
    assert artcache.stats()["files"] == 0


def test_human_size():
    assert artcache.human_size(512) == "512 B"
    assert artcache.human_size(2048) == "2 KB"
    assert artcache.human_size(7.6 * 1024**3) == "7.6 GB"


def test_settings_artwork_section_holds_the_whole_cache(client, cache_dir):
    """The setting, its numbers, Clear and Retry all live in Settings ->
    Artwork: upkeep on a setting, not something you do to the library, so
    none of it is on Tools."""
    from backend.test_pages import _signup_and_login

    _signup_and_login(client)
    page = client.get("/settings?section=artwork").text
    assert 'data-section="artwork"' in page and 'id="section-artwork"' in page
    # Default: on, Everything; the choice is live (not greyed out).
    assert re.search(r'id="art-cache-enabled"\s+checked', page)
    assert re.search(r'id="art-cache-scope-all"[^>]*\bchecked', page)
    assert not re.search(r'id="art-cache-scope-large"[^>]*\bchecked', page)
    assert "Every image a page shows." in page
    assert not re.search(r'id="art-cache-scope"[^>]*disabled', page)
    assert 'hx-get="/settings/artwork-cache/stats"' in page
    assert "artwork-cache" not in client.get("/tools").text

    def save(**form):
        r = client.post("/settings/artwork-cache", data=form)
        assert r.status_code == 200
        return r

    assert "large files only" in save(enabled="on", scope="large").text
    assert artcache.get_mode() == "large"
    # Off: the greyed-out choice doesn't post, and off wins whatever it holds.
    assert "cache off" in save().text
    assert artcache.get_mode() == "off"
    page = client.get("/settings?section=artwork").text
    assert re.search(r'id="art-cache-scope"[^>]*disabled', page)
    save(enabled="on", scope="all")
    assert artcache.get_mode() == "all"

    artcache.download(COVER, _client({COVER: (200, _png(size=(900, 1350)))}))
    numbers = client.get("/settings/artwork-cache/stats").text
    assert "On disk" in numbers and "Images" in numbers
    # Retry sits beside the Failed count, and only when there's something to retry.
    assert "retry-failed" not in numbers and "retry-failed" not in page

    r = client.post("/settings/artwork-cache/clear")
    assert r.status_code == 200 and r.headers["HX-Trigger"] == "cgt-artcache-changed"
    assert "(1 file)" in r.text and not artcache.local_name(COVER)
    r = client.post("/settings/artwork-cache/retry-failed")
    assert r.status_code == 200 and r.headers["HX-Trigger"] == "cgt-artcache-changed"
    assert "No failed images" in r.text
    gone = "https://cdn2.steamgriddb.com/grid/gone.png"
    artcache.download(gone, _client({gone: (404, b"")}))
    assert "retry-failed" in client.get("/settings/artwork-cache/stats").text


def test_real_images_pillow_refuses_are_kept_as_they_came(cache_dir, monkeypatch):
    """From the first full run: logos too big for Pillow to open safely, and a
    grid whose embedded metadata Pillow rejects. Browsers show both; they're
    stored untouched instead of failing."""
    # A PNG Pillow can't parse past its signature.
    odd_png = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64
    assert artcache.shrink(odd_png) == (odd_png, "png")
    # Too many pixels to open: refused as a possible decompression bomb.
    png = _png(size=(300, 450))
    monkeypatch.setattr(Image, "MAX_IMAGE_PIXELS", 1000)
    assert artcache.shrink(png) == (png, "png")
    monkeypatch.undo()
    # Opens, but too big to decode for a re-encode.
    monkeypatch.setattr(artcache, "_REENCODE_MAX_PIXELS", 1000)
    assert artcache.shrink(png) == (png, "png")
    # Something that isn't an image at all still fails.
    with pytest.raises(artcache._Failed):
        artcache.shrink(b"<html>not found</html>")


def test_the_size_cap_fits_big_animated_art_but_still_stops_runaways(cache_dir, monkeypatch):
    assert artcache._MAX_BYTES >= 200 * 1024 * 1024
    monkeypatch.setattr(artcache, "_MAX_BYTES", 1000)
    url = "https://cdn.example.test/huge.webp"
    res = artcache.download(url, _client({url: (200, _animated_webp() + b"\0" * 2000)}))
    assert res["status"] == "failed" and "larger than" in res["reason"]


def test_covers_asked_for_together_all_wait_for_the_first_listing(cache_dir, monkeypatch):
    """Right after a start, every thread but the one listing the folder was
    told its cover wasn't saved: half a mosaic came out blank."""
    import time
    from concurrent.futures import ThreadPoolExecutor

    urls = [f"https://x/{n}.jpg" for n in range(8)]
    os.makedirs(artcache.CACHE_DIR, exist_ok=True)
    for u in urls:
        with open(os.path.join(artcache.CACHE_DIR, f"{artcache.key_for(u)}.jpg"), "wb") as f:
            f.write(b"x")
    artcache.reset()
    real = os.listdir

    def slow(path):
        time.sleep(0.1)
        return real(path)

    monkeypatch.setattr(artcache.os, "listdir", slow)
    with ThreadPoolExecutor(8) as pool:
        assert all(pool.map(artcache.local_name, urls))


def test_read_gives_bytes_saved_or_fetched(cache_dir, monkeypatch):
    url = "https://x/a.png"
    png = io.BytesIO()
    Image.new("RGB", (4, 4), "red").save(png, "PNG")
    client = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200, content=png.getvalue())))
    artcache.set_mode("off")
    assert artcache.read(url, client) == png.getvalue() and artcache.local_name(url) is None
    artcache.set_mode("all")
    assert artcache.read(url, client) and artcache.local_name(url)
    assert artcache.read("/static/x.png", client) is None
