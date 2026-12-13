"""The local artwork cache (#142): download, shrink, serve, fall back."""

import io
import os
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
    assert artcache.serve(COVER) == "/artwork/" + name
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
    try:
        orig = artcache._queue.put
        artcache._queue.put = queued.append  # don't start real downloads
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
    assert artcache.serve(COVER) == "/artwork/" + name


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
    assert _grid_cover_url(entry, "grid_v") == "/artwork/" + artcache.local_name(COVER)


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
        import cache_artwork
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
