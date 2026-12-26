# pyright: reportOptionalSubscript=false, reportOptionalMemberAccess=false
"""Hidden games review: what gets asked about, and what an answer changes."""

import re

import pytest

from backend import models, pages_hidden, steam
from backend.test_pages import _signup_and_login


@pytest.fixture
def user(client, db_session):
    _signup_and_login(client)
    return db_session.query(models.User).one()


def _add(db, user, title, *, parent=None, app_type="dlc", hidden=True, by_hand=False, playtime=None, description=None):
    game = models.Game(title=title, is_dlc=app_type != "game", parent_id=parent.release.game_id if parent else None)
    db.add(game)
    db.flush()
    raw = {"appdetails": {"type": app_type}} if app_type else {}
    if description:
        raw["appdetails"]["short_description"] = description
    release = models.GameRelease(game_id=game.id, platform="Steam", source="steam", external_id=str(game.id), raw_data=raw)
    db.add(release)
    db.flush()
    entry = models.UserLibraryEntry(
        user_id=user.id,
        release_id=release.id,
        import_source="steam_import",
        is_hidden=hidden,
        is_hidden_user_set=by_hand,
        playtime_minutes=playtime,
    )
    db.add(entry)
    db.commit()
    return entry


def _decide(client, ids, action, **extra):
    ids = ",".join(str(i) for i in ids)
    return client.post("/tools/hidden/decide", data={"ids": ids, "action": action, **extra}, headers={"HX-Request": "true"})


def _worth(db, user):
    return {r.title for r in pages_hidden._load_rows(db, user) if r.worth}


# --- what gets asked about ---


def test_worth_checking_asks_about_playable_packs_only(user, db_session):
    base = _add(db_session, user, "Batman: Arkham Knight", app_type="game", hidden=False)
    for name in ("Red Hood Story Pack", "Bat-Family Skin Pack", "Season Pass", "Expansion Pass", "Story Soundtrack"):
        _add(db_session, user, f"Batman: Arkham Knight - {name}", parent=base)
    assert _worth(db_session, user) == {"Batman: Arkham Knight - Red Hood Story Pack"}


def test_the_base_games_own_name_is_not_evidence(user, db_session):
    base = _add(db_session, user, "Ruined King: A League of Legends Story", app_type="game", hidden=False)
    _add(db_session, user, "Ruined King: A League of Legends Story - Ruination Starter Pack", parent=base)
    assert _worth(db_session, user) == set()


def test_listed_as_a_game_or_played_is_worth_checking(user, db_session):
    _add(db_session, user, "Bigscreen Beta", app_type="game")
    _add(db_session, user, "Skullgirls Endless Beta", app_type="beta", playtime=27)
    _add(db_session, user, "Some Other Beta", app_type="beta")
    assert _worth(db_session, user) == {"Bigscreen Beta", "Skullgirls Endless Beta"}


def test_hidden_by_hand_is_never_asked_about(user, db_session):
    _add(db_session, user, "Bigscreen Beta", app_type="game", by_hand=True)
    assert pages_hidden.hidden_counts(db_session, user)["worth"] == 0
    assert pages_hidden.hidden_counts(db_session, user)["all"] == 1


@pytest.mark.parametrize(
    ("title", "app_type", "why"),
    [
        ("App 298981", "", "unnamed"),
        ("Hitman Beta", "game", "beta"),
        ("Amnesia Fortnight", "episode", "video"),
        ("DOOM Soundtrack", "dlc", "sound"),
        ("Saints Row - Costume Pack", "dlc", "skins"),
        ("Saints Row - Season Pass", "dlc", "packs"),
    ],
)
def test_every_entry_has_one_reason(title, app_type, why):
    assert pages_hidden._why(title, app_type) == why


@pytest.mark.parametrize(
    ("title", "base", "short"),
    [
        ("Dinosaur Hunt - Guns Expansion Pack", "Dinosaur Hunt", "Guns Expansion Pack"),
        ("Dungeon Defenders Halloween Mission Pack", "Dungeon Defenders", "Halloween Mission Pack"),
        ("Portal2 Pack", "Portal", "Portal2 Pack"),
        ("The Phantom Limb Level Pack", "LEGO STAR WARS: The Force Awakens", "The Phantom Limb Level Pack"),
        ("Dinosaur Hunt", "Dinosaur Hunt", "Dinosaur Hunt"),
    ],
)
def test_names_drop_the_base_game(title, base, short):
    assert pages_hidden._short_name(title, base) == short


# --- answers ---


def test_show_and_keep_change_only_their_own_row(client, user, db_session):
    base = _add(db_session, user, "Batman: Arkham Knight", app_type="game", hidden=False)
    red = _add(db_session, user, "Batman: Arkham Knight - Red Hood Story Pack", parent=base)
    harley = _add(db_session, user, "Batman: Arkham Knight - Harley Quinn Story Pack", parent=base)

    r = _decide(client, [red.id], "show")
    assert r.status_code == 200
    assert f'id="hid-{red.id}"' in r.text and "In your library" in r.text
    assert f'id="hid-{harley.id}"' not in r.text
    db_session.expire_all()
    assert (red.is_hidden, red.is_hidden_user_set) == (False, True)
    assert (harley.is_hidden, harley.is_hidden_user_set) == (True, False)

    _decide(client, [harley.id], "keep")
    db_session.expire_all()
    assert (harley.is_hidden, harley.is_hidden_user_set) == (True, True)
    assert _worth(db_session, user) == set()


def test_auto_hide_leaves_a_shown_entry_alone(client, user, db_session):
    entry = _add(db_session, user, "Fable III - Understone Quest Pack")
    _decide(client, [entry.id], "show")
    db_session.expire_all()
    steam._apply_auto_hide(entry.release, {"type": "dlc"})
    assert entry.is_hidden is False


@pytest.mark.parametrize("action", ["show", "keep"])
def test_undo_puts_back_an_automatic_hide(client, user, db_session, action):
    entry = _add(db_session, user, "Fable III - Understone Quest Pack")
    assert '"was": "auto"' in _decide(client, [entry.id], action).text
    _decide(client, [entry.id], "undo", was="auto")
    db_session.expire_all()
    assert (entry.is_hidden, entry.is_hidden_user_set) == (True, False)


def test_undo_puts_back_one_you_hid_yourself(client, user, db_session):
    entry = _add(db_session, user, "Bigscreen Beta", app_type="game", by_hand=True)
    assert '"was": "hand"' in _decide(client, [entry.id], "show").text
    _decide(client, [entry.id], "undo", was="hand")
    db_session.expire_all()
    assert (entry.is_hidden, entry.is_hidden_user_set) == (True, True)


def test_undo_never_hides_a_game_nobody_answered_about(client, user, db_session):
    entry = _add(db_session, user, "Elden Ring", app_type="game", hidden=False)
    _decide(client, [entry.id], "undo")
    db_session.expire_all()
    assert (entry.is_hidden, entry.is_hidden_user_set) == (False, False)


def test_decide_ignores_other_peoples_entries(client, user, db_session):
    other = models.User(name="other", username="other")
    db_session.add(other)
    db_session.commit()
    entry = _add(db_session, other, "Bigscreen Beta", app_type="game")
    assert _decide(client, [entry.id], "show").status_code == 404
    db_session.expire_all()
    assert entry.is_hidden is True


def test_decide_rejects_an_unknown_action(client, user, db_session):
    entry = _add(db_session, user, "Bigscreen Beta", app_type="game")
    assert _decide(client, [entry.id], "delete").status_code == 422


# --- the page ---


def test_list_groups_under_the_base_game(client, user, db_session):
    base = _add(db_session, user, "Dinosaur Hunt", app_type="game", hidden=False)
    for kind in ("Guns", "Stegosaurus"):
        _add(db_session, user, f"Dinosaur Hunt - {kind} Expansion Pack", parent=base)
    _add(db_session, user, "Battlefield 1 Expansion Pack")
    r = client.get("/tools/hidden", headers={"HX-Request": "true"})
    # A box each; the entry with no base game is just its line, no header.
    assert r.text.count("data-hid-group=") == 2
    assert r.text.count('class="cgt-hid-head"') == 1
    assert ">Guns Expansion Pack<" in r.text


def test_cards_are_one_per_base_game_and_one_per_entry_without(client, user, db_session):
    base = _add(db_session, user, "Dinosaur Hunt", app_type="game", hidden=False)
    for kind in ("Guns", "Stegosaurus"):
        _add(db_session, user, f"Dinosaur Hunt - {kind} Expansion Pack", parent=base)
    _add(db_session, user, "Battlefield 1 Expansion Pack")
    _add(db_session, user, "Fable III - Understone Quest Pack")
    r = client.get("/tools/hidden?view=card")
    assert re.findall(r'data-pos="(\d+)"', r.text) == ["0", "1", "2"]
    assert r.text.count("cgt-match-card--active") == 1
    # The layout is remembered.
    assert "hid-stack" in client.get("/tools/hidden").text


@pytest.mark.parametrize("url", ["/tools/hidden?view=list", "/tools/hidden?view=card", "/tools/hidden?tab=all"])
def test_every_row_says_what_it_is(client, user, db_session, url):
    base = _add(db_session, user, "Evil Genius 2", app_type="game", hidden=False)
    _add(db_session, user, "Evil Genius 2: Oceans Campaign Pack", parent=base, description="A new Lair &amp; story Campaign.")
    _add(db_session, user, "Crucible Beta", app_type="game", description="A team-based shooter.")
    _add(db_session, user, "Fable III - Understone Quest Pack")
    text = client.get(url).text
    assert "A new Lair &amp; story Campaign." in text and "A team-based shooter." in text
    assert text.count("No description saved") == 1
    assert text.count("tag-dlc") == 2 and text.count("tag-game") == 1


def test_a_decided_row_keeps_its_description(client, user, db_session):
    entry = _add(db_session, user, "Evil Genius 2: Oceans Campaign Pack", description="A story Campaign.")
    decided = _decide(client, [entry.id], "keep").text
    assert "A story Campaign." in decided and "Kept hidden" in decided and ">Show it<" not in decided
    assert "A story Campaign." in _decide(client, [entry.id], "undo").text


def test_shown_by_you_lists_only_what_the_user_unhid(client, user, db_session):
    base = _add(db_session, user, "Xotic", app_type="game", hidden=False)
    for name in ("Pipe Works", "Temple Crypt"):
        _add(db_session, user, f"Xotic DLC: {name} Expansion Pack", parent=base, hidden=False, by_hand=True)
    _add(db_session, user, "DOOM Soundtrack")
    _add(db_session, user, "Bigscreen Beta", app_type="game", by_hand=True)
    r = client.get("/tools/hidden?tab=shown", headers={"HX-Request": "true"}).text
    assert len(re.findall(r'id="hid-\d+"', r)) == 2 and "Pipe Works" in r and "Temple Crypt" in r
    assert r.count(">Hide it<") == 2 and ">Hide all<" in r
    assert ">Show it<" not in r and ">Show all<" not in r
    # Undo all has to say what it's putting back, or it would hide them.
    assert 'action: "undo", was: "shown"' in r
    assert pages_hidden.hidden_counts(db_session, user)["shown"] == 2


def test_hiding_a_shown_entry_can_be_undone(client, user, db_session):
    entry = _add(db_session, user, "Fable III - Understone Quest Pack", hidden=False, by_hand=True)
    hid = _decide(client, [entry.id], "keep").text
    assert '"was": "shown"' in hid and ">Hidden<" in hid
    db_session.expire_all()
    assert (entry.is_hidden, entry.is_hidden_user_set) == (True, True)
    back = _decide(client, [entry.id], "undo", was="shown").text
    assert ">Hide it<" in back and ">Show it<" not in back
    db_session.expire_all()
    assert (entry.is_hidden, entry.is_hidden_user_set) == (False, True)


def test_everything_leaves_unnamed_out_until_asked(client, user, db_session):
    _add(db_session, user, "App 298981", app_type="")
    _add(db_session, user, "DOOM Soundtrack")
    r = client.get("/tools/hidden?tab=all")
    assert "DOOM Soundtrack" in r.text and "App 298981" not in r.text
    r = client.get("/tools/hidden?tab=all&why=unnamed")
    assert "App 298981" in r.text and "DOOM Soundtrack" not in r.text


def test_search_finds_entries_by_their_base_game(client, user, db_session):
    base = _add(db_session, user, "LEGO STAR WARS: The Force Awakens", app_type="game", hidden=False)
    _add(db_session, user, "The Phantom Limb Level Pack", parent=base)
    _add(db_session, user, "DOOM Soundtrack")
    r = client.get("/tools/hidden?tab=all&q=force awakens", headers={"HX-Request": "true"})
    assert "Phantom Limb" in r.text and "DOOM" not in r.text


def test_paging_skips_nothing_when_rows_are_decided(client, user, db_session, monkeypatch):
    """The next page starts after the last row on screen, even when rows above
    it (and that row itself) have since been shown and left the list."""
    monkeypatch.setattr(pages_hidden, "_PAGE_SIZE", 3)
    base = _add(db_session, user, "Rock Band", app_type="game", hidden=False)
    entries = [_add(db_session, user, f"Rock Band - Pack {i}", parent=base) for i in range(6)]
    first = client.get("/tools/hidden?tab=all").text
    more = re.search(r'hx-get="(/tools/hidden/more[^"]+)"', first).group(1).replace("&amp;", "&")
    _decide(client, [e.id for e in entries[:3]], "show")
    r = client.get(more, headers={"HX-Request": "true"}).text
    assert re.findall(r'id="hid-(\d+)"', r) == [str(e.id) for e in entries[3:]]
    # Same base game as the last row on screen, so they join its box.
    kids = f"hid-kids-g{base.release.game_id}"
    assert f'id="{kids}"' in first
    assert f'hx-swap-oob="beforeend:#{kids}"' in r and "cgt-hid-head" not in r


def test_tools_and_home_show_the_count_only_when_there_is_one(client, user, db_session):
    assert "/tools/hidden" not in client.get("/tools").text
    entry = _add(db_session, user, "Bigscreen Beta", app_type="game")
    assert "Worth checking" in client.get("/tools").text
    assert "/tools/hidden" in client.get("/").text
    _decide(client, [entry.id], "keep")
    assert "/tools/hidden" not in client.get("/").text


def test_tools_cards_sit_in_their_accounts_row(client, user, db_session):
    user.psn_npsso = "x"
    _add(db_session, user, "Bigscreen Beta", app_type="game")
    text = client.get("/tools").text
    order = ["Steam sync", "Match review", "Hidden games", "Artwork", "PSN sync", "PSN review", "Spreadsheet import"]
    titles = [
        re.sub(r"<svg.*?</svg>|<span.*?</span>", "", t, flags=re.S).strip()
        for t in re.findall(r'cgt-tool-card__title">(.*?)</div>', text, re.S)
    ]
    assert titles == order
    assert text.count("cgt-tool-card--account") == 2
