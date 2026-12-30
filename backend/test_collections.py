# pyright: reportOptionalSubscript=false, reportOptionalMemberAccess=false
"""Collections: who is in which one, and adding the games in one (#153, #235)."""

import datetime
import html as html_lib
import json
import os
import re
import sqlite3

import httpx
import pytest
from alembic.config import Config
from alembic.operations import Operations
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory

from backend import igdb, importer, match_review, models, pages_collections, pages_common
from backend import steamgriddb as sgdb
from backend.test_pages import _signup_and_login

STEAM_PC, LINUX, PS3, PS4, NES, FAMICOM, ARCADE = 6, 3, 9, 48, 18, 99, 52
DAY = 24 * 60 * 60


@pytest.fixture
def user(client, db_session):
    token = _signup_and_login(client)
    user = db_session.query(models.User).filter_by(api_token=token).first()
    user.twitch_client_id = user.twitch_client_secret = "x"
    for name, display, number in [
        ("Steam", None, None),
        ("PlayStation 3", "PS3", PS3),
        ("PlayStation 4", "PS4", PS4),
        ("Nintendo Entertainment System", "NES", NES),
        ("Family Computer", "Famicom", FAMICOM),
        ("Arcade", None, ARCADE),
    ]:
        if db_session.query(models.Platform).filter_by(name=name).first() is None:
            db_session.add(models.Platform(name=name, display_name=display, igdb_id=number))
    db_session.commit()
    return user


@pytest.fixture
def fake_igdb(monkeypatch):
    """IGDB as three dicts; anything saved after an add is skipped."""

    class Fake:
        contents: dict[int, list[dict]] = {}
        apps: dict[str, set[int]] = {}
        asked: list = []

    Fake.contents, Fake.apps, Fake.asked = {}, {}, []
    everything = lambda: {g["id"]: g for games in Fake.contents.values() for g in games}  # noqa: E731
    monkeypatch.setattr(igdb, "games_in_collection", lambda c, s, i: Fake.contents.get(i, []))
    monkeypatch.setattr(igdb, "games_by_id", lambda c, s, ids: [everything()[i] for i in ids if i in everything()])

    def for_apps(c, s, apps):
        Fake.asked.append(apps)
        return {a: Fake.apps[a] for a in apps if a in Fake.apps}

    monkeypatch.setattr(igdb, "ids_for_steam_apps", for_apps)
    monkeypatch.setattr(igdb, "save_new_games", lambda *a: None)
    monkeypatch.setattr(igdb, "search_games", lambda *a: [])
    return Fake


def game(number, name, kind, year, *platforms):
    """An IGDB game; platforms as (id, days after the first release)."""
    return {
        "id": number,
        "name": name,
        "game_type": kind,
        "year": year,
        "cover_url": None,
        "platforms": [(p, 1_000_000_000 + days * DAY) for p, days in platforms],
    }


def own(db, user, title, platform="Steam", source="manual", app=None, igdb_id=None, **flags):
    g = db.query(models.Game).filter_by(igdb_id=igdb_id).first() if igdb_id else None
    if g is None:
        g = models.Game(title=title, igdb_id=igdb_id, **flags)
        db.add(g)
        db.flush()
    row = db.query(models.Platform).filter((models.Platform.name == platform) | (models.Platform.display_name == platform)).first()
    release = models.GameRelease(game_id=g.id, platform=platform, platform_id=row.id, source=source, external_id=app)
    db.add(release)
    db.flush()
    entry = models.UserLibraryEntry(user_id=user.id, release_id=release.id, import_source="manual")
    db.add(entry)
    db.commit()
    return entry


DMC = [
    game(222654, "Devil May Cry", 9, 2012, (PS3, 0), (STEAM_PC, 2000)),
    game(222655, "Devil May Cry 2", 9, 2012, (PS3, 0), (STEAM_PC, 2000)),
    game(222656, "Devil May Cry 3: Dante's Awakening - Special Edition", 9, 2012, (PS3, 0), (STEAM_PC, 2000)),
]


@pytest.fixture
def dmc(db_session, user, fake_igdb):
    fake_igdb.contents[20734] = DMC
    fake_igdb.apps["631510"] = {20734}
    return own(db_session, user, "Devil May Cry HD Collection", source="steam", app="631510", is_collection=True)


def offered(client, entry):
    """What the popup lists: name -> (where it began, ticked, pick, row)."""
    html = client.get(f"/library/entries/{entry.id}/collection-games").text
    rows = {}
    for block in re.split(r'(?=<div class="cgt-coll-row" data-pick)', html.split("Something missing?")[0])[1:]:
        raw = re.search(r'data-pick="([^"]*)"', block).group(1)
        pick = json.loads(html_lib.unescape(raw))
        was = re.search(r'</span> <small class="text-secondary ms-1">([^<]*)', block)
        rows[pick["name"]] = (was and was.group(1), "checked" in block.split("aria-label")[1].split(">")[0], pick, block)
    return html, rows


def add(client, entry, *rows):
    return client.post(f"/library/entries/{entry.id}/collection-games", data={"pick": [json.dumps(r[2]) for r in rows]})


# --- what the popup offers ---


def test_only_missing_games_are_offered(client, db_session, user, dmc):
    have = own(db_session, user, DMC[2]["name"], igdb_id=222656)
    dmc.members.append(have)
    db_session.commit()
    html, rows = offered(client, dmc)
    assert {n: r[1] for n, r in rows.items()} == {"Devil May Cry": True, "Devil May Cry 2": True}
    assert "IGDB lists 3 games. You already have 1." in html and "added to your library on" in html and "<select" not in html
    assert db_session.query(models.Game).count() == 2, "looking adds nothing"


def test_a_standalone_game_with_a_similar_name_is_not_the_one_in_the_collection(client, db_session, user, dmc, fake_igdb):
    own(db_session, user, "Devil May Cry 3: Special Edition", source="steam", app="6550")
    fake_igdb.apps["6550"] = {20545}
    _, rows = offered(client, dmc)
    _, ticked, pick, block = rows[DMC[2]["name"]]
    assert (ticked, pick["entry_id"]) == (True, None) and "You have" not in block
    assert ["6550"] in fake_igdb.asked, "it was checked, not missed"


def test_when_igdb_cannot_say_the_row_notes_it_and_starts_unticked(client, db_session, user, dmc):
    own(db_session, user, "Devil May Cry 3: Special Edition", source="steam", app="6550")
    _, rows = offered(client, dmc)
    _, ticked, pick, block = rows[DMC[2]["name"]]
    assert not ticked and pick["entry_id"] is None and "left alone" in block
    assert rows["Devil May Cry"][1], "only the doubtful one"


def test_the_same_steam_app_is_linked_not_copied(client, db_session, user, dmc, fake_igdb):
    mine = own(db_session, user, "Devil May Cry", source="steam", app="77")
    fake_igdb.apps["77"] = {222654}
    _, rows = offered(client, dmc)
    assert rows["Devil May Cry"][2]["entry_id"] == mine.id
    before = db_session.query(models.UserLibraryEntry).count()
    assert add(client, dmc, rows["Devil May Cry"]).json() == {"added": 0, "linked": 1, "dlc": 0, "new": []}
    db_session.expire_all()
    assert [m.id for m in dmc.members] == [mine.id] and db_session.query(models.UserLibraryEntry).count() == before


CONTRA = [
    game(4598, "Contra", 0, 1987, (ARCADE, 0)),
    game(4622, "Super Contra", 0, 1988, (ARCADE, 0), (STEAM_PC, 900)),
    game(186207, "Contra", 11, 1988, (NES, 0)),
    game(186208, "Contra", 11, 1988, (FAMICOM, 0)),
]


def test_three_games_of_one_name_are_told_apart(client, db_session, user, fake_igdb):
    fake_igdb.contents[1] = CONTRA
    box = own(db_session, user, "Contra Anniversary Collection", source="steam", app="1", igdb_id=1, is_collection=True)
    ids = [json.loads(p.replace("&#34;", '"')) for p in re.findall(r'data-pick="([^"]*)"', offered(client, box)[0])]
    assert client.post(f"/library/entries/{box.id}/collection-games", data={"pick": [json.dumps(i) for i in ids[:3]]}).json()["added"] == 3
    html, rows = offered(client, box)
    assert "You already have 3." in html and [r[0] for r in rows.values()] == ["Famicom, 2001"]
    add(client, box, rows["Contra"])
    db_session.expire_all()
    contras = [m for m in box.members if m.title == "Contra"]
    assert len({m.release.game_id for m in contras}) == 3 and {m.release.platform for m in box.members} == {"Steam"}
    offered(client, box)  # fills in where each one began
    # Only the ones that look the same say which they are, everywhere they're listed.
    for url in ("/library?view_mode=list", f"/library/entries/{box.id}/detail"):
        page = client.get(url, headers={"HX-Request": "true"}).text
        assert [page.count(f'ms-1">{p}</small>') for p in ("Arcade", "NES", "Famicom")] == [1, 1, 1], url
    grid = client.get("/library?view_mode=grid_v", headers={"HX-Request": "true"}).text
    assert "Contra (Steam), Famicom" in grid and "Super Contra (Steam)," not in grid
    db_session.add(models.Completion(user_id=user.id, library_entry_id=contras[0].id, completed_at=datetime.date.today()))
    db_session.commit()
    assert 'ms-1">Arcade</small>' in client.get("/completions?view_mode=list", headers={"HX-Request": "true"}).text


# --- adding ---


def test_adding_makes_one_entry_per_game_and_is_safe_to_repeat(client, db_session, user, dmc):
    _, rows = offered(client, dmc)
    picks = [rows["Devil May Cry"], rows["Devil May Cry 2"]]
    done = add(client, dmc, *picks).json()
    assert (done["added"], done["linked"], done["dlc"]) == (2, 0, 0)
    db_session.expire_all()
    assert set(done["new"]) <= {m.id for m in dmc.members} and len(done["new"]) == 2, "the ones to find art for"
    assert add(client, dmc, *picks).json() == {"added": 0, "linked": 2, "dlc": 0, "new": []}
    db_session.expire_all()
    assert sorted((m.title, m.release.platform, m.release.game.igdb_id) for m in dmc.members) == [
        ("Devil May Cry", "Steam", 222654),
        ("Devil May Cry 2", "Steam", 222655),
    ]
    assert not dmc.completions and all(m.release.game.parent_id is None for m in dmc.members)


def test_each_copy_of_a_collection_has_its_own_games(client, db_session, user, dmc, fake_igdb):
    """One game, two entries: the PS3 one was finished in 2012, Steam in 2018."""
    ps3 = own(db_session, user, "Devil May Cry HD Collection PS3", "PS3", igdb_id=20734, is_collection=True)
    for copy in (dmc, ps3):
        add(client, copy, offered(client, copy)[1][DMC[2]["name"]])
    db_session.expire_all()
    (steam_game,), (ps3_game,) = dmc.members, ps3.members
    assert steam_game.release.game_id == ps3_game.release.game_id
    assert (steam_game.release.platform, ps3_game.release.platform) == ("Steam", "PS3")


def test_a_game_can_be_in_two_collections_and_the_pane_links_both(client, db_session, user, fake_igdb):
    first, second = (own(db_session, user, t, is_collection=True) for t in ("Anniversary Collection", "Bigger Collection"))
    sorrow = own(db_session, user, "Dawn of Sorrow", "NES", igdb_id=7)
    pick = (None, True, {"entry_id": sorrow.id})
    for copy in (first, second):
        assert add(client, copy, pick).status_code == 200
    pane = client.get(f"/library/entries/{sorrow.id}/detail").text
    for copy in (first, second):
        assert f'/library/entries/{copy.id}/detail"' in pane
        assert "Games in this collection" in client.get(f"/library/entries/{copy.id}/detail").text
    assert "Games in this collection" not in pane


@pytest.mark.parametrize("bad", ["{", "[]", '{"igdb_id": 222654}', '{"entry_id": 999999}'])
def test_a_bad_pick_adds_nothing_at_all(client, db_session, user, dmc, bad):
    good = offered(client, dmc)[1]["Devil May Cry"]
    data = {"pick": [json.dumps(good[2]), bad]}
    assert client.post(f"/library/entries/{dmc.id}/collection-games", data=data).status_code == 400
    db_session.expire_all()
    assert dmc.members == [] and db_session.query(models.Game).count() == 1


def test_it_works_without_igdb(client, db_session, user, dmc, monkeypatch):
    def down(*a):
        raise httpx.ConnectError("no")

    for name in ("games_in_collection", "search_games"):
        monkeypatch.setattr(igdb, name, down)
    mine = own(db_session, user, "Devil May Cry 4")
    assert "IGDB didn’t answer" in offered(client, dmc)[0]
    assert f'data-key="e{mine.id}"' in client.get(f"/library/entries/{dmc.id}/collection-games/search?q=devil").text
    assert (
        f'"entry_id": {mine.id}'.replace('"', "&#34;")
        in client.get(f"/library/entries/{dmc.id}/collection-games/row?pick_entry_id={mine.id}").text
    )
    user.twitch_client_id = None
    db_session.commit()
    assert "Add your IGDB keys" in offered(client, dmc)[0]


def test_another_users_collection_is_out_of_reach(client, db_session, user, dmc):
    client.cookies.clear()
    _signup_and_login(client, "someone", "else")
    assert client.get(f"/library/entries/{dmc.id}/collection-games").status_code == 404
    assert client.post(f"/library/entries/{dmc.id}/collection-games", data={"pick": "{}"}).status_code == 404


# --- the pane and the forms ---


def test_dlc_and_the_games_in_a_collection_are_separate_lists(client, db_session, user, dmc):
    own(db_session, user, "Theme Stylish!", source="steam", app="9", is_dlc=True, parent_id=dmc.release.game_id)
    pane = client.get(f"/library/entries/{dmc.id}/detail").text
    assert "Games in this collection <" not in pane and "Import games from IGDB</a>" in pane, "empty box left out, menu item stays"
    dmc.members.append(own(db_session, user, "Devil May Cry", igdb_id=222654))
    db_session.commit()
    pane = client.get(f"/library/entries/{dmc.id}/detail").text
    games, dlc = pane.split("Games in this collection <")[1].split(">DLC <")
    assert "Devil May Cry" in games and "Theme Stylish!" not in games and "Theme Stylish!" in dlc


def test_the_edit_form_changes_one_collection_and_keeps_the_rest(client, db_session, user):
    a, b, c = (own(db_session, user, t, is_collection=True) for t in ("A", "B", "C"))
    entry = own(db_session, user, "Game")
    entry.collections = [a, b]
    db_session.commit()

    def save(**data):
        assert client.patch(f"/library/entries/{entry.id}", data={"title": "Game", **data}).status_code == 200
        db_session.expire_all()
        return {x.title for x in entry.collections}

    assert save(parent_game_id=a.release_id) == {"A", "B"}
    assert save(parent_game_id=c.release_id) == {"C", "B"}
    assert save() == set()


def test_adding_by_hand_as_part_of_a_collection(client, db_session, user):
    box = own(db_session, user, "Box", is_collection=True)
    r = client.post("/library/games", data={"title": "New One", "platform": "Steam", "parent_game_id": box.release_id})
    assert r.status_code == 200
    db_session.expire_all()
    assert [m.title for m in box.members] == ["New One"]
    listed = client.get("/library?view=in_collection", headers={"HX-Request": "true"}).text
    assert "New One" in listed and ">Box<" not in listed


# --- the rest of the app still follows the link ---


def test_import_finds_a_game_through_its_collection(client, db_session, user):
    box = own(db_session, user, "Castlevania Anniversary Collection", is_collection=True)
    member = own(db_session, user, "Castlevania II: Simon's Quest", "NES")
    box.members.append(member)
    db_session.commit()
    found = importer._collection_match_entry(db_session, user.id, "Castlevania II: Simon's Quest", "Castlevania Anniversary Collection")
    assert found.id == member.id


def test_merging_a_manual_entry_keeps_its_collections(client, db_session, user):
    box = own(db_session, user, "Box", is_collection=True)
    manual, synced = own(db_session, user, "Game"), own(db_session, user, "Game", source="steam", app="5")
    box.members.append(manual)
    candidate = models.SyncMatchCandidate(
        manual_entry_id=manual.id,
        platform_source="steam",
        external_id="5",
        synced_title="Game",
        match_score=1.0,
        status="pending",
    )
    db_session.add(candidate)
    db_session.commit()
    assert match_review.merge_candidate(db_session, candidate, user)
    db_session.expire_all()
    assert [m.id for m in box.members] == [synced.id]


# --- IGDB's answers ---


def test_igdb_games_are_read_without_dlc_and_oldest_platform_first(monkeypatch):
    answer = [
        {"id": 1, "name": "Game", "game_type": 0, "first_release_date": 90, "platforms": [6, 18, 52],
         "cover": {"url": "//images.igdb.com/igdb/image/upload/t_thumb/a.jpg"},
         "release_dates": [{"platform": 18, "date": 500}, {"platform": 52, "date": 100}, {"platform": 18, "date": 300}, {"platform": 6}]},
        {"id": 2, "name": "Costume", "game_type": 1},
    ]  # fmt: skip
    sent = []
    monkeypatch.setattr(igdb, "get_token", lambda *a: "t")

    def post(url, **kwargs):
        sent.append(kwargs["content"])
        return httpx.Response(200, json=answer, request=httpx.Request("POST", url))

    monkeypatch.setattr(igdb.httpx, "post", post)
    (only,) = igdb.games_in_collection("c", "s", 20734)
    assert only["platforms"] == [(52, 100), (18, 300), (6, None)] and only["year"] == 1970
    assert only["cover_url"] == "https://images.igdb.com/igdb/image/upload/t_cover_small/a.jpg"
    assert "bundles = (20734)" in sent[0]
    assert igdb.games_by_id("c", "s", []) == [] and igdb.ids_for_steam_apps("c", "s", ["x"]) == {} and len(sent) == 1


# --- the migration ---


def _run(connection, step):
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    config = Config()
    config.set_main_option("script_location", os.path.join(root, "alembic"))
    script = ScriptDirectory.from_config(config).get_revision("c7f2a9d4e610").module
    with Operations.context(MigrationContext.configure(connection)):
        getattr(script, step)()


def test_migration_moves_collection_links_and_leaves_dlc(tmp_path):
    from sqlalchemy import create_engine, text

    engine = create_engine(f"sqlite:///{tmp_path / 'm.db'}")
    with engine.begin() as c:
        for ddl in (
            "CREATE TABLE games (id INTEGER PRIMARY KEY, is_dlc BOOLEAN, parent_id INTEGER)",
            "CREATE TABLE game_releases (id INTEGER PRIMARY KEY, game_id INTEGER, platform TEXT)",
            "CREATE TABLE user_library (id INTEGER PRIMARY KEY, user_id INTEGER, release_id INTEGER)",
            # 1: a collection on Steam and PS4. 2: its NES game. 3: its PS4 game.
            # 4: its DLC. 5: a game under a parent nobody owns.
            "INSERT INTO games VALUES (1,0,NULL),(2,0,1),(3,0,1),(4,1,1),(5,0,9),(9,0,NULL)",
            "INSERT INTO game_releases VALUES (11,1,'Steam'),(12,1,'PS4'),(21,2,'NES'),(31,3,'PS4'),(41,4,'Steam'),(51,5,'Steam')",
            "INSERT INTO user_library SELECT id * 10, 1, id FROM game_releases",
        ):
            c.execute(text(ddl))
        _run(c, "upgrade")
        links = sorted(c.execute(text("SELECT collection_entry_id, member_entry_id FROM collection_members")).tuples())
        assert links == [(110, 210), (120, 210), (120, 310)]
        assert dict(c.execute(text("SELECT id, parent_id FROM games")).tuples().all()) == {1: None, 2: None, 3: None, 4: 1, 5: 9, 9: None}
        _run(c, "downgrade")
        assert dict(c.execute(text("SELECT id, parent_id FROM games")).tuples().all()) == {1: None, 2: 1, 3: 1, 4: 1, 5: 9, 9: None}
    names = [r[0] for r in sqlite3.connect(tmp_path / "m.db").execute("SELECT name FROM sqlite_master WHERE type = 'table'")]
    assert "collection_members" not in names


# --- which version, which platform ---

SNES, GBA, GENESIS, PS2, X360, FDS, DOS, APPLE = 19, 24, 29, 8, 12, 51, 13, 75


def later(g, version_of, *older):
    """`g` as a version of the older games, the way games_in_collection says it."""
    chain = [{**g, "version_of": version_of}, *({"version_of": None, **o} for o in older)]
    return {**chain[0], "versions": chain}


@pytest.fixture
def platforms(db_session, user):
    for name, number in [("SNES", SNES), ("GBA", GBA), ("Genesis", GENESIS), ("PS2", PS2), ("Xbox 360", X360), ("PC", STEAM_PC)]:
        db_session.add(models.Platform(name=name, igdb_id=number))
    db_session.commit()


ARIA = game(100, "Castlevania: Aria of Sorrow", 0, 2003, (GBA, 0))
ARIA_PORT = later(game(101, "Castlevania: Aria of Sorrow", 11, 2021, (STEAM_PC, 6600), (PS4, 6600)), 100, ARIA)


def test_a_new_port_of_an_old_game_is_the_old_game(client, db_session, user, platforms, fake_igdb):
    fake_igdb.contents[1] = [ARIA_PORT, game(102, "Haunted Castle Revisited", 8, 2024, (STEAM_PC, 7000))]
    box = own(db_session, user, "Castlevania Advance Collection", igdb_id=1, is_collection=True)
    aria = offered(client, box)[1]["Castlevania: Aria of Sorrow"]
    assert aria[0] == "GBA, 2001" and aria[2]["igdb_id"] == 100, "the GBA game's own page, not the port's"
    add(client, box, aria)
    db_session.expire_all()
    assert box.members[0].release.platform == "Steam", "it's owned and played there"
    assert "You already have 1" in offered(client, box)[0]


def test_an_older_copy_is_left_alone(client, db_session, user, platforms, fake_igdb):
    """Finished on the GBA years before the collection was bought."""
    fake_igdb.contents[1] = [ARIA_PORT]
    old = own(db_session, user, "Castlevania: Aria of Sorrow", "GBA", igdb_id=100)
    done = models.Completion(user_id=user.id, library_entry_id=old.id, completed_at=datetime.date(2007, 3, 1))
    db_session.add(done)
    box = own(db_session, user, "Castlevania Advance Collection", igdb_id=1, is_collection=True)
    _, rows = offered(client, box)
    assert rows["Castlevania: Aria of Sorrow"][2]["entry_id"] is None
    add(client, box, rows["Castlevania: Aria of Sorrow"])
    db_session.expire_all()
    (new,) = box.members
    assert new.release.game_id == old.release.game_id and old.completions == [done] and new.completions == []


def test_the_console_a_whole_collection_is_from(client, db_session, user, platforms, fake_igdb):
    fake_igdb.contents[1] = [
        game(10, "Golden Axe", 0, 1989, (ARCADE, 0), (GENESIS, 400), (STEAM_PC, 8000)),
        game(11, "ToeJam & Earl", 0, 1991, (GENESIS, 0), (STEAM_PC, 8000)),
    ]
    sega = own(db_session, user, "SEGA Mega Drive & Genesis Classics", igdb_id=1, is_collection=True)
    _, rows = offered(client, sega)
    assert {n: r[0] for n, r in rows.items()} == {"Golden Axe": "Genesis, 2002", "ToeJam & Earl": "Genesis, 2001"}
    add(client, sega, *rows.values())
    db_session.expire_all()
    assert {m.release.raw_data["igdb"]["played_on"] for m in sega.members} == {GENESIS}


def test_a_name_changed_with_the_pencil(client, db_session, user, dmc):
    row = offered(client, dmc)[1]["Devil May Cry"]
    add(client, dmc, (*row[:2], {**row[2], "shown": "DMC 1"}))
    db_session.expire_all()
    (made,) = dmc.members
    assert (made.title, made.release.game.title) == ("DMC 1", "Devil May Cry")


def test_a_version_on_an_old_system_has_its_own_date():
    arcade = game(1, "Contra", 0, 1987, (ARCADE, 0))
    nes = later(game(2, "Contra", 11, 1988, (NES, 300)), 1, arcade)
    assert igdb.history(nes["versions"])["original"]["platforms"] == [NES]
    sf2 = game(3, "Street Fighter II", 0, 1991, (ARCADE, 0))
    turbo = later(game(4, "Super Street Fighter II Turbo", 10, 1994, (ARCADE, 1100)), 3, sf2)
    assert igdb.history(turbo["versions"])["original"]["year"] == igdb.history([sf2])["original"]["year"] + 3
    # A "remake" made for the system the whole collection is from is its own game.
    beans = later(game(6, "Dr. Robotnik's Mean Bean Machine", 8, 1993, (NES, 800)), 5, game(5, "Puyo Puyo", 0, 1991, (FAMICOM, 0)))
    assert igdb.history(beans["versions"], NES) == {"original": {"platforms": [NES], "year": 2003}}


def test_a_remaster_goes_back_to_the_first_game():
    dmc3 = game(3, "Devil May Cry 3", 0, 2005, (PS2, 0))
    hd = later(game(222656, DMC[2]["name"], 9, 2012, (PS3, 2600), (X360, 2600), (STEAM_PC, 4800)), 3, dmc3)
    assert igdb.history(hd["versions"])["original"]["platforms"] == [PS2]


# --- games sold as DLC ---


def dlc_of(db, user, collection, title, app):
    return own(db, user, title, source="steam", app=app, is_dlc=True, parent_id=collection.release.game_id)


@pytest.fixture
def halo(db_session, user, platforms, fake_igdb):
    mcc = own(db_session, user, "Halo: The Master Chief Collection", source="steam", app="976730", is_collection=True)
    fake_igdb.contents[7] = [
        game(987, "Halo 3", 0, 2007, (X360, 0), (STEAM_PC, 4600)),
        game(989, "Halo 4", 0, 2012, (X360, 0), (STEAM_PC, 2900)),
    ]
    fake_igdb.apps["976730"] = {7}
    mcc.dlc = dlc_of(db_session, user, mcc, "Halo 3", "1064271")
    mcc.pack = dlc_of(db_session, user, mcc, "MCC - H3: Multiplayer", "2")
    for entry in (mcc.dlc, mcc.pack):
        db_session.add(models.Completion(user_id=user.id, library_entry_id=entry.id, completed_at=datetime.date(2021, 6, 22)))
    mcc.waiting = models.ImportCandidate(
        user_id=user.id, raw_title="Halo 3", raw_platform="Steam", proposed_action="add_to_existing", library_entry_id=mcc.dlc.id
    )
    db_session.add(mcc.waiting)
    db_session.commit()
    return mcc


def test_a_game_sold_as_dlc_is_both(client, db_session, user, halo):
    html, rows = offered(client, halo)
    assert "You own it as DLC. It goes in the collection as a game, and nothing is copied." in html and "The rest are" in html
    assert rows["Halo 3"][2]["entry_id"] == halo.dlc.id and rows["Halo 4"][2]["entry_id"] is None
    before = db_session.query(models.UserLibraryEntry).count()
    assert add(client, halo, rows["Halo 3"]).json() == {"added": 0, "linked": 0, "dlc": 1, "new": []}
    db_session.expire_all()
    dlc = halo.dlc
    assert halo.members == [dlc] and db_session.query(models.UserLibraryEntry).count() == before
    assert dlc.release.game.is_dlc and dlc.release.game.parent_id == halo.release.game_id and dlc.release.game.igdb_id == 987
    assert len(dlc.completions) == 1 and halo.waiting.library_entry_id == dlc.id
    assert "You already have 1." in offered(client, halo)[0]

    # One list each in the pane; in the library it sits with the games.
    games, extras = client.get(f"/library/entries/{halo.id}/detail").text.split("Games in this collection <")[1].split(">DLC <")
    assert "Halo 3" in games and f"/library/entries/{dlc.id}/detail" not in extras and "Multiplayer" in extras
    listed = client.get("/library", headers={"HX-Request": "true"}).text
    assert f'id="library-entry-{dlc.id}"' in listed and f'id="library-entry-{halo.pack.id}"' not in listed
    row = listed.split(f'id="library-entry-{dlc.id}"')[1].split("</tr>")[0]
    assert ">DLC<" in row and ">In collection<" in row
    assert f'id="library-entry-{dlc.id}"' in client.get("/library?view=dlc", headers={"HX-Request": "true"}).text
    pane = client.get(f"/library/entries/{dlc.id}/detail").text
    assert "<dt>Collection</dt>" in pane and "<dt>Base Game</dt>" not in pane


def test_editing_a_dlc_keeps_it_in_its_collection(client, db_session, user, halo):
    halo.members.append(halo.dlc)
    db_session.commit()
    data = {"title": "Halo 3", "is_dlc": "true", "parent_game_id": halo.release_id}
    assert client.patch(f"/library/entries/{halo.dlc.id}", data=data).status_code == 200
    db_session.expire_all()
    assert halo.members == [halo.dlc]


def test_the_dlc_must_belong_to_this_collection(client, db_session, user, halo):
    other = own(db_session, user, "Elsewhere", source="steam", app="3", is_dlc=True)
    row = offered(client, halo)[1]["Halo 4"]
    for wrong in (other.id, halo.id, 999999):
        assert add(client, halo, (*row[:2], {**row[2], "entry_id": wrong})).status_code == 400
    db_session.expire_all()
    assert halo.members == []


def test_a_match_another_game_already_has(client, db_session, user, halo):
    """The DLC still goes in, and both are that IGDB game."""
    xbox = own(db_session, user, "Halo 3", "Xbox 360", igdb_id=987)
    assert add(client, halo, offered(client, halo)[1]["Halo 3"]).json()["dlc"] == 1
    db_session.expire_all()
    assert halo.members == [halo.dlc] and halo.dlc.release.game.igdb_id == xbox.release.game.igdb_id == 987


def test_each_collection_has_its_own_copy(client, db_session, user, halo, fake_igdb):
    """Final Fight is DLC of one Capcom collection and part of another."""
    add(client, halo, offered(client, halo)[1]["Halo 3"])
    fake_igdb.contents[8] = fake_igdb.contents[7]
    boxes = [
        own(db_session, user, f"Halo Box {n}", source="steam", app=f"{n}", igdb_id=8 if n == 1 else 9, is_collection=True) for n in (1, 2)
    ]
    fake_igdb.contents[9] = fake_igdb.contents[7]
    copies = [halo.dlc]
    for box in boxes:
        row = offered(client, box)[1]["Halo 3"]
        assert row[2].get("entry_id") is None, "not the DLC, nor the other box's"
        done = add(client, box, row).json()
        assert (done["added"], done["linked"], done["dlc"]) == (1, 0, 0)
        db_session.expire_all()
        copies += box.members
    assert len({c.id for c in copies}) == 3 and {c.release.game.igdb_id for c in copies} == {987}
    assert [c.release.game.is_dlc for c in copies] == [True, False, False]
    assert halo.members == [halo.dlc] and all(len(c.collections) == 1 for c in copies)


def test_a_game_in_no_collection_is_still_used(client, db_session, user, halo, fake_igdb):
    mine = own(db_session, user, "Halo 4", igdb_id=989)
    box = own(db_session, user, "Halo Box", source="steam", app="1", igdb_id=8, is_collection=True)
    fake_igdb.contents[8] = fake_igdb.contents[7]
    assert add(client, box, offered(client, box)[1]["Halo 4"]).json()["linked"] == 1
    db_session.expire_all()
    assert box.members == [mine]


def test_leftover_dlc_is_not_the_game(client, db_session, user, platforms, fake_igdb):
    box = own(db_session, user, "Homeworld Remastered Collection", source="steam", app="244160", igdb_id=8, is_collection=True)
    dlc_of(db_session, user, box, "Homeworld Remastered Campaign w/ BONUS Homeworld Classic Edition", "255550")
    dlc_of(db_session, user, box, "Homeworld 2 Remastered Campaign w/ BONUS Homeworld 2 Classic Edition", "255551")
    fake_igdb.contents[8] = [game(749, "Homeworld", 0, 1999, (STEAM_PC, 0)), game(750, "Homeworld 2", 0, 2003, (STEAM_PC, 0))]
    html, rows = offered(client, box)
    assert [r[2]["entry_id"] for r in rows.values()] == [None, None] and "as DLC" not in html


def test_names_that_differ_a_little_are_matched_only_when_nothing_else_fits(client, db_session, user, platforms, fake_igdb):
    box = own(db_session, user, "SEGA Classics", source="steam", app="34270", is_collection=True)
    names = ["Sonic 3 & Knuckles", "Altered Beast™", "Golden Axe™ II"]
    dlc = [dlc_of(db_session, user, box, n, str(i)) for i, n in enumerate(names, 50)]
    theirs = ("Sonic the Hedgehog 3 & Knuckles", "Altered Beast", "Golden Axe", "Sonic the Hedgehog")
    listed = [pages_collections.Listed(n, []) for n in theirs]
    assert pages_collections._sold_as_dlc(user, listed, dlc) == {0: dlc[0], 1: dlc[1]}
    # A much longer name only counts when most of the others matched.
    long = dlc_of(db_session, user, box, "Landstalker: The Treasures of King Nole", "60")
    listed = [pages_collections.Listed(n, []) for n in ("Altered Beast", "Golden Axe II", "Landstalker")]
    assert pages_collections._sold_as_dlc(user, listed, [*dlc, long])[2] is long
    assert pages_collections._sold_as_dlc(user, listed[2:], [long]) == {}


def test_a_collection_listed_as_dlc_finds_the_arcade_originals(client, db_session, user, platforms, fake_igdb, monkeypatch):
    stadium = own(db_session, user, "Capcom Arcade Stadium", source="steam", app="1515950", is_collection=True)
    fake_igdb.apps["1515950"] = {141546}
    commando = dlc_of(db_session, user, stadium, "Capcom Arcade Stadium：CAPTAIN COMMANDO", "4")
    mystery = dlc_of(db_session, user, stadium, "Capcom Arcade Stadium：GAN SUMOKU", "5")
    arcade = game(500, "Captain Commando", 0, 1991, (ARCADE, 0), (SNES, 1200))
    strider = {**arcade, "id": 502, "name": "Strider"}
    sold = [(900, "Captain Commando", arcade), (901, "Gan Sumoku", None), (902, "Strider", strider)]
    monkeypatch.setattr(igdb, "games_sold_as_dlc", lambda *a: sold)
    html, rows = offered(client, stadium)
    assert {n: (r[0], r[2]["entry_id"]) for n, r in rows.items()} == {
        "Captain Commando": ("Arcade, 2001", commando.id),
        "GAN SUMOKU": (None, mystery.id),
    }, "a DLC they don't own isn't offered"
    assert "Not matched to an original game" in rows["GAN SUMOKU"][3] and "You own these as DLC" in html
    assert add(client, stadium, *rows.values()).json() == {"added": 0, "linked": 0, "dlc": 2, "new": []}
    db_session.expire_all()
    assert {m.title for m in stadium.members} == {"Captain Commando", "GAN SUMOKU"}
    assert commando.release.game.title == "Capcom Arcade Stadium：CAPTAIN COMMANDO", "Steam's own name is kept"
    bees = dlc_of(db_session, user, stadium, "Capcom Arcade Stadium：SAVAGE BEES - The Swarm -", "6")
    row = pages_collections.Row(name="Exed Exes", igdb_id=42)
    pages_collections._from_dlc(row, bees, stadium)
    assert row.name == "SAVAGE BEES: The Swarm", "not another region's name for it"
    # What another match for one brings back.
    stadium.members = []
    db_session.commit()
    fake_igdb.contents[0] = [game(501, "Gun.Smoke", 0, 1985, (ARCADE, 0))]
    row = client.get(f"/library/entries/{stadium.id}/collection-games/row?igdb_id=501&dlc_entry_id={mystery.id}").text
    assert f"&#34;entry_id&#34;: {mystery.id}" in row and "Gun.Smoke" in row


def test_reading_a_collections_dlc_from_igdb(monkeypatch):
    names = ["1941 - Counter Attack", "Savage Bees", "Strider", "Nobody Knows"]
    dlc = [{"id": i, "name": f"Capcom Arcade Stadium: {n}", "game_type": 1} for i, n in enumerate(names, 1)]
    old = [
        {"id": i, "name": n, "game_type": 0, "platforms": [p], "release_dates": [{"platform": p, "date": date}]}
        for i, n, p, date in [
            (41, "1941: Counter Attack", ARCADE, 9),
            (42, "Exed Exes", ARCADE, 9),
            (43, "Strider", NES, 5),
            (44, "Strider", ARCADE, 9),
        ]
    ]

    def post(url, content, **kwargs):
        if url.endswith("alternative_names"):
            answer = [{"name": "Savage Bees", "game": 42}]
        else:
            answer = dlc if "parent_game = (" in content else [] if "search" in content else old
        return httpx.Response(200, json=answer, request=httpx.Request("POST", url))

    monkeypatch.setattr(igdb, "get_token", lambda *a: "t")
    monkeypatch.setattr(igdb.time, "sleep", lambda s: None)
    monkeypatch.setattr(igdb.httpx, "post", post)
    found = {name: g and g["id"] for _, name, g in igdb.games_sold_as_dlc("c", "s", 141546)}
    assert found == {"1941 - Counter Attack": 41, "Savage Bees": 42, "Strider": 44, "Nobody Knows": None}


# --- the release lines ---


def lines(html):
    found = re.findall(r"<dt>(?:Orig|Release|Rema|On Steam).*?</dd>", html, re.S)
    return [re.sub(r"\s+", " ", re.sub("<[^>]+>", " ", x)).strip() for x in found]


def test_release_lines(client, db_session, user, platforms):
    box = own(db_session, user, "DMC HD Collection", source="steam", app="1", is_collection=True)
    box.release.raw_data = {"appdetails": {"release_date": {"date": "Mar 13, 2018"}}}
    hd = own(db_session, user, "Devil May Cry 3", igdb_id=222656)
    box.members.append(hd)
    past = {"original": {"platforms": [PS2], "year": 2005}}
    hd.release.raw_data = {"igdb": {"year": 2012, "history": past}}
    plain = own(db_session, user, "Unknown to IGDB", source="steam", app="2")
    plain.release.raw_data = {"appdetails": {"release_date": {"date": "Jan 5, 2020"}}}
    done = models.Completion(user_id=user.id, library_entry_id=hd.id, completed_at=datetime.date(2018, 3, 1))
    db_session.add(done)
    db_session.commit()
    expected = ["Released March 13, 2018", "Original platform PS2", "Originally released 2005"]
    for url in (f"/library/entries/{hd.id}/detail", f"/completions/{done.id}/detail"):
        html = client.get(url).text
        assert lines(html) == expected and "release-lines" not in html.replace("cgt-release-lines", "")
    assert lines(client.get(f"/library/entries/{plain.id}/detail").text) == ["Released January 5, 2020"]
    assert lines(client.get(f"/library/entries/{box.id}/detail").text) == ["Released March 13, 2018"]


def test_a_copy_on_the_original_system_does_not_name_it_again(client, db_session, user, platforms):
    past = {"original": {"platforms": [NES], "year": 1987}}
    nes, steam = own(db_session, user, "Castlevania", "NES", igdb_id=1), own(db_session, user, "Castlevania", igdb_id=1)
    pc = own(db_session, user, "Half-Life", igdb_id=2)
    for entry, history in ((nes, past), (steam, past), (pc, {"original": {"platforms": [STEAM_PC], "year": 1998}})):
        entry.release.raw_data = {"igdb": {"history": history}}
    db_session.commit()
    shown = [lines(client.get(f"/library/entries/{e.id}/detail").text) for e in (nes, steam, pc)]
    assert shown == [["Released 1987"], ["Original platform NES", "Originally released 1987"], ["Released 1998"]]
    dates = {"Nov 8, 1998": ["Released November 8, 1998"], "Nov 8, 2010": ["Released November 8, 2010", "Originally released 1998"]}
    for date, expected in dates.items():
        history = {"original": {"platforms": [STEAM_PC], "year": 1998}}
        pc.release.raw_data = {"igdb": {"history": history}, "appdetails": {"release_date": {"date": date}}}
        db_session.commit()
        assert lines(client.get(f"/library/entries/{pc.id}/detail").text) == expected


def test_history_is_asked_for_once(client, db_session, user, platforms, monkeypatch):
    entry = own(db_session, user, "Halo 3", igdb_id=987)
    asked = []
    past = {"original": {"platforms": [X360], "year": 2007}}
    monkeypatch.setattr(igdb, "histories", lambda c, s, ids, on: asked.append(ids) or {987: past})
    url = f"/library/entries/{entry.id}/release-lines"
    assert f'hx-get="{url}"' in client.get(f"/library/entries/{entry.id}/detail").text
    assert lines(client.get(url).text) == ["Original platform Xbox 360", "Originally released 2007"]
    client.get(url)
    assert asked == [[987]]
    assert url not in client.get(f"/library/entries/{entry.id}/detail").text


def test_new_games_are_saved_in_a_few_requests(client, db_session, user, monkeypatch):
    entries = [own(db_session, user, f"Game {i}", igdb_id=i) for i in (1, 2, 3)]
    older = own(db_session, user, "Game 1", "NES", igdb_id=1)  # another copy of one of them has its cover already
    cover = {"artwork_type": "cover_v", "source": "igdb", "url": "x"}
    db_session.add(models.GameArtwork(release_id=older.release_id, game_id=older.release.game_id, **cover))
    db_session.commit()
    sent = []

    def post(url, content, **kwargs):
        sent.append(content)
        same = {
            "game_type": 0,
            "platforms": [NES],
            "first_release_date": 90,
            "release_dates": [{"platform": NES, "date": 90}],
            "cover": {"url": "//images.igdb.com/igdb/image/upload/t_thumb/a.jpg"},
        }
        answer = [{"id": i, "name": f"Game {i}", "summary": f"About {i}", **same} for i in (1, 2, 3)]
        return httpx.Response(200, json=answer, request=httpx.Request("POST", url))

    monkeypatch.setattr(igdb, "get_token", lambda *a: "t")
    monkeypatch.setattr(igdb.httpx, "post", post)
    igdb.save_new_games(db_session, list(zip(entries, (1, 2, 3), strict=True)), "c", "s")
    assert len(sent) == 2
    for e in entries:
        assert e.release.description == f"About {e.release.game.igdb_id}" and e.release.artwork[0].artwork_type == "cover_v"
        assert e.release.raw_data["igdb"]["history"] == {"original": {"platforms": [NES], "year": 1970}}


# --- from a game: put it in a collection ---

GOW_BOX = game(5001, "God of War Collection", 3, 2009, (PS3, 0), (46, 1600))


@pytest.fixture
def gow(db_session, user, fake_igdb, monkeypatch):
    """God of War on PS3; Sony doesn't list the collection it came in."""
    fake_igdb.contents[0] = [GOW_BOX]
    monkeypatch.setattr(igdb, "collections_with", lambda c, s, i: [GOW_BOX] if i == 549 else [])
    monkeypatch.setattr(igdb, "search_collections", lambda c, s, q: [GOW_BOX] if "god" in q.lower() else [])
    return own(db_session, user, "God of War HD", platform="PS3", igdb_id=549)


def picks(html):
    """name -> (pick, platforms offered, the row)"""
    rows = {}
    for block in re.split(r'(?=<div class="cgt-coll-row" data-pick)', html.split("Another one?")[0])[1:]:
        pick = json.loads(
            re.search(r'data-pick="([^"]*)"', block).group(1).replace("&#34;", '"').replace("&#39;", "'").replace("&amp;", "&")
        )
        rows[pick["name"]] = (pick, re.findall(r'<option value="(\d+)">([^<]+)', block), block)
    return rows


def put(client, entry, *rows, remove=()):
    data = {"pick": [json.dumps(p) for p, _, _ in rows], "platform": [o[0][0] if o else "0" for _, o, _ in rows], "remove": list(remove)}
    return client.post(f"/library/entries/{entry.id}/in-collections", data=data)


def test_a_game_makes_the_collection_it_came_in(client, db_session, user, gow):
    done = models.Completion(user_id=user.id, library_entry_id=gow.id, completed_at=datetime.date(2010, 1, 1))
    db_session.add(done)
    db_session.commit()
    url = f"/library/entries/{gow.id}/in-collections"
    row = picks(client.get(url).text)["God of War Collection"]
    assert row[1][0][1] == "PS3" and "Not in your library yet" in row[2] and "checked" not in row[2]
    assert db_session.query(models.UserLibraryEntry).count() == 1, "looking makes nothing"
    assert put(client, gow, row).json() == {"created": 1, "added": 1, "removed": 0}
    db_session.expire_all()
    (box,) = gow.collections
    assert box.release.game.is_collection and box.release.game.igdb_id == 5001 and box.release.display_platform == "PS3"
    assert gow.completions == [done] and box.completions == []
    # Again: it's listed as the one the game is in, and nothing is copied.
    again = picks(client.get(url).text)
    assert list(again) == ["God of War Collection"] and "checked" in again["God of War Collection"][2]
    put(client, gow, row)
    assert db_session.query(models.UserLibraryEntry).count() == 2
    # Unticked: out of it, and both entries stay.
    assert put(client, gow, remove=[box.id]).json() == {"created": 0, "added": 0, "removed": 1}
    db_session.expire_all()
    assert gow.collections == [] and db_session.query(models.UserLibraryEntry).count() == 2


def test_a_collection_you_have_is_offered_not_copied(client, db_session, user, gow, fake_igdb):
    box = own(db_session, user, "God of War® Collection", platform="PS3", igdb_id=5001, is_collection=True)
    rows = picks(client.get(f"/library/entries/{gow.id}/in-collections").text)
    assert [p["entry_id"] for p, _, _ in rows.values()] == [box.id]
    # Not matched to IGDB, but its Steam app says which one it is.
    dmc3 = own(db_session, user, "DMC3", igdb_id=549 + 1)
    steam = own(db_session, user, "Some Box", source="steam", app="77", is_collection=True)
    fake_igdb.apps["77"] = {6000}
    found = pages_collections._collection_rows(db_session, user, dmc3, [game(6000, "Some Box", 3, 2018, (STEAM_PC, 0))])
    assert [r.entry_id for r in found] == [steam.id]


def test_owning_it_elsewhere_still_offers_this_platform(client, db_session, user, gow):
    own(db_session, user, "God of War Collection", platform="PS4", igdb_id=5001, is_collection=True)
    found = pages_collections._collection_rows(db_session, user, gow, [GOW_BOX])
    assert [(r.entry_id is None, r.platform or r.platforms[0].display_title) for r in found] == [(False, "PS4"), (True, "PS3")]


def test_an_emulated_game_offers_where_the_collection_was_sold(client, db_session, user, fake_igdb):
    castlevania = own(db_session, user, "Castlevania", platform="NES", igdb_id=1)
    listed = game(9, "Castlevania Anniversary Collection", 3, 2019, (STEAM_PC, 0), (PS4, 0))
    (row,) = pages_collections._collection_rows(db_session, user, castlevania, [listed])
    assert [p.display_title for p in row.platforms][:1] == ["Steam"] and "NES" not in [p.display_title for p in row.platforms]


def test_search_and_a_name_igdb_does_not_have(client, db_session, user, gow):
    url = f"/library/entries/{gow.id}/in-collections"
    html = client.get(f"{url}/search?q=god of war collection").text
    assert "igdb_id=5001" in html and "New collection" not in html
    html = client.get(f"{url}/search?q=Origins %26 Co").text
    assert 'data-coll-add="name=Origins%20%26%20Co"' in html
    row = picks(client.get(f"{url}/row?name=Origins%20%26%20Co").text)["Origins & Co"]
    assert "checked" in row[2] and row[1][0][1] == "PS3"
    assert put(client, gow, row).json()["created"] == 1
    other = own(db_session, user, "Chains of Olympus", platform="PS3")
    put(client, other, row)
    db_session.expire_all()
    assert other.collections == gow.collections, "the same typed name is the same collection"
    assert "checked" in picks(client.get(f"{url}/row?igdb_id=5001").text)["God of War Collection"][2]


def test_search_lists_a_collection_you_have_once(client, db_session, user, gow):
    url = f"/library/entries/{gow.id}/in-collections"
    own(db_session, user, "God of War Collection", platform="PS4", igdb_id=5001, is_collection=True)
    html = client.get(f"{url}/search?q=god of war").text
    assert "in your library" in html and "igdb_id=5001" in html, "a PS3 copy can still be made"
    assert "PS3" in picks(client.get(f"{url}/row?igdb_id=5001").text)["God of War Collection"][1][0]
    own(db_session, user, "God of War® Collection", platform="PS3", is_collection=True)
    assert "igdb_id=5001" not in client.get(f"{url}/search?q=god of war").text


def test_what_can_go_in_a_collection(client, db_session, user, gow):
    box = own(db_session, user, "Box", platform="PS3", is_collection=True)
    good = picks(client.get(f"/library/entries/{gow.id}/in-collections").text)["God of War Collection"]
    assert client.get(f"/library/entries/{box.id}/in-collections").status_code == 404 and put(client, box, good).status_code == 404
    assert "Put in a collection" not in client.get(f"/library/entries/{box.id}/detail").text
    assert "Put in a collection" in client.get(f"/library/entries/{gow.id}/detail").text
    pack = own(db_session, user, "Pack", platform="PS3", is_dlc=True)
    for bad in (gow.id, pack.id, 99999):
        assert put(client, gow, good, ({"entry_id": bad, "name": "x"}, [], "")).status_code == 400
    assert put(client, gow).status_code == 400
    db_session.expire_all()
    assert gow.collections == [], "one bad pick saves none of them"


def test_a_dlc_that_is_a_game_is_offered_its_base_game(client, db_session, user, fake_igdb):
    base = own(db_session, user, "Tower and Sword of Succubus", source="steam", app="1327080")
    hunter = dlc_of(db_session, user, base, "Succubus Hunter", "1404680")
    row = picks(client.get(f"/library/entries/{hunter.id}/in-collections").text)["Tower and Sword of Succubus"]
    assert row[0]["entry_id"] == base.id and "Put in a collection" in client.get(f"/library/entries/{hunter.id}/detail").text
    assert put(client, hunter, row).json() == {"created": 0, "added": 1, "removed": 0}
    db_session.expire_all()
    assert base.members == [hunter] and hunter.release.game.is_dlc and base.release.game.is_collection


def test_asking_igdb_which_collections_hold_a_game(monkeypatch):
    sent = []

    def post(url, content, **kwargs):
        sent.append(content)
        answer = (
            [{"id": 1, "bundles": [5, 6]}, {"id": 2, "bundles": [6]}, {"id": 3}]
            if "fields bundles" in content
            else [{"id": 5, "name": "Box"}]
        )
        return httpx.Response(200, json=answer, request=httpx.Request("POST", url))

    monkeypatch.setattr(igdb, "get_token", lambda *a: "t")
    monkeypatch.setattr(igdb.httpx, "post", post)
    assert [g["name"] for g in igdb.collections_with("c", "s", 1)] == ["Box"]
    assert "id = 1 | (parent_game = 1 & game_type = (10,11))" in sent[0] and "id = (5,6)" in sent[1]


def test_games_with_one_name_on_one_platform_show_the_year(db_session, user):
    def released(title, year, platform="Steam", dlc=False):
        entry = own(db_session, user, title, platform)
        entry.release.game.is_dlc = dlc
        entry.release.raw_data = {"appdetails": {"release_date": {"date": f"May 4, {year}"}}} if year else {}
        db_session.commit()
        return entry

    def shown(*entries):
        pages_common._label_same_names(db_session, list(entries))
        return [e.same_name for e in entries]

    assert shown(released("Prey", 2006), released("PREY", 2017)) == ["2006", "2017"]
    assert shown(released("Contra", 1988, "NES"), released("Contra", 2019)) == ["", ""], "two platforms"
    assert shown(released("Civilization IV", 2006), released("Civilization IV", 2006)) == ["", ""], "the year says nothing"
    assert shown(released("GTA III", 2008), released("GTA III", None)) == ["2008", ""]

    game, extra = released("Shadow Dancer", 1991), released("Shadow Dancer", 2012, dlc=True)
    assert shown(game, extra) == ["", ""], "plain DLC isn't a game"
    extra.collections.append(released("Classics", 2010))
    db_session.commit()
    assert shown(game, extra) == ["1991", "2012"]


def test_both_panes_say_a_game_is_in_a_collection(client, db_session, user):
    entry = own(db_session, user, "ToeJam & Earl")
    done = models.Completion(user_id=user.id, library_entry_id=entry.id, completed_at=datetime.date(2026, 5, 31))
    db_session.add(done)
    db_session.commit()
    panes = (f"/library/entries/{entry.id}/detail", f"/completions/{done.id}/detail")
    tag = '<span class="tag-badge tag-in-collection">In collection</span>'
    assert [client.get(url).text.count(tag) for url in panes] == [0, 0]
    entry.collections.append(own(db_session, user, "SEGA Classics", is_collection=True))
    db_session.commit()
    assert [client.get(url).text.count(tag) for url in panes] == [1, 1]


def test_rows_without_a_wide_cover_keep_their_height(client, db_session, user):
    box = own(db_session, user, "Dominus", is_collection=True)
    bare = own(db_session, user, "Haunted Castle")
    bare.collections.append(box)
    db_session.commit()
    pane = client.get(f"/library/entries/{box.id}/detail").text
    assert f'<span class="cgt-list-row-thumb cgt-list-row-thumb--empty" data-thumb="{bare.id}">' in pane
    assert "Import from IGDB" not in pane and "Import games from IGDB</a>" in pane


def test_games_in_a_collection_use_their_own_art(client, db_session, monkeypatch):
    """Capcom Arcade Stadium's DLC and Castlevania Bloodlines showed their
    collection's hero and logo, which also kept their own from being looked up."""
    token = _signup_and_login(client)
    user = db_session.query(models.User).filter_by(api_token=token).first()
    user.steamgriddb_api_key = "key"

    def add(title, appid=None, **game):
        release = models.GameRelease(
            game=models.Game(title=title, **game), platform="Steam", source="steam" if appid else "manual", external_id=appid
        )
        entry = models.UserLibraryEntry(user_id=user.id, release=release, import_source="manual")
        db_session.add(entry)
        db_session.flush()
        return entry

    box = add("Capcom Arcade Stadium", "1515950", is_collection=True)
    for kind in ("hero", "cover_h"):
        art = {"artwork_type": kind, "source": "steam", "url": f"https://steam/{kind}-of-the-box.jpg"}
        db_session.add(models.GameArtwork(release_id=box.release_id, is_valid=True, **art))
    strider = add("STRIDER", "1556710", is_dlc=True, parent_id=box.release.game_id)
    strider.release.raw_data = {"igdb": {"year": 2021, "history": {"original": {"year": 1989}}}}
    bloodlines = add("Castlevania: Bloodlines")
    pack = add("Display Frames Set", "1556799", is_dlc=True, parent_id=box.release.game_id)
    box.members.extend([strider, bloodlines])
    db_session.commit()

    def shows(entry):
        rows = client.get("/library?view_mode=list&type=all", headers={"HX-Request": "true"}).text
        row = re.search(rf'<tr id="library-entry-{entry.id}".*?</tr>', rows, re.S)
        pane = client.get(f"/library/entries/{entry.id}/detail?fresh_open=true").text
        head = pane[: pane.index("cgt-detail-title")]
        return {
            "hero": bool(re.search(r'src="[^"]*/hero-of-the-box', head)),
            "logo": "1515950/logo.png" in head,
            "row": bool(row and "cover_h-of-the-box" in row[0]),
            "looks": ("auto-fetch-hero" in pane, "auto-fetch-logo" in pane, "auto-fetch-grid?orientation=h" in pane),
        }

    borrowed = {"hero": True, "logo": True, "row": True, "looks": (True, True, True)}
    assert shows(strider) == shows(bloodlines) == borrowed, "the collection's art stands in, and their own is still looked for"
    plain = shows(pack)
    assert plain["hero"] and plain["looks"][0] is False, "plain DLC has its base game's and doesn't look"

    asked = []

    def search(_key, term):
        asked.append(term)
        return [{"id": 1, "name": "Strider", "release_date": 1392681600}, {"id": 2, "name": "Strider", "release_date": 604800000}]

    monkeypatch.setattr(sgdb, "search_games", search)
    monkeypatch.setattr(sgdb, "lookup_by_steam_appid", lambda _key, appid: asked.append(appid))
    monkeypatch.setattr(sgdb, "fetch_images_for_game", lambda _key, game, *_a, **_k: [{"url": f"https://sgdb/{game}.png"}])
    assert sgdb.auto_fetch_hero(db_session, user, strider) == "https://sgdb/2.png", "the 1989 one"
    assert "1556710" not in asked, "that app is a piece of the collection"
    sgdb.auto_fetch_hero(db_session, user, pack)
    assert "1556799" in asked
    now = shows(strider)
    assert not now["hero"] and not now["logo"], "its own hero never has the collection's logo on it"
    assert now["looks"][:2] == (False, True)
