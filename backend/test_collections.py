# pyright: reportOptionalSubscript=false, reportOptionalMemberAccess=false
"""Collections: who is in which one, and adding the games in one (#153, #235)."""

import datetime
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
    """What the popup lists: name -> (platform suggested, ticked, pick)."""
    html = client.get(f"/library/entries/{entry.id}/collection-games").text
    rows = {}
    for block in re.split(r'(?=<div class="cgt-coll-row" data-pick)', html.split("Something missing?")[0])[1:]:
        pick = json.loads(re.search(r'data-pick="([^"]*)"', block).group(1).replace("&#34;", '"').replace("&#39;", "'"))
        option = re.search(r'<option value="(\d+)">([^<]+)', block)
        rows[pick["name"]] = (
            option.group(2) if option else None,
            "checked" in block.split("aria-label")[1].split(">")[0],
            pick,
            option and option.group(1),
            block,
        )
    return html, rows


def add(client, entry, *rows):
    data = {"pick": [json.dumps(r[2]) for r in rows], "platform": [r[3] or "0" for r in rows]}
    return client.post(f"/library/entries/{entry.id}/collection-games", data=data)


# --- what the popup offers ---


def test_only_missing_games_are_offered_and_remasters_go_on_the_collections_platform(client, db_session, user, dmc):
    have = own(db_session, user, DMC[2]["name"], igdb_id=222656)
    dmc.members.append(have)
    db_session.commit()
    html, rows = offered(client, dmc)
    assert {n: r[:2] for n, r in rows.items()} == {"Devil May Cry": ("Steam", True), "Devil May Cry 2": ("Steam", True)}
    assert "IGDB lists 3 games. You already have 1." in html and "2012 remaster" in html
    assert db_session.query(models.Game).count() == 2, "looking adds nothing"


def test_a_standalone_game_with_a_similar_name_is_not_the_one_in_the_collection(client, db_session, user, dmc, fake_igdb):
    own(db_session, user, "Devil May Cry 3: Special Edition", source="steam", app="6550")
    fake_igdb.apps["6550"] = {20545}
    _, rows = offered(client, dmc)
    platform, ticked, pick, _, block = rows[DMC[2]["name"]]
    assert (platform, ticked, pick["entry_id"]) == ("Steam", True, None) and "You have" not in block
    assert ["6550"] in fake_igdb.asked, "it was checked, not missed"


def test_when_igdb_cannot_say_the_row_notes_it_and_starts_unticked(client, db_session, user, dmc):
    own(db_session, user, "Devil May Cry 3: Special Edition", source="steam", app="6550")
    _, rows = offered(client, dmc)
    _, ticked, pick, _, block = rows[DMC[2]["name"]]
    assert not ticked and pick["entry_id"] is None and "left alone" in block
    assert rows["Devil May Cry"][1], "only the doubtful one"


def test_the_same_steam_app_is_linked_not_copied(client, db_session, user, dmc, fake_igdb):
    mine = own(db_session, user, "Devil May Cry", source="steam", app="77")
    fake_igdb.apps["77"] = {222654}
    _, rows = offered(client, dmc)
    assert rows["Devil May Cry"][2]["entry_id"] == mine.id
    before = db_session.query(models.UserLibraryEntry).count()
    assert add(client, dmc, rows["Devil May Cry"]).json() == {"added": 0, "linked": 1, "moved": 0}
    db_session.expire_all()
    assert [m.id for m in dmc.members] == [mine.id] and db_session.query(models.UserLibraryEntry).count() == before


def test_a_re_released_game_is_suggested_on_its_original_platform(client, db_session, user, fake_igdb):
    fake_igdb.contents[1] = [
        game(4598, "Contra", 0, 1987, (ARCADE, 0)),
        game(4622, "Super Contra", 0, 1988, (ARCADE, 0), (STEAM_PC, 900)),
        game(186207, "Contra", 11, 1988, (NES, 0)),
        game(186208, "Contra", 11, 1988, (FAMICOM, 0)),
    ]
    contra = own(db_session, user, "Contra Anniversary Collection", source="steam", app="1", igdb_id=1, is_collection=True)
    contra.members = [own(db_session, user, "Contra", p, igdb_id=186207) for p in ("NES", "Famicom", "Arcade")]
    contra.members.append(own(db_session, user, "Probotector", "NES"))
    db_session.commit()
    html, rows = offered(client, contra)
    assert {n: r[:2] for n, r in rows.items()} == {"Super Contra": ("Arcade", True)}
    assert "You already have 3, plus 1 that IGDB doesn’t list." in html
    # Each Contra takes its own year, though the library holds them as one game.
    db_session.expire_all()
    versions = {m.release.platform: pages_common._release_version(m.release) for m in contra.members if m.title == "Contra"}
    assert versions == {"Arcade": "1987 original", "NES": "1988 port", "Famicom": "1988 port"}
    assert all(v in html for v in versions.values())


def test_a_pc_game_in_a_steam_collection_is_on_steam(client, db_session, user, fake_igdb):
    fake_igdb.contents[1] = [game(5, "Half-Life 2", 0, 2004, (STEAM_PC, 0), (PS3, 1100))]
    box = own(db_session, user, "The Orange Box", igdb_id=1, is_collection=True)
    assert offered(client, box)[1]["Half-Life 2"][0] == "Steam"


# --- adding ---


def test_adding_makes_one_entry_per_game_and_is_safe_to_repeat(client, db_session, user, dmc):
    _, rows = offered(client, dmc)
    picks = [rows["Devil May Cry"], rows["Devil May Cry 2"]]
    assert add(client, dmc, *picks).json() == {"added": 2, "linked": 0, "moved": 0}
    assert add(client, dmc, *picks).json() == {"added": 0, "linked": 2, "moved": 0}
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
    pick = (None, True, {"entry_id": sorrow.id}, None)
    for copy in (first, second):
        assert add(client, copy, pick).status_code == 200
    pane = client.get(f"/library/entries/{sorrow.id}/detail").text
    for copy in (first, second):
        assert f'/library/entries/{copy.id}/detail"' in pane
        assert "Games in this collection" in client.get(f"/library/entries/{copy.id}/detail").text
    assert "Games in this collection" not in pane


@pytest.mark.parametrize("bad", ["{", "[]", '{"igdb_id": 222654, "name": "x"}', '{"entry_id": 999999}'])
def test_a_bad_pick_adds_nothing_at_all(client, db_session, user, dmc, bad):
    good = offered(client, dmc)[1]["Devil May Cry"]
    data = {"pick": [json.dumps(good[2]), bad], "platform": [good[3], "0"]}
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
    assert client.post(f"/library/entries/{dmc.id}/collection-games", data={"pick": "{}", "platform": "0"}).status_code == 404


# --- the pane and the forms ---


def test_dlc_and_the_games_in_a_collection_are_separate_lists(client, db_session, user, dmc):
    own(db_session, user, "Theme Stylish!", source="steam", app="9", is_dlc=True, parent_id=dmc.release.game_id)
    pane = client.get(f"/library/entries/{dmc.id}/detail").text
    assert "Games in this collection <" not in pane and "Add games in this collection</a>" in pane, "empty box left out, menu item stays"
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
    html, rows = offered(client, box)
    assert {n: r[0] for n, r in rows.items()} == {"Castlevania: Aria of Sorrow": "GBA", "Haunted Castle Revisited": "Steam"}
    assert rows["Castlevania: Aria of Sorrow"][2]["igdb_id"] == 100, "the GBA game's own page, not the port's"
    add(client, box, rows["Castlevania: Aria of Sorrow"])
    assert "You already have 1" in offered(client, box)[0]


@pytest.mark.parametrize(
    ("g", "expected"),
    [
        (game(1, "Castlevania", 0, 1986, (FDS, 0), (NES, 200), (STEAM_PC, 9000)), "NES"),
        (game(1, "Akumajou Special", 0, 1990, (FAMICOM, 0)), "Famicom"),
        (game(1, "Halo 3", 0, 2007, (X360, 0), (STEAM_PC, 4600)), "Steam"),
        (game(1, "King's Quest V", 0, 1990, (DOS, 0), (NES, 700)), "Steam"),
        (game(1, "The Bard's Tale", 0, 1985, (APPLE, 0), (DOS, 700)), "Steam"),
        (game(1, "Street Fighter II", 0, 1991, (ARCADE, 0), (SNES, 400)), "Arcade"),
        (DMC[0], "Steam"),
    ],
)
def test_the_platform_is_what_the_version_was_built_for(client, db_session, user, platforms, g, expected):
    box = own(db_session, user, "Box", is_collection=True)
    assert pages_collections._suggest(db_session, g, box.release)[0].display_title == expected


def test_one_console_for_the_whole_list_beats_where_each_game_began(client, db_session, user, platforms, fake_igdb):
    fake_igdb.contents[1] = [
        game(10, "Golden Axe", 0, 1989, (ARCADE, 0), (GENESIS, 200), (STEAM_PC, 8000)),
        game(11, "ToeJam & Earl", 0, 1991, (GENESIS, 0), (STEAM_PC, 8000)),
    ]
    sega = own(db_session, user, "SEGA Mega Drive & Genesis Classics", igdb_id=1, is_collection=True)
    assert {r[0] for r in offered(client, sega)[1].values()} == {"Genesis"}


def test_history_tells_a_remaster_from_the_original():
    dmc3 = game(3, "Devil May Cry 3", 0, 2005, (PS2, 0))
    hd = later(game(222656, DMC[2]["name"], 9, 2012, (PS3, 2600), (X360, 2600), (STEAM_PC, 4800)), 3, dmc3)
    past = igdb.history(hd["versions"])
    assert past["original"]["platforms"] == [PS2]
    assert past["remade"]["kind"] == "Remastered" and past["remade"]["platforms"] == [PS3, X360]
    assert "remade" not in igdb.history(ARIA_PORT["versions"])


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


def test_a_game_sold_as_dlc_gets_its_own_entry_and_the_completion(client, db_session, user, halo):
    html, rows = offered(client, halo)
    assert "Its completion (Jun 22, 2021) will move to this game." in rows["Halo 3"][4]
    assert rows["Halo 4"][2]["dlc_entry_id"] is None
    assert halo.dlc.completions, "looking moves nothing"
    assert add(client, halo, rows["Halo 3"]).json() == {"added": 1, "linked": 0, "moved": 1}
    db_session.expire_all()
    (new,) = halo.members
    assert new.id != halo.dlc.id and halo.dlc.played_as is new and new.release.platform == "Steam"
    assert [c.completed_at.year for c in new.completions] == [2021] and halo.dlc.completions == []
    assert halo.waiting.library_entry_id == new.id, "the import row follows"
    assert len(halo.pack.completions) == 1, "a DLC that isn't a game keeps its own"
    assert "You already have 1." in offered(client, halo)[0]

    pane = client.get(f"/library/entries/{halo.id}/detail").text
    games, dlc = pane.split("Games in this collection <")[1].split(">DLC <")
    assert "Halo 3" in games and f"/library/entries/{halo.dlc.id}/detail" not in dlc and "Multiplayer" in dlc
    assert f"/library/entries/{new.id}/detail" in client.get(f"/library/entries/{halo.dlc.id}/detail").text
    assert "Owned as" in client.get(f"/library/entries/{new.id}/detail").text


def test_completions_cannot_go_on_a_dlc_that_has_its_game(client, db_session, user, halo):
    add(client, halo, offered(client, halo)[1]["Halo 3"])
    db_session.expire_all()
    new = halo.dlc.played_as
    r = client.post("/completions/log", data={"library_entry_id": halo.dlc.id, "completed_at": "2025-01-02"})
    assert r.status_code == 200
    db_session.expire_all()
    assert len(new.completions) == 2 and halo.dlc.completions == []
    found = client.get("/completions/games/search?q=halo", headers={"HX-Request": "true"}).text
    assert f"{new.id}" in found and f"({halo.dlc.id}," not in found
    steam = halo.release.platform_id
    assert importer._best_matching_entry(db_session, user.id, "Halo 3", steam).id == new.id
    # Any other DLC still takes them.
    client.post("/completions/log", data={"library_entry_id": halo.pack.id, "completed_at": "2025-01-02"})
    db_session.expire_all()
    assert len(halo.pack.completions) == 2


def test_the_dlc_must_belong_to_this_collection(client, db_session, user, halo):
    other = own(db_session, user, "Elsewhere", source="steam", app="3", is_dlc=True)
    row = offered(client, halo)[1]["Halo 4"]
    for wrong in (other.id, halo.id, 999999):
        bad = (*row[:2], {**row[2], "dlc_entry_id": wrong}, row[3])
        assert add(client, halo, bad).status_code == 400
    db_session.expire_all()
    assert halo.members == []


def test_names_that_differ_a_little_are_matched_only_when_nothing_else_fits(client, db_session, user, platforms, fake_igdb):
    box = own(db_session, user, "SEGA Classics", source="steam", app="34270", is_collection=True)
    names = ["Sonic 3 & Knuckles", "Altered Beast™", "Golden Axe™ II"]
    dlc = [dlc_of(db_session, user, box, n, str(i)) for i, n in enumerate(names, 50)]
    theirs = ("Sonic the Hedgehog 3 & Knuckles", "Altered Beast", "Golden Axe", "Sonic the Hedgehog")
    listed = [pages_collections.Listed(n, []) for n in theirs]
    assert pages_collections._sold_as_dlc(user, listed, dlc) == {0: dlc[0], 1: dlc[1]}


def test_a_collection_listed_as_dlc_finds_the_arcade_originals(client, db_session, user, platforms, fake_igdb, monkeypatch):
    stadium = own(db_session, user, "Capcom Arcade Stadium", source="steam", app="1515950", is_collection=True)
    fake_igdb.apps["1515950"] = {141546}
    commando = dlc_of(db_session, user, stadium, "Capcom Arcade Stadium：CAPTAIN COMMANDO", "4")
    mystery = dlc_of(db_session, user, stadium, "Capcom Arcade Stadium：GAN SUMOKU", "5")
    arcade = game(500, "Captain Commando", 0, 1991, (ARCADE, 0), (SNES, 1200))
    monkeypatch.setattr(igdb, "games_sold_as_dlc", lambda c, s, i: [(900, "Captain Commando", arcade), (901, "Gan Sumoku", None)])
    html, rows = offered(client, stadium)
    assert rows["Captain Commando"][0] == "Arcade" and rows["Captain Commando"][2]["dlc_entry_id"] == commando.id
    assert 'data-coll-find="Gan Sumoku"' in html and f'data-dlc="{mystery.id}"' in html
    # What the search result for it brings back.
    fake_igdb.contents[0] = [game(501, "Gun.Smoke", 0, 1985, (ARCADE, 0))]
    row = client.get(f"/library/entries/{stadium.id}/collection-games/row?igdb_id=501&dlc_entry_id={mystery.id}").text
    assert f"&#34;dlc_entry_id&#34;: {mystery.id}" in row and "You have this as DLC" in row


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
    past = {"original": {"platforms": [PS2, DOS], "year": 2005}, "remade": {"kind": "Remastered", "platforms": [PS3, X360], "year": 2012}}
    hd.release.raw_data = {"igdb": {"year": 2012, "history": past}}
    plain = own(db_session, user, "Unknown to IGDB", source="steam", app="2")
    plain.release.raw_data = {"appdetails": {"release_date": {"date": "Jan 5, 2020"}}}
    done = models.Completion(user_id=user.id, library_entry_id=hd.id, completed_at=datetime.date(2018, 3, 1))
    db_session.add(done)
    db_session.commit()
    expected = ["Original release PS2 PC", "Release year 2005", "Remastered 2012 PS3 Xbox 360", "On Steam March 13, 2018"]
    for url in (f"/library/entries/{hd.id}/detail", f"/completions/{done.id}/detail"):
        html = client.get(url).text
        assert lines(html) == expected and "release-lines" not in html.replace("cgt-release-lines", "")
    assert lines(client.get(f"/library/entries/{plain.id}/detail").text) == ["Released January 5, 2020"]
    assert lines(client.get(f"/library/entries/{box.id}/detail").text) == ["Released March 13, 2018"]


def test_history_is_asked_for_once(client, db_session, user, platforms, monkeypatch):
    entry = own(db_session, user, "Halo 3", igdb_id=987)
    asked = []
    past = {"original": {"platforms": [X360], "year": 2007}}
    monkeypatch.setattr(igdb, "histories", lambda c, s, ids: asked.append(ids) or {987: past})
    url = f"/library/entries/{entry.id}/release-lines"
    assert f'hx-get="{url}"' in client.get(f"/library/entries/{entry.id}/detail").text
    assert lines(client.get(url).text) == ["Original release Xbox 360", "Release year 2007"]
    client.get(url)
    assert asked == [[987]]
    assert url not in client.get(f"/library/entries/{entry.id}/detail").text


def test_new_games_are_saved_in_a_few_requests(client, db_session, user, monkeypatch):
    entries = [own(db_session, user, f"Game {i}", igdb_id=i) for i in (1, 2, 3)]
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


def test_only_games_go_in_collections(client, db_session, user, gow):
    box = own(db_session, user, "Box", platform="PS3", is_collection=True)
    dlc = own(db_session, user, "Pack", platform="PS3", is_dlc=True)
    good = picks(client.get(f"/library/entries/{gow.id}/in-collections").text)["God of War Collection"]
    for wrong in (box, dlc):
        assert client.get(f"/library/entries/{wrong.id}/in-collections").status_code == 404
        assert put(client, wrong, good).status_code == 404
        assert "Put in a collection" not in client.get(f"/library/entries/{wrong.id}/detail").text
    assert "Put in a collection" in client.get(f"/library/entries/{gow.id}/detail").text
    for bad in (gow.id, dlc.id, 99999):
        assert put(client, gow, good, ({"entry_id": bad, "name": "x"}, [], "")).status_code == 400
    assert put(client, gow).status_code == 400
    db_session.expire_all()
    assert gow.collections == [], "one bad pick saves none of them"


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
