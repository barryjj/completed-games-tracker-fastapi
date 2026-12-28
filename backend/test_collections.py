# pyright: reportOptionalSubscript=false, reportOptionalMemberAccess=false
"""Collections: who is in which one, and adding the games in one (#153, #235)."""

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

from backend import igdb, importer, match_review, models, pages_common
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
    monkeypatch.setattr(igdb, "save_igdb_cover", lambda *a: None)
    monkeypatch.setattr(igdb, "save_igdb_metadata", lambda *a: None)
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
    assert add(client, dmc, rows["Devil May Cry"]).json() == {"added": 0, "linked": 1}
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
    assert add(client, dmc, *picks).json() == {"added": 2, "linked": 0}
    assert add(client, dmc, *picks).json() == {"added": 0, "linked": 2}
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
