# pyright: reportOptionalSubscript=false, reportOptionalMemberAccess=false
"""The mosaic of completed games (#137)."""

import datetime
import io

import pytest
from PIL import Image

from backend import artcache, models, mosaic, pages_completions
from backend.test_pages import _add_game, _signup_and_login

YEAR = datetime.date.today().year
COLOURS = {"a": (200, 30, 30), "b": (30, 200, 30), "c": (30, 30, 200)}


@pytest.fixture()
def art(monkeypatch):
    """Covers by URL, with no cache folder and no network."""
    asked = []

    def read(url, client):
        asked.append(url)
        name = url.rsplit("/", 1)[1]
        if name not in COLOURS:
            return b"not an image" if name == "broken" else None
        out = io.BytesIO()
        Image.new("RGB", (60, 90), COLOURS[name]).save(out, "PNG")
        return out.getvalue()

    monkeypatch.setattr(artcache, "read", read)
    mosaic._thumb.cache_clear()
    yield asked
    mosaic._thumb.cache_clear()


def _covers(*names):
    return [mosaic.Cover(n, (f"https://x/{n}",)) for n in names]


def _near(pixel, colour):
    return all(abs(p - c) < 12 for p, c in zip(pixel, colour, strict=True))


def test_suggested_rows():
    assert mosaic.suggested_per_row(48, "v") == 12
    assert mosaic.suggested_per_row(48, "h") == 6
    assert mosaic.suggested_per_row(1, "v") == 1
    assert 12 in mosaic.even_rows(48, "v")
    assert mosaic.even_rows(47, "v") == [] == mosaic.even_rows(695, "v")


@pytest.mark.parametrize("count", [1, 2, 47, 49, 743, 5000])
@pytest.mark.parametrize("shape", ["v", "h"])
@pytest.mark.parametrize("per_row", [0, 1, 7, 40])
@pytest.mark.parametrize("gap", [0, 32, mosaic.MAX_GAP])
def test_layout_holds_every_cover_and_stays_a_sane_size(count, shape, per_row, gap):
    plan = mosaic.layout(count, shape, per_row, mosaic.SIZES["high"], True, gap)
    assert (plan.rows - 1) * plan.per_row + plan.last_row == count
    assert 1 <= plan.last_row <= plan.per_row
    assert plan.width <= 4800 and plan.height < 17_000 and plan.width * plan.height < 70_000_000


def test_render_order_and_title(art):
    plan = mosaic.layout(3, "v", 2, 200, True)
    im = mosaic.render(_covers("a", "b", "c"), plan, "2026")
    assert im.size == (200, plan.strip_h + 300)
    top = plan.strip_h
    assert _near(im.getpixel((50, top + 75)), COLOURS["a"])
    assert _near(im.getpixel((150, top + 75)), COLOURS["b"])
    assert _near(im.getpixel((50, top + 225)), COLOURS["c"])  # a short row starts on the left
    assert _near(im.getpixel((150, top + 225)), (17, 17, 27))
    assert len(im.crop((0, 0, 200, top)).getcolors() or []) > 1  # something is written


@pytest.mark.parametrize(("align", "x"), [("left", 0), ("center", 100), ("right", 200)])
def test_a_short_last_row_goes_where_asked(align, x):
    plan = mosaic.layout(4, "v", 3, 300, False, align=align)
    assert plan.position(3) == (x, 150)
    assert plan.position(2) == (200, 0)  # a full row never moves
    assert mosaic.layout(3, "v", 3, 300, False, align=align).position(0) == (0, 0)


def test_gap_goes_between_and_around(art):
    plan = mosaic.layout(4, "v", 2, 400, False, gap=17)  # a tenth of a cover
    assert plan.gap == int(plan.tile_w / 10) and plan.width <= 400
    im = mosaic.render(_covers("a", "b", "c", "a"), plan)
    between = plan.gap + plan.tile_w + plan.gap // 2
    for spot in ((plan.gap // 2, 90), (between, 90), (90, plan.gap // 2), (plan.width - 2, 90)):
        assert _near(im.getpixel(spot), (17, 17, 27))
    assert _near(im.getpixel((plan.gap + 5, plan.gap + 5)), COLOURS["a"])


def test_borders_round_the_corners_and_draw_an_edge(art):
    plain = mosaic.render(_covers("a"), mosaic.layout(1, "v", 1, 510, False))
    im = mosaic.render(_covers("a"), mosaic.layout(1, "v", 1, 510, False, borders=True))
    assert _near(plain.getpixel((0, 0)), COLOURS["a"]) and _near(plain.getpixel((0, 380)), COLOURS["a"])
    assert _near(im.getpixel((0, 0)), (17, 17, 27))
    assert _near(im.getpixel((1, 380)), (69, 71, 90))
    assert _near(im.getpixel((255, 380)), COLOURS["a"])


def test_missing_and_broken_covers_become_titled_tiles(art):
    plan = mosaic.layout(3, "v", 3, 300, False)
    im = mosaic.render(_covers("gone", "broken", "a"), plan)
    assert _near(im.getpixel((3, 3)), (49, 50, 68)) and _near(im.getpixel((103, 3)), (49, 50, 68))
    assert _near(im.getpixel((250, 75)), COLOURS["a"])


def test_a_cover_missing_once_is_tried_again(art, monkeypatch):
    plan, covers, real = mosaic.layout(1, "v", 1, 100, False), _covers("a"), artcache.read
    monkeypatch.setattr(artcache, "read", lambda url, client: None)
    assert _near(mosaic.render(covers, plan, preview=True).getpixel((3, 3)), (49, 50, 68))
    monkeypatch.setattr(artcache, "read", real)
    assert _near(mosaic.render(covers, plan, preview=True).getpixel((3, 3)), COLOURS["a"])


def test_save_never_overwrites(tmp_path):
    assert mosaic.save(b"1", str(tmp_path), "Completed games 2026", "png") == "Completed games 2026.png"
    assert mosaic.save(b"2", str(tmp_path), "Completed games 2026", "png") == "Completed games 2026 (2).png"
    assert (tmp_path / "Completed games 2026.png").read_bytes() == b"1"


def _library(client, db):
    token = _signup_and_login(client)
    user = db.query(models.User).filter_by(api_token=token).first()
    entries = {}
    for title, name, platform, when in (
        ("Alpha", "a", "Steam", datetime.date(YEAR, 1, 1)),
        ("Beta", "b", "PS5", datetime.date(YEAR, 1, 1)),
        ("Old", "c", "Steam", datetime.date(YEAR - 1, 3, 1)),
    ):
        e = entries[title] = _add_game(db, user, title=title, platform=platform)
        db.add(models.GameArtwork(release_id=e.release_id, artwork_type="cover_v", source="steam", url=f"https://x/{name}"))
        db.add(models.Completion(user_id=user.id, library_entry_id=e.id, completed_at=when))
    db.add(models.Completion(user_id=user.id, library_entry_id=entries["Alpha"].id, completed_at=datetime.date(YEAR, 1, 1)))
    db.commit()


def test_info_follows_the_filters_and_counts_a_replay_once(client, db_session, art):
    _library(client, db_session)
    info = client.get("/completions/mosaic").json()
    assert (info["games"], info["repeats"], info["title"]) == (2, 1, f"{YEAR} · 2 games completed")
    info = client.get("/completions/mosaic?range=last_year").json()
    assert (info["games"], info["title"]) == (1, f"{YEAR - 1} · 1 game completed")
    assert client.get("/completions/mosaic?platform=PS5").json()["title"] == f"{YEAR} · PS5 · 1 game completed"
    assert client.get("/completions/mosaic?range=all").json()["title"] == "3 games completed"
    assert client.get("/completions/mosaic?q=nothing").json() == {"games": 0}
    assert art == []  # sizes only: no cover is opened


def test_filters_come_from_the_request_not_the_remembered_ones(client, db_session, art):
    _library(client, db_session)
    client.cookies.set("cgt-completions-remember", "1")
    client.cookies.set("cgt-completions-platform", "PS5")
    assert client.get("/completions/mosaic").json()["games"] == 2


def test_preview_and_save(client, db_session, art, tmp_path, monkeypatch):
    _library(client, db_session)
    monkeypatch.setattr(pages_completions, "DOWNLOADS_DIR", str(tmp_path))
    r = client.get("/completions/mosaic/preview?sort=title_asc")
    assert r.headers["content-type"] == "image/jpeg" and r.headers["cache-control"] == "no-store"
    small = Image.open(io.BytesIO(r.content))
    assert _near(small.getpixel((5, 5)), COLOURS["a"])
    # Alpha's replay is the newest completion, so Alpha leads by date too.
    newest = Image.open(io.BytesIO(client.get("/completions/mosaic/preview").content))
    assert _near(newest.getpixel((5, 5)), COLOURS["a"])
    r = client.post("/completions/mosaic?sort=title_desc&per_row=2&fmt=jpg&size=high")
    assert r.json() == {"name": f"Completed games {YEAR}.jpg"}
    saved = Image.open(tmp_path / r.json()["name"])
    assert saved.format == "JPEG" and saved.size == (1200, 900)  # never larger than the art
    assert _near(saved.getpixel((5, 5)), COLOURS["b"])


def test_the_link_serves_the_image_without_a_session(client, db_session, art, monkeypatch):
    _library(client, db_session)
    link = client.post("/completions/mosaic/link?sort=title_desc&per_row=2&gap=16&borders=1&align=right").json()
    assert link["name"] == f"Completed games {YEAR}.png"
    client.cookies.clear()
    r = client.get(link["url"])
    assert r.headers["content-type"] == "image/png"
    assert r.headers["content-disposition"] == f'attachment; filename="{link["name"]}"'
    im = Image.open(io.BytesIO(r.content))
    assert im.format == "PNG" and _near(im.getpixel((300, 300)), COLOURS["b"])
    assert client.get("/completions/mosaic/file/guess").status_code == 404
    monkeypatch.setattr(pages_completions, "_MOSAIC_LINK_SECONDS", -1)
    assert client.get(link["url"]).status_code == 404


def test_nothing_to_draw_and_bad_options(client, db_session, tmp_path, monkeypatch):
    _library(client, db_session)
    monkeypatch.setattr(pages_completions, "DOWNLOADS_DIR", str(tmp_path / "missing"))
    assert client.get("/completions/mosaic/preview?q=nothing").status_code == 404
    assert client.post("/completions/mosaic?q=nothing").status_code == 404
    assert client.post("/completions/mosaic/link?q=nothing").status_code == 404
    for bad in ("shape=round", "gap=500", "align=top", "size=regular"):
        assert client.get(f"/completions/mosaic?{bad}").status_code == 422
    monkeypatch.setattr(artcache, "read", lambda url, client: None)
    r = client.post("/completions/mosaic")
    assert r.status_code == 500 and "Downloads" in r.json()["detail"]


def test_mosaic_requires_auth(client):
    assert "/login" in client.get("/completions/mosaic", follow_redirects=False).headers["location"]
    assert "/login" in client.post("/completions/mosaic", follow_redirects=False).headers["location"]
    assert "/login" in client.post("/completions/mosaic/link", follow_redirects=False).headers["location"]
