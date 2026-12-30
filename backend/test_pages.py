# pyright: reportOptionalSubscript=false, reportOptionalMemberAccess=false
import datetime
import re

import pytest

from backend import models


def _signup_and_login(client, username="testuser", password="testpass"):
    """Helper: create account and return an authenticated client session."""
    client.post("/signup", data={"username": username, "password": password, "password_confirm": password})
    r = client.post("/login", data={"username": username, "password": password}, follow_redirects=False)
    token = r.cookies["session"]
    client.cookies.set("session", token)
    return token


def _add_game(db, user, title="Elden Ring", platform="Steam"):
    game = models.Game(title=title)
    db.add(game)
    db.flush()
    release = models.GameRelease(game_id=game.id, platform=platform, source="manual")
    db.add(release)
    db.flush()
    entry = models.UserLibraryEntry(user_id=user.id, release_id=release.id, import_source="manual")
    db.add(entry)
    db.commit()
    db.refresh(entry)
    return entry


# --- login / logout ---


def test_login_page_loads(client):
    r = client.get("/login", follow_redirects=False)
    assert r.status_code == 200
    assert b"Sign In" in r.content


def test_login_valid_credentials(client):
    client.post("/signup", data={"username": "u1", "password": "pw", "password_confirm": "pw"})
    r = client.post("/login", data={"username": "u1", "password": "pw"}, follow_redirects=False)
    assert r.status_code == 302
    assert r.headers["location"] == "/"
    assert "session" in r.cookies


def test_login_invalid_credentials(client):
    r = client.post("/login", data={"username": "nobody", "password": "bad"}, follow_redirects=False)
    assert r.status_code == 401
    assert b"Invalid" in r.content


def test_logout_clears_cookie(client):
    _signup_and_login(client)
    r = client.get("/logout", follow_redirects=False)
    assert r.status_code == 302
    assert r.headers["location"] == "/login"


# --- auth redirects ---


def test_library_requires_auth(client):
    r = client.get("/library", follow_redirects=False)
    assert r.status_code == 302
    assert "/login" in r.headers["location"]


def test_completions_requires_auth(client):
    r = client.get("/completions", follow_redirects=False)
    assert r.status_code == 302
    assert "/login" in r.headers["location"]


def test_root_requires_auth(client):
    r = client.get("/", follow_redirects=False)
    assert r.status_code == 302
    assert "/login" in r.headers["location"]


def test_home_page_loads(client):
    _signup_and_login(client)
    r = client.get("/")
    assert r.status_code == 200
    assert b"This year" in r.content
    assert b"Recently completed" in r.content
    assert b"Needs attention" in r.content


# --- library page ---


def test_library_page_loads(client):
    _signup_and_login(client)
    r = client.get("/library")
    assert r.status_code == 200
    assert b"Library" in r.content


def test_add_game_to_library(client):
    _signup_and_login(client)
    r = client.post("/library/games", data={"title": "Elden Ring", "platform": "Steam"})
    assert r.status_code == 200
    assert b"Elden Ring" in r.content
    assert b"Steam" in r.content


def test_add_game_appears_in_library(client):
    _signup_and_login(client)
    client.post("/library/games", data={"title": "Hollow Knight", "platform": "Switch"})
    r = client.get("/library")
    assert b"Hollow Knight" in r.content
    assert b"Switch" in r.content


def test_add_dlc_type(client):
    _signup_and_login(client)
    r = client.post("/library/games", data={"title": "Shadow of the Erdtree", "platform": "Steam", "is_dlc": "true"})
    assert r.status_code == 200
    assert b"DLC" in r.content


def test_add_collection_type(client):
    _signup_and_login(client)
    r = client.post("/library/games", data={"title": "Castlevania Anniversary Collection", "platform": "Steam", "is_collection": "true"})
    assert r.status_code == 200
    assert b'tag-collection">Collection' in r.content


def test_collection_not_auto_detected_server_side(client):
    _signup_and_login(client)
    r = client.post("/library/games", data={"title": "Castlevania Anniversary Collection", "platform": "Steam"})
    assert r.status_code == 200
    # is_collection only set when checkbox is explicitly submitted
    assert b'tag-collection">Collection' not in r.content


# --- completions page ---


def test_completions_page_loads(client):
    _signup_and_login(client)
    r = client.get("/completions")
    assert r.status_code == 200
    assert b"Completions" in r.content


def test_completions_offers_the_mosaic_at_the_end_of_the_filters(client):
    _signup_and_login(client)
    body = client.get("/completions?view_mode=grid_v").text
    assert body.index('id="comp-remember-filters"') < body.index('data-bs-target="#mosaicModal"') < body.index('id="comp-view-drawer"')
    assert body.count('id="mosaicModal"') == 1


@pytest.mark.parametrize(("view", "shape"), [("grid_v", "v"), ("grid_h", "h")])
def test_mosaic_opens_on_the_covers_the_grid_shows(client, view, shape):
    _signup_and_login(client)
    body = client.get(f"/completions?view_mode={view}").text
    assert f'state = {{ shape: "{shape}"' in body
    pressed = re.findall(r'data-mosaic="shape" data-value="(.)"\s+aria-pressed="true"', body)
    assert pressed == [shape]


def test_completions_list_view_has_no_mosaic(client):
    _signup_and_login(client)
    assert "mosaicModal" not in client.get("/completions?view_mode=list").text


def test_completions_grid_view_renders(client):
    _signup_and_login(client)
    r = client.get("/completions?view_mode=grid_v")
    assert r.status_code == 200
    # Grid class on the container — list view uses a <table> instead.
    assert b"cgt-library-grid--grid_v" in r.content


def test_completions_invalid_view_mode_falls_back_to_list(client):
    _signup_and_login(client)
    r = client.get("/completions?view_mode=diagonal")
    assert r.status_code == 200
    # Falls back to list — no grid container.
    assert b"cgt-library-grid--grid" not in r.content


def test_completions_year_default_hides_past_year_completion(client, db_session):
    token = _signup_and_login(client)
    user = db_session.query(models.User).filter_by(api_token=token).first()
    entry = _add_game(db_session, user, title="Old Game From The Past")
    db_session.add(models.Completion(user_id=user.id, library_entry_id=entry.id, completed_at=datetime.date(2020, 5, 1)))
    db_session.commit()

    r = client.get("/completions")
    assert b"Old Game From The Past" not in r.content


def test_completions_all_time_shows_past_year_completion(client, db_session):
    token = _signup_and_login(client)
    user = db_session.query(models.User).filter_by(api_token=token).first()
    entry = _add_game(db_session, user, title="Old Game From The Past")
    db_session.add(models.Completion(user_id=user.id, library_entry_id=entry.id, completed_at=datetime.date(2020, 5, 1)))
    db_session.commit()

    r = client.get("/completions?range=all")
    assert b"Old Game From The Past" in r.content


# --- completions date range (#231) ---


def _three_years(client, db_session):
    """One completion this year, one last year, one in 2015."""
    token = _signup_and_login(client)
    user = db_session.query(models.User).filter_by(api_token=token).first()
    year = datetime.date.today().year
    for title, when in (
        ("Game This Year", datetime.date(year, 1, 1)),
        ("Game Last Year", datetime.date(year - 1, 6, 15)),
        ("Game From 2015", datetime.date(2015, 3, 9)),
    ):
        entry = _add_game(db_session, user, title=title)
        db_session.add(models.Completion(user_id=user.id, library_entry_id=entry.id, completed_at=when))
    db_session.commit()


def _shown(r):
    return {t for t in ("Game This Year", "Game Last Year", "Game From 2015") if t.encode() in r.content}


def _range_label(r):
    inner = r.text.split('id="comp-range-label">', 1)[1].split("</button>", 1)[0]
    return " ".join(re.sub(r"<[^>]+>", "", inner).split())


def test_completions_range_default_is_this_year_and_never_fills_the_fields(client, db_session):
    """The this-year default is applied on the server. It used to be written
    back into the From box, so it looked like something the user had typed."""
    _three_years(client, db_session)
    r = client.get("/completions")
    assert _shown(r) == {"Game This Year"}
    assert b'id="comp-range" name="range" value="year"' in r.content
    assert _range_label(r) == "This year"
    assert b'name="completed_from" value="" disabled' in r.content
    assert b'name="completed_to" value="" disabled' in r.content


def test_completions_range_presets(client, db_session):
    _three_years(client, db_session)
    assert _shown(client.get("/completions?range=last_year")) == {"Game Last Year"}
    assert _shown(client.get("/completions?range=all")) == {"Game This Year", "Game Last Year", "Game From 2015"}


def test_completions_range_custom_uses_the_dates_and_shows_them(client, db_session):
    _three_years(client, db_session)
    r = client.get("/completions?range=custom&completed_from=2015-01-01&completed_to=2015-12-31")
    assert _shown(r) == {"Game From 2015"}
    # The button shows the readable form; only the hidden value is ISO.
    assert _range_label(r) == "Jan 1, 2015 → Dec 31, 2015"
    assert b'name="completed_from" value="2015-01-01">' in r.content


def test_completions_range_custom_can_be_open_ended(client, db_session):
    _three_years(client, db_session)
    r = client.get("/completions?range=custom&completed_from=&completed_to=2015-12-31")
    assert _shown(r) == {"Game From 2015"}
    assert _range_label(r) == "Any → Dec 31, 2015"


def test_completions_sort_stays_outside_the_swapped_area(client, db_session):
    """htmx binds #comp-sort's trigger once, at load. Inside the swap target the
    select would be replaced by a copy nothing listens to. The count sits
    beside it, so the form has to refresh that out of band."""
    _three_years(client, db_session)
    html = client.get("/completions?range=all&sort=title_asc").text
    swapped = html.index('id="completions-content"')
    assert html.index('id="comp-count"') < html.index('id="comp-sort"') < swapped
    assert 'name="sort" form="comp-filters-form"' in html
    assert 'hx-select-oob="#comp-count"' in html
    # The remember script looks the select up as it runs, so it comes after it.
    assert html.index('id="comp-sort"') < html.index("{name:'sort',el:'comp-sort'}")
    assert "3 completions" in html


def test_completions_empty_message_tells_filters_from_a_new_account(client, db_session):
    """An empty range used to say "No completions logged yet." as if there
    were none at all."""
    _signup_and_login(client)
    assert b"No completions logged yet." in client.get("/completions").content
    client.cookies.clear()
    _three_years(client, db_session)
    r = client.get("/completions?range=custom&completed_from=2001-01-01&completed_to=2001-12-31")
    assert b"Nothing matches these filters." in r.content
    assert b"No completions logged yet." not in r.content


def test_completions_range_dates_without_a_range_count_as_custom(client, db_session):
    """An old link (dates, no range) still filters by its dates."""
    _three_years(client, db_session)
    r = client.get("/completions?completed_from=2015-01-01&completed_to=2015-12-31")
    assert _shown(r) == {"Game From 2015"}
    assert b'id="comp-range" name="range" value="custom"' in r.content


def test_completions_range_ignores_dates_outside_custom(client, db_session):
    _three_years(client, db_session)
    r = client.get("/completions?range=last_year&completed_from=2015-01-01")
    assert _shown(r) == {"Game Last Year"}


def test_completions_range_bad_dates_are_ignored_not_a_500(client, db_session):
    _three_years(client, db_session)
    r = client.get("/completions?range=custom&completed_from=banana&completed_to=2015-13-45")
    assert r.status_code == 200
    assert _shown(r) == {"Game This Year", "Game Last Year", "Game From 2015"}


def test_completions_range_is_remembered_with_its_dates(client, db_session):
    """A remembered Custom range comes back with its dates. It used to be
    stored blank (the dates weren't kept), so it reverted to This year."""
    _three_years(client, db_session)
    client.cookies.set("cgt-completions-remember", "1")
    client.cookies.set("cgt-completions-range", "last_year")
    assert _shown(client.get("/completions")) == {"Game Last Year"}
    client.cookies.set("cgt-completions-range", "custom")
    client.cookies.set("cgt-completions-completed_from", "2015-01-01")
    client.cookies.set("cgt-completions-completed_to", "2015-12-31")
    r = client.get("/completions")
    assert _shown(r) == {"Game From 2015"}
    assert _range_label(r) == "Jan 1, 2015 → Dec 31, 2015"
    # Any of the three in the request wins over all three cookies: a preset...
    assert _shown(client.get("/completions?range=all")) == {"Game This Year", "Game Last Year", "Game From 2015"}
    # ...or an old link carrying only a date.
    assert _shown(client.get("/completions?completed_from=2026-01-01")) == _shown(
        client.get("/completions?range=custom&completed_from=2026-01-01&completed_to=")
    )
    # Remember off: nothing comes back.
    client.cookies.set("cgt-completions-remember", "")
    assert _shown(client.get("/completions")) == {"Game This Year"}


def test_no_native_date_controls_left(client, db_session):
    """#231: every date is the in-house field. The import edit modal is
    checked by rendering it, since it needs a candidate to reach by URL."""
    from backend.pages_common import templates

    _signup_and_login(client)
    assert b'type="date"' not in client.get("/completions").content
    row = type("Row", (), {"id": 1, "completed_at": datetime.date(2015, 3, 9), "playthroughs": "1", "raw_notes": ""})()
    candidate = type("Candidate", (), {"id": 1, "raw_title": "x", "raw_platform": "", "rows": [row]})()
    html = templates.env.get_template("partials/_import_edit_modal.html").render(candidate=candidate, platforms=[])
    assert 'type="date"' not in html
    assert 'name="row_date" value="2015-03-09"' in html
    assert 'value="Mar 9, 2015"' in html


def test_log_completion_reset_reads_today_from_the_clock(client, db_session):
    """The form's reset used the date the page was rendered with, so a page
    left open past midnight offered yesterday until a full reload."""
    _signup_and_login(client)
    html = client.get("/completions").text
    reset = html.split("function resetCompletionForm()", 1)[1].split("\n}", 1)[0]
    assert "cgtDate.set('completed-at-input', cgtDate.todayIso());" in reset
    assert datetime.date.today().isoformat() not in reset


def test_log_completion(client, db_session):
    token = _signup_and_login(client)
    user = models.User.__new__(models.User)
    user = db_session.query(models.User).filter_by(api_token=token).first()
    entry = _add_game(db_session, user)

    r = client.post(
        "/completions/log",
        data={
            "library_entry_id": entry.id,
            "completed_at": "2026-01-15",
            "playthroughs": "1",
            "notes": "Platinum",
        },
    )
    assert r.status_code == 200
    assert b"Elden Ring" in r.content
    assert b"Platinum" in r.content


def test_log_completion_appears_in_list(client, db_session):
    token = _signup_and_login(client)
    user = db_session.query(models.User).filter_by(api_token=token).first()
    entry = _add_game(db_session, user, title="Astro Bot", platform="PS5")

    client.post(
        "/completions/log",
        data={
            "library_entry_id": entry.id,
            "completed_at": "2026-01-04",
            "playthroughs": "1",
            "notes": "Platinum + DLC",
        },
    )
    r = client.get("/completions")
    assert b"Astro Bot" in r.content
    assert b"PS5" in r.content
    assert b"Platinum + DLC" in r.content


# --- completion game search ---


def test_completion_search_returns_match(client, db_session):
    token = _signup_and_login(client)
    user = db_session.query(models.User).filter_by(api_token=token).first()
    _add_game(db_session, user, title="Elden Ring", platform="Steam")
    _add_game(db_session, user, title="Hollow Knight", platform="Switch")

    r = client.get("/completions/games/search?q=elden")
    assert r.status_code == 200
    assert b"Elden Ring" in r.content
    assert b"Hollow Knight" not in r.content


def test_completion_search_empty_query_returns_empty(client):
    _signup_and_login(client)
    r = client.get("/completions/games/search?q=")
    assert r.status_code == 200
    assert b"list-group-item" not in r.content


def test_completion_search_no_match(client, db_session):
    token = _signup_and_login(client)
    user = db_session.query(models.User).filter_by(api_token=token).first()
    _add_game(db_session, user, title="Elden Ring", platform="Steam")

    r = client.get("/completions/games/search?q=xyzzy")
    assert r.status_code == 200
    assert b"Elden Ring" not in r.content


def test_completion_search_requires_auth(client):
    r = client.get("/completions/games/search?q=test", follow_redirects=False)
    assert r.status_code == 302
    assert "/login" in r.headers["location"]


# --- completion edit / delete ---


def _log_completion(client, entry_id, date="2026-01-15"):
    return client.post(
        "/completions/log",
        data={
            "library_entry_id": entry_id,
            "completed_at": date,
            "playthroughs": "1",
            "notes": "test note",
        },
    )


def test_delete_completion(client, db_session):
    token = _signup_and_login(client)
    user = db_session.query(models.User).filter_by(api_token=token).first()
    entry = _add_game(db_session, user)
    r = _log_completion(client, entry.id)
    completion_id = db_session.query(models.Completion).filter_by(user_id=user.id).first().id

    r = client.delete(f"/completions/{completion_id}")
    assert r.status_code == 200
    assert db_session.query(models.Completion).filter_by(id=completion_id).first() is None


def test_delete_completion_other_user(client, db_session):
    token = _signup_and_login(client, username="u1")
    user = db_session.query(models.User).filter_by(api_token=token).first()
    entry = _add_game(db_session, user)
    _log_completion(client, entry.id)
    completion_id = db_session.query(models.Completion).filter_by(user_id=user.id).first().id

    _signup_and_login(client, username="u2")
    r = client.delete(f"/completions/{completion_id}")
    assert r.status_code == 200
    assert db_session.query(models.Completion).filter_by(id=completion_id).first() is not None


def test_manual_add_marks_all_fields_user_set(client, db_session):
    """Manually added games shouldn't be touched by any heuristic — every
    user-set flag flips to True on create."""
    token = _signup_and_login(client)
    user = db_session.query(models.User).filter_by(api_token=token).first()
    r = client.post(
        "/library/games",
        data={
            "title": "Custom Title",
            "platform": "Switch",
            "is_dlc": "false",
            "is_collection": "false",
        },
    )
    assert r.status_code == 200
    game = db_session.query(models.Game).filter_by(title="Custom Title").first()
    assert game is not None
    assert game.display_name == "Custom Title"
    assert game.display_name_user_set is True
    assert game.is_dlc_user_set is True
    assert game.is_collection_user_set is True
    assert game.parent_id_user_set is True


def test_manual_add_separate_display_name(client, db_session):
    token = _signup_and_login(client)
    user = db_session.query(models.User).filter_by(api_token=token).first()
    client.post(
        "/library/games",
        data={
            "title": "Resident Evil Village",
            "display_name": "Resident Evil 8",
            "platform": "Steam",
        },
    )
    game = db_session.query(models.Game).filter_by(title="Resident Evil Village").first()
    assert game.display_name == "Resident Evil 8"
    assert game.display_name_user_set is True


def test_edit_entry_sets_user_overrides(client, db_session):
    token = _signup_and_login(client)
    user = db_session.query(models.User).filter_by(api_token=token).first()
    # Seed a Steam entry where user_set flags are all False (simulating an
    # auto-imported game we haven't edited yet)
    game = models.Game(title="ELDEN RING")
    db_session.add(game)
    db_session.flush()
    release = models.GameRelease(game_id=game.id, platform="Steam", source="steam", external_id="100")
    db_session.add(release)
    db_session.flush()
    entry = models.UserLibraryEntry(user_id=user.id, release_id=release.id, import_source="steam_import")
    db_session.add(entry)
    db_session.commit()
    db_session.refresh(entry)

    r = client.patch(
        f"/library/entries/{entry.id}",
        data={
            # Title submission is ignored for imported (non-manual) entries.
            # See test_edit_title_ignored_for_imported_entry for that behavior.
            "title": "ELDEN RING",
            "display_name": "ER",
            "is_dlc": "false",
            "is_collection": "false",
        },
    )
    assert r.status_code == 200
    db_session.refresh(game)
    # Title untouched (imported), display_name updated.
    assert game.title == "ELDEN RING"
    assert game.display_name == "ER"
    assert game.display_name_user_set is True
    assert game.is_dlc_user_set is True
    assert game.is_collection_user_set is True
    assert game.parent_id_user_set is True


def test_library_hides_is_hidden_entries_by_default(client, db_session):
    token = _signup_and_login(client)
    user = db_session.query(models.User).filter_by(api_token=token).first()
    visible = _add_game(db_session, user, title="Visible Game")
    hidden = _add_game(db_session, user, title="Hidden Soundtrack")
    hidden.is_hidden = True
    db_session.commit()

    r = client.get("/library")
    assert b"Visible Game" in r.content
    assert b"Hidden Soundtrack" not in r.content

    # show_hidden=true reveals hidden entries
    r2 = client.get("/library?show_hidden=true")
    assert b"Visible Game" in r2.content
    assert b"Hidden Soundtrack" in r2.content


def test_hide_endpoint_sets_user_flag(client, db_session):
    token = _signup_and_login(client)
    user = db_session.query(models.User).filter_by(api_token=token).first()
    entry = _add_game(db_session, user, title="X")
    r = client.post(f"/library/entries/{entry.id}/hide")
    assert r.status_code == 200
    db_session.refresh(entry)
    assert entry.is_hidden is True
    assert entry.is_hidden_user_set is True


def test_unhide_endpoint_locks_against_heuristic(client, db_session):
    """Unhiding sets is_hidden_user_set=True so the auto-hide heuristic
    won't re-hide it on the next enrichment pass."""
    token = _signup_and_login(client)
    user = db_session.query(models.User).filter_by(api_token=token).first()
    entry = _add_game(db_session, user, title="Game OST")
    entry.is_hidden = True  # pretend the heuristic auto-hid it
    db_session.commit()

    r = client.post(f"/library/entries/{entry.id}/unhide")
    assert r.status_code == 200
    db_session.refresh(entry)
    assert entry.is_hidden is False
    assert entry.is_hidden_user_set is True


def test_update_completion(client, db_session):
    token = _signup_and_login(client)
    user = db_session.query(models.User).filter_by(api_token=token).first()
    entry = _add_game(db_session, user)
    _log_completion(client, entry.id)
    completion = db_session.query(models.Completion).filter_by(user_id=user.id).first()

    r = client.post(
        "/completions/log",
        data={
            "completion_id": completion.id,
            "library_entry_id": entry.id,
            "completed_at": "2026-06-01",
            "playthroughs": "2",
            "notes": "updated note",
        },
    )
    assert r.status_code == 200
    assert b"updated note" in r.content
    assert r.headers.get("hx-retarget") == f"#completion-{completion.id}"
    db_session.refresh(completion)
    assert completion.notes == "updated note"
    assert str(completion.completed_at) == "2026-06-01"


# ─── Library detail pane ─────────────────────────────────────────────────────


def test_detail_pane_returns_content_for_owned_entry(client, db_session):
    token = _signup_and_login(client)
    user = db_session.query(models.User).filter_by(api_token=token).first()
    entry = _add_game(db_session, user, title="Elden Ring", platform="Steam")

    r = client.get(f"/library/entries/{entry.id}/detail")
    assert r.status_code == 200
    assert b"Elden Ring" in r.content
    assert b"offcanvas-body" in r.content
    assert b"cgt-pane-nav" in r.content


def test_detail_pane_renders_psn_store_metadata(client, db_session):
    """A PSN entry with a cached store record shows publisher / genre / release /
    rating / description rows in the detail pane (#168 Chunk C)."""
    token = _signup_and_login(client)
    user = db_session.query(models.User).filter_by(api_token=token).first()
    game = models.Game(title="Control Ultimate Edition")
    db_session.add(game)
    db_session.flush()
    rel = models.GameRelease(
        game_id=game.id,
        platform="PS5",
        source="psn",
        external_id="PPSA01949_00",
        raw_data={
            "productId": "UP4040-PPSA01949_00-CONTROLUEPS50000",
            "store": {
                "name": "Control Ultimate Edition",
                "publisher": "REMEDY ENTERTAINMENT LTD.",
                "release_date": "2021-02-02T05:00:00Z",
                "genres": ["Action"],
                "rating": 4.39,
                "rating_count": 47038,
                "description": "A corruptive presence has invaded the Bureau.",
            },
        },
    )
    db_session.add(rel)
    db_session.flush()
    entry = models.UserLibraryEntry(user_id=user.id, release_id=rel.id, import_source="psn_import")
    db_session.add(entry)
    db_session.commit()

    r = client.get(f"/library/entries/{entry.id}/detail", headers={"HX-Request": "true"})
    assert r.status_code == 200
    body = r.content
    assert b"REMEDY ENTERTAINMENT LTD." in body
    assert b"Action" in body
    assert b"Feb 2, 2021" in body
    assert b"4.4" in body and b"47,038 ratings" in body
    assert b"A corruptive presence" in body


def test_psn_store_refresh_endpoint(client, db_session):
    """The single-entry refresh endpoint refetches PSN store data; trophy-only
    entries (no productId) are rejected."""
    from unittest.mock import patch

    token = _signup_and_login(client)
    user = db_session.query(models.User).filter_by(api_token=token).first()
    game = models.Game(title="Batman")
    db_session.add(game)
    db_session.flush()
    rel = models.GameRelease(
        game_id=game.id, platform="PS4", source="psn", external_id="CUSA05332_00", raw_data={"productId": "UP2026-CUSA05332_00-X"}
    )
    db_session.add(rel)
    db_session.flush()
    entry = models.UserLibraryEntry(user_id=user.id, release_id=rel.id, import_source="psn_import")
    db_session.add(entry)
    db_session.commit()

    with patch("backend.psn_store.fetch_product", return_value={"name": "Batman: The Telltale Series"}):
        r = client.post(f"/library/entries/{entry.id}/refresh-metadata")
    assert r.status_code == 200
    assert b"Refreshed store metadata" in r.content
    db_session.refresh(game)
    assert game.title == "Batman: The Telltale Series"


def test_detail_pane_psn_entry_links_to_ps_store(client, db_session):
    """A PSN entry with a productId gets a PS Store link; a trophy-only entry
    without one just shows the ID, no store link."""
    token = _signup_and_login(client)
    user = db_session.query(models.User).filter_by(api_token=token).first()

    with_pid = models.Game(title="Control Ultimate Edition")
    without_pid = models.Game(title="Demon's Souls")
    db_session.add_all([with_pid, without_pid])
    db_session.flush()
    rel_a = models.GameRelease(
        game_id=with_pid.id,
        platform="PS5",
        source="psn",
        external_id="PPSA01949_00",
        raw_data={"productId": "UP4040-PPSA01949_00-CONTROLUEPS50000"},
    )
    rel_b = models.GameRelease(game_id=without_pid.id, platform="PS3", source="psn", external_id="NPWR555_00", raw_data={})
    db_session.add_all([rel_a, rel_b])
    db_session.flush()
    entry_a = models.UserLibraryEntry(user_id=user.id, release_id=rel_a.id, import_source="psn_import")
    entry_b = models.UserLibraryEntry(user_id=user.id, release_id=rel_b.id, import_source="psn_import")
    db_session.add_all([entry_a, entry_b])
    db_session.commit()

    hx = {"HX-Request": "true"}
    ra = client.get(f"/library/entries/{entry_a.id}/detail", headers=hx)
    assert b"store.playstation.com/en-us/product/UP4040-PPSA01949_00-CONTROLUEPS50000" in ra.content
    rb = client.get(f"/library/entries/{entry_b.id}/detail", headers=hx)
    assert b"store.playstation.com" not in rb.content


def test_detail_pane_flags_a_ps_plus_copy_beside_its_platform(client, db_session):
    """A copy you have through PS Plus (#164) is flagged in the badge row next
    to the platform chip -- a fact about this copy -- not as a boxed "Access"
    row in the game's metadata. An owned copy shows nothing."""
    token = _signup_and_login(client)
    user = db_session.query(models.User).filter_by(api_token=token).first()
    entries = {}
    for title, membership in (("Final Fantasy VII Remake", "PS_PLUS"), ("Astro Bot", "NONE")):
        game = models.Game(title=title)
        db_session.add(game)
        db_session.flush()
        rel = models.GameRelease(game_id=game.id, platform="PS4", source="psn", external_id=title, raw_data={"membership": membership})
        db_session.add(rel)
        db_session.flush()
        entries[membership] = models.UserLibraryEntry(user_id=user.id, release_id=rel.id, import_source="psn_import")
        db_session.add(entries[membership])
    db_session.commit()

    hx = {"HX-Request": "true"}
    plus = client.get(f"/library/entries/{entries['PS_PLUS'].id}/detail", headers=hx).text
    badges = plus[plus.index("cgt-detail-body") : plus.index("cgt-detail-meta")]
    assert 'class="tag-badge tag-service"' in badges and "PS Plus" in badges, "in the badge row"
    assert "<dt>Access</dt>" not in plus, "no longer a metadata row"
    owned = client.get(f"/library/entries/{entries['NONE'].id}/detail", headers=hx).text
    assert "tag-service" not in owned


def test_detail_pane_404_for_other_users_entry(client, db_session):
    _signup_and_login(client, username="alice")
    alice = db_session.query(models.User).filter_by(username="alice").first()
    entry = _add_game(db_session, alice, title="Alice's Game")

    _signup_and_login(client, username="bob")
    r = client.get(f"/library/entries/{entry.id}/detail")
    assert r.status_code == 404


def test_detail_pane_shows_child_dlc_for_parent_game(client, db_session):
    """A base game's detail pane lists its DLC children with HTMX links."""
    token = _signup_and_login(client)
    user = db_session.query(models.User).filter_by(api_token=token).first()
    parent = _add_game(db_session, user, title="Elden Ring", platform="Steam")
    # Manually create a DLC linked to the parent
    dlc_game = models.Game(title="Shadow of the Erdtree", is_dlc=True, parent_id=parent.release.game.id)
    db_session.add(dlc_game)
    db_session.flush()
    dlc_release = models.GameRelease(game_id=dlc_game.id, platform="Steam", source="manual")
    db_session.add(dlc_release)
    db_session.flush()
    dlc_entry = models.UserLibraryEntry(user_id=user.id, release_id=dlc_release.id, import_source="manual")
    db_session.add(dlc_entry)
    db_session.commit()

    r = client.get(f"/library/entries/{parent.id}/detail")
    assert r.status_code == 200
    assert b"Shadow of the Erdtree" in r.content
    # The child link should hit the same detail endpoint
    assert f"/library/entries/{dlc_entry.id}/detail".encode() in r.content


def test_detail_pane_scopes_dlc_to_release_source(client, db_session):
    """A base Game shared across stores (one Steam + one PSN release) must not
    leak the other store's DLC into the pane — Steam DLC shows under the Steam
    entry, never under the PSN entry."""
    token = _signup_and_login(client)
    user = db_session.query(models.User).filter_by(api_token=token).first()

    base = models.Game(title="Control Ultimate Edition")
    db_session.add(base)
    db_session.flush()
    steam_rel = models.GameRelease(game_id=base.id, platform="Steam", source="steam", external_id="870780")
    psn_rel = models.GameRelease(game_id=base.id, platform="PS5", source="psn", external_id="PPSA01949_00")
    db_session.add_all([steam_rel, psn_rel])
    db_session.flush()
    steam_entry = models.UserLibraryEntry(user_id=user.id, release_id=steam_rel.id, import_source="steam_import")
    psn_entry = models.UserLibraryEntry(user_id=user.id, release_id=psn_rel.id, import_source="psn_import")
    db_session.add_all([steam_entry, psn_entry])
    db_session.flush()

    dlc_game = models.Game(title="CONTROL - AWE", is_dlc=True, parent_id=base.id)
    db_session.add(dlc_game)
    db_session.flush()
    dlc_rel = models.GameRelease(game_id=dlc_game.id, platform="Steam", source="steam", external_id="dlc1")
    db_session.add(dlc_rel)
    db_session.flush()
    db_session.add(models.UserLibraryEntry(user_id=user.id, release_id=dlc_rel.id, import_source="steam_import"))
    db_session.commit()

    hx = {"HX-Request": "true"}
    r_steam = client.get(f"/library/entries/{steam_entry.id}/detail", headers=hx)
    assert b"CONTROL - AWE" in r_steam.content  # DLC shows under the Steam release
    r_psn = client.get(f"/library/entries/{psn_entry.id}/detail", headers=hx)
    assert b"CONTROL - AWE" not in r_psn.content  # ...but not under the PSN release


def test_detail_pane_shows_completion_history(client, db_session):
    import datetime as _dt

    token = _signup_and_login(client)
    user = db_session.query(models.User).filter_by(api_token=token).first()
    entry = _add_game(db_session, user, title="Hades")

    comp = models.Completion(
        user_id=user.id,
        library_entry_id=entry.id,
        completed_at=_dt.date(2026, 1, 15),
        notes="Beat the final boss on the 12th run",
    )
    db_session.add(comp)
    db_session.commit()

    r = client.get(f"/library/entries/{entry.id}/detail")
    assert r.status_code == 200
    assert b"Completions" in r.content
    assert b"12th run" in r.content


def test_detail_pane_shows_description_from_appdetails(client, db_session):
    token = _signup_and_login(client)
    user = db_session.query(models.User).filter_by(api_token=token).first()
    entry = _add_game(db_session, user, title="Hades")
    entry.release.raw_data = {"appdetails": {"short_description": "A roguelike from Supergiant Games."}}
    db_session.commit()

    r = client.get(f"/library/entries/{entry.id}/detail")
    assert b"A roguelike from Supergiant Games." in r.content


def test_extract_steam_meta_happy_path():
    """_extract_steam_meta returns clean display fields from a full payload."""
    from backend.pages_common import _extract_steam_meta

    appdetails = {
        "genres": [{"id": "1", "description": "Action"}, {"id": "25", "description": "Adventure"}],
        "categories": [
            {"id": 2, "description": "Single-player"},
            {"id": 22, "description": "Steam Achievements"},  # should be filtered out
            {"id": 29, "description": "Steam Trading Cards"},  # should be filtered out
            {"id": 28, "description": "Full controller support"},
        ],
        "developers": ["Hello Games"],
        "publishers": ["Hello Games"],
        "release_date": {"coming_soon": False, "date": "Aug 12, 2016"},
        "metacritic": {"score": 71, "url": "https://www.metacritic.com/game/no-mans-sky/"},
        "website": "https://www.no-mans-sky.com",
    }
    meta = _extract_steam_meta(appdetails)

    assert meta["genres"] == ["Action", "Adventure"]
    assert meta["features"] == ["Single-player", "Full controller support"]
    assert meta["developers"] == ["Hello Games"]
    assert meta["publishers"] == ["Hello Games"]
    assert meta["released"] == "August 12, 2016"  # normalized to full month name
    assert meta["metacritic_score"] == 71
    assert meta["metacritic_url"] == "https://www.metacritic.com/game/no-mans-sky/"
    assert meta["website"] == "https://www.no-mans-sky.com"


def test_normalize_steam_date():
    """_normalize_steam_date handles all known Steam date format variants."""
    from backend.pages_common import _normalize_steam_date

    # Standard US format — normalized to full month name
    assert _normalize_steam_date("Aug 12, 2016") == "August 12, 2016"
    # Day-first with comma (UK/EU locale)
    assert _normalize_steam_date("28 May, 2026") == "May 28, 2026"
    # Day-first no comma
    assert _normalize_steam_date("28 May 2026") == "May 28, 2026"
    # Full month name day-first
    assert _normalize_steam_date("28 August, 2016") == "August 28, 2016"
    # Month + year only
    assert _normalize_steam_date("Aug 2016") == "August 2016"
    # Unparseable — pass through as-is
    assert _normalize_steam_date("Q2 2024") == "Q2 2024"
    assert _normalize_steam_date("Coming soon") == "Coming soon"
    assert _normalize_steam_date("") == ""


def test_extract_steam_meta_publisher_shown_when_different():
    from backend.pages_common import _extract_steam_meta

    meta = _extract_steam_meta(
        {
            "developers": ["id Software"],
            "publishers": ["Bethesda Softworks"],
        }
    )
    assert meta["developers"] == ["id Software"]
    assert meta["publishers"] == ["Bethesda Softworks"]


def test_extract_steam_meta_empty_payload():
    from backend.pages_common import _extract_steam_meta

    meta = _extract_steam_meta({})
    assert meta["genres"] == []
    assert meta["features"] == []
    assert meta["developers"] == []
    assert meta["publishers"] == []
    assert meta["released"] == ""
    assert meta["metacritic_score"] is None
    assert meta["website"] is None


def test_detail_pane_shows_steam_meta_fields(client, db_session):
    """Detail pane renders genre, developer, release date, and metacritic from appdetails."""
    token = _signup_and_login(client)
    user = db_session.query(models.User).filter_by(api_token=token).first()
    entry = _add_game(db_session, user, title="DOOM Eternal")
    entry.release.raw_data = {
        "appdetails": {
            "genres": [{"id": "1", "description": "Action"}],
            "categories": [{"id": 2, "description": "Single-player"}],
            "developers": ["id Software"],
            "publishers": ["Bethesda Softworks"],
            "release_date": {"coming_soon": False, "date": "Mar 20, 2020"},
            "metacritic": {"score": 88, "url": "https://www.metacritic.com/game/doom-eternal/"},
            "website": "https://bethesda.net/en/game/doom-eternal",
        }
    }
    db_session.commit()

    r = client.get(f"/library/entries/{entry.id}/detail")
    assert b"Action" in r.content
    assert b"id Software" in r.content
    assert b"Bethesda Softworks" in r.content
    assert b"March 20, 2020" in r.content
    assert b"88" in r.content
    assert b"Great" in r.content
    assert b"Single-player" in r.content


# ─── Completion detail pane ─────────────────────────────────────────────────


def test_completion_detail_returns_content(client, db_session):
    import datetime as _dt

    token = _signup_and_login(client)
    user = db_session.query(models.User).filter_by(api_token=token).first()
    entry = _add_game(db_session, user, title="Hades")
    completion = models.Completion(
        user_id=user.id,
        library_entry_id=entry.id,
        completed_at=_dt.date(2026, 3, 14),
        playthroughs="3+",
        notes="Cleared on the third escape",
    )
    db_session.add(completion)
    db_session.commit()

    r = client.get(f"/completions/{completion.id}/detail")
    assert r.status_code == 200
    assert b"Hades" in r.content
    assert b"Cleared on the third escape" in r.content
    assert b"3+" in r.content
    # Cross-link back to the library entry pane
    assert f"/library?detail={entry.id}".encode() in r.content


def test_completion_detail_404_for_other_users(client, db_session):
    import datetime as _dt

    _signup_and_login(client, username="alice")
    alice = db_session.query(models.User).filter_by(username="alice").first()
    entry = _add_game(db_session, alice, title="Alice Game")
    comp = models.Completion(
        user_id=alice.id,
        library_entry_id=entry.id,
        completed_at=_dt.date(2026, 1, 1),
    )
    db_session.add(comp)
    db_session.commit()

    _signup_and_login(client, username="bob")
    r = client.get(f"/completions/{comp.id}/detail")
    assert r.status_code == 404


def test_completion_detail_shows_sibling_completions(client, db_session):
    """If the user has logged the same game multiple times, the pane lists
    the OTHER completions (excludes the one currently displayed)."""
    import datetime as _dt

    token = _signup_and_login(client)
    user = db_session.query(models.User).filter_by(api_token=token).first()
    entry = _add_game(db_session, user, title="Spelunky 2")

    c1 = models.Completion(user_id=user.id, library_entry_id=entry.id, completed_at=_dt.date(2026, 1, 5))
    c2 = models.Completion(user_id=user.id, library_entry_id=entry.id, completed_at=_dt.date(2026, 2, 14))
    c3 = models.Completion(user_id=user.id, library_entry_id=entry.id, completed_at=_dt.date(2026, 3, 22))
    db_session.add_all([c1, c2, c3])
    db_session.commit()

    # Viewing c2's detail should list c1 and c3 in "other completions"
    r = client.get(f"/completions/{c2.id}/detail")
    assert r.status_code == 200
    assert b"Other completions" in r.content
    assert f"/completions/{c1.id}/detail".encode() in r.content
    assert f"/completions/{c3.id}/detail".encode() in r.content
    # c2 itself shouldn't be in the sibling list (hx-get links in the <ul>)
    sibling_section = b"Other completions"
    sibling_start = r.content.find(sibling_section)
    assert sibling_start != -1
    sibling_html = r.content[sibling_start:]
    # The sibling list links use hx-get; c2's URL should not appear there
    assert f'hx-get="/completions/{c2.id}/detail"'.encode() not in sibling_html


def test_completion_detail_single_completion_no_others_section(client, db_session):
    import datetime as _dt

    token = _signup_and_login(client)
    user = db_session.query(models.User).filter_by(api_token=token).first()
    entry = _add_game(db_session, user, title="One Shot")
    comp = models.Completion(user_id=user.id, library_entry_id=entry.id, completed_at=_dt.date(2026, 1, 1))
    db_session.add(comp)
    db_session.commit()

    r = client.get(f"/completions/{comp.id}/detail")
    assert b"Other completions" not in r.content


def test_edit_title_ignored_for_imported_entry(client, db_session):
    """Title is read-only for entries with any non-manual release. The server
    drops the incoming title; everything else (display_name, flags) saves."""
    token = _signup_and_login(client)
    user = db_session.query(models.User).filter_by(api_token=token).first()
    game = models.Game(title="ELDEN RING")
    db_session.add(game)
    db_session.flush()
    release = models.GameRelease(game_id=game.id, platform="Steam", source="steam", external_id="1245620")
    db_session.add(release)
    db_session.flush()
    entry = models.UserLibraryEntry(user_id=user.id, release_id=release.id, import_source="steam_import")
    db_session.add(entry)
    db_session.commit()

    r = client.patch(
        f"/library/entries/{entry.id}",
        data={
            "title": "Hacked Title",  # imported game — server should ignore this
            "display_name": "Elden Ring",  # but this saves normally
            "is_dlc": "false",
            "is_collection": "false",
        },
    )
    assert r.status_code == 200
    db_session.refresh(game)
    # Title untouched — sync's canonical name preserved
    assert game.title == "ELDEN RING"
    # display_name still updates
    assert game.display_name == "Elden Ring"
    assert game.display_name_user_set is True


def test_edit_title_saves_for_fully_manual_entry(client, db_session):
    """A game whose every release is source='manual' lets the user rename the
    title field freely."""
    token = _signup_and_login(client)
    user = db_session.query(models.User).filter_by(api_token=token).first()
    # _add_game creates a release with source='manual' by default
    entry = _add_game(db_session, user, title="Original Title", platform="Switch")

    r = client.patch(
        f"/library/entries/{entry.id}",
        data={
            "title": "Renamed Title",
            "display_name": "Renamed Display",
            "is_dlc": "false",
            "is_collection": "false",
        },
    )
    assert r.status_code == 200
    db_session.refresh(entry.release.game)
    assert entry.release.game.title == "Renamed Title"
    assert entry.release.game.display_name == "Renamed Display"


def test_detail_pane_provides_parent_hero_fallback_for_dlc(client, db_session):
    """When a DLC's pane is rendered, the hero block uses the DLC's own hero
    art with the parent's hero as data-fallback for cgtCoverFallback() to
    swap on 404. Same for logo (constructed from each appid)."""
    token = _signup_and_login(client)
    user = db_session.query(models.User).filter_by(api_token=token).first()

    # Parent game with hero artwork.
    parent = models.Game(title="Elden Ring Nightreign")
    db_session.add(parent)
    db_session.flush()
    parent_rel = models.GameRelease(game_id=parent.id, platform="Steam", source="steam", external_id="3000000")
    db_session.add(parent_rel)
    db_session.flush()
    db_session.add(
        models.GameArtwork(
            release_id=parent_rel.id,
            artwork_type="hero",
            source="steam",
            url="https://cdn.akamai.steamstatic.com/steam/apps/3000000/library_hero.jpg",
        )
    )

    # DLC linked to that parent, plus its own (broken) hero.
    dlc = models.Game(title="The Forsaken Hollows", is_dlc=True, parent_id=parent.id)
    db_session.add(dlc)
    db_session.flush()
    dlc_rel = models.GameRelease(game_id=dlc.id, platform="Steam", source="steam", external_id="3000001")
    db_session.add(dlc_rel)
    db_session.flush()
    db_session.add(
        models.GameArtwork(
            release_id=dlc_rel.id,
            artwork_type="hero",
            source="steam",
            url="https://cdn.akamai.steamstatic.com/steam/apps/3000001/library_hero.jpg",
        )
    )
    dlc_entry = models.UserLibraryEntry(user_id=user.id, release_id=dlc_rel.id, import_source="steam_import")
    db_session.add(dlc_entry)
    db_session.commit()

    r = client.get(f"/library/entries/{dlc_entry.id}/detail")
    assert r.status_code == 200
    # DLC's own hero rendered as src.
    assert b"3000001/library_hero.jpg" in r.content
    # Parent's hero surfaced as data-fallback so onerror can swap to it.
    assert b"3000000/library_hero.jpg" in r.content
    # Logo URLs constructed for both DLC and parent appids.
    assert b"3000001/logo.png" in r.content
    assert b"3000000/logo.png" in r.content
    # Breadcrumb shows the parent's title in the header.
    assert b"Elden Ring Nightreign" in r.content


def test_detail_pane_omits_fallback_when_no_parent(client, db_session):
    """Standalone games (no parent_id) get an empty data-fallback — there's
    nothing meaningful to fall back to."""
    token = _signup_and_login(client)
    user = db_session.query(models.User).filter_by(api_token=token).first()
    entry = _add_game(db_session, user, title="Doom Eternal")

    r = client.get(f"/library/entries/{entry.id}/detail")
    assert r.status_code == 200
    # The fallback attribute is rendered as empty since fallback_header_url is None
    # (also no cover at all for manual entries by default — just checking the
    # attribute machinery is sane)
    if b"data-fallback" in r.content:
        assert b'data-fallback=""' in r.content


def test_refresh_metadata_demotes_misclassified_dlc(client, db_session):
    """Single-entry refresh re-runs the same post-fetch logic as the worker —
    appdetails type=game on an entry currently is_dlc=True → demote."""
    from unittest.mock import patch

    token = _signup_and_login(client)
    user = db_session.query(models.User).filter_by(api_token=token).first()
    game = models.Game(title="1 Screen Platformer", is_dlc=True)
    db_session.add(game)
    db_session.flush()
    release = models.GameRelease(game_id=game.id, platform="Steam", source="steam", external_id="791180")
    db_session.add(release)
    db_session.flush()
    entry = models.UserLibraryEntry(user_id=user.id, release_id=release.id, import_source="steam_import")
    db_session.add(entry)
    db_session.commit()

    with patch("backend.steam._fetch_appdetails", return_value={"type": "game", "short_description": "A platformer."}):
        r = client.post(f"/library/entries/{entry.id}/refresh-metadata")
    assert r.status_code == 200
    assert b"Refreshed metadata" in r.content

    db_session.refresh(game)
    db_session.refresh(release)
    assert game.is_dlc is False
    assert release.raw_data["appdetails"]["type"] == "game"
    assert release.metadata_fetched_at is not None


def test_refresh_metadata_respects_user_set_flag(client, db_session):
    from unittest.mock import patch

    token = _signup_and_login(client)
    user = db_session.query(models.User).filter_by(api_token=token).first()
    game = models.Game(title="Manual override", is_dlc=True, is_dlc_user_set=True)
    db_session.add(game)
    db_session.flush()
    release = models.GameRelease(game_id=game.id, platform="Steam", source="steam", external_id="500")
    db_session.add(release)
    db_session.flush()
    entry = models.UserLibraryEntry(user_id=user.id, release_id=release.id, import_source="steam_import")
    db_session.add(entry)
    db_session.commit()

    with patch("backend.steam._fetch_appdetails", return_value={"type": "game"}):
        r = client.post(f"/library/entries/{entry.id}/refresh-metadata")
    assert r.status_code == 200

    db_session.refresh(game)
    assert game.is_dlc is True


def test_refresh_metadata_rejects_non_steam_entry(client, db_session):
    token = _signup_and_login(client)
    user = db_session.query(models.User).filter_by(api_token=token).first()
    entry = _add_game(db_session, user, title="Pen and Paper RPG")  # source="manual"

    r = client.post(f"/library/entries/{entry.id}/refresh-metadata")
    assert r.status_code == 400
    assert b"only available for Steam" in r.content


def test_refresh_metadata_handles_rate_limit_gracefully(client, db_session):
    from unittest.mock import patch

    token = _signup_and_login(client)
    user = db_session.query(models.User).filter_by(api_token=token).first()
    game = models.Game(title="Some Game", is_dlc=True)
    db_session.add(game)
    db_session.flush()
    release = models.GameRelease(game_id=game.id, platform="Steam", source="steam", external_id="100")
    db_session.add(release)
    db_session.flush()
    entry = models.UserLibraryEntry(user_id=user.id, release_id=release.id, import_source="steam_import")
    db_session.add(entry)
    db_session.commit()

    with patch("backend.steam._fetch_appdetails", side_effect=Exception("Client error '429 Too Many Requests' for url …")):
        r = client.post(f"/library/entries/{entry.id}/refresh-metadata")
    assert r.status_code == 429
    assert b"rate-limiting" in r.content

    db_session.refresh(release)
    assert release.metadata_fetched_at is None


def test_library_grid_view_renders_cards(client, db_session):
    token = _signup_and_login(client)
    user = db_session.query(models.User).filter_by(api_token=token).first()
    entry = _add_game(db_session, user, title="Elden Ring", platform="Steam")

    r = client.get("/library?view_mode=grid_v")
    assert r.status_code == 200
    assert b"cgt-library-grid--grid_v" in r.content
    assert b"cgt-library-card" in r.content
    # List view markup should NOT appear
    assert b"table-striped" not in r.content


def test_library_horizontal_grid_view_uses_grid_h_class(client, db_session):
    token = _signup_and_login(client)
    user = db_session.query(models.User).filter_by(api_token=token).first()
    _add_game(db_session, user, title="Game", platform="Steam")

    r = client.get("/library?view_mode=grid_h")
    assert r.status_code == 200
    assert b"cgt-library-grid--grid_h" in r.content


def test_library_invalid_view_mode_falls_back_to_list(client, db_session):
    token = _signup_and_login(client)
    user = db_session.query(models.User).filter_by(api_token=token).first()
    _add_game(db_session, user, title="Game", platform="Steam")

    r = client.get("/library?view_mode=garbage")
    assert r.status_code == 200
    # List markup wins. Checking for the table + absence of cards rather than
    # absence of the string "cgt-library-grid" — that substring appears in JS
    # comments and localStorage keys regardless of view mode.
    assert b"table-striped" in r.content
    assert b'class="cgt-library-grid' not in r.content
    # Use the rendered class= attribute form so JS querySelector strings like
    # '.cgt-library-card__cover' don't trigger a false positive.
    assert b'class="cgt-library-card' not in r.content


def test_grid_vertical_uses_library_cover_url(client, db_session):
    """In grid_v mode the card pulls the vertical library_600x900 art only;
    no header.jpg fallback (cross-orientation borrowing looks bad)."""
    token = _signup_and_login(client)
    user = db_session.query(models.User).filter_by(api_token=token).first()
    game = models.Game(title="Cover Test")
    db_session.add(game)
    db_session.flush()
    release = models.GameRelease(game_id=game.id, platform="Steam", source="steam", external_id="100")
    db_session.add(release)
    db_session.flush()
    # Add BOTH artworks; the card should only show the vertical one
    db_session.add(
        models.GameArtwork(
            release_id=release.id,
            artwork_type="cover_v",
            source="steam",
            url="https://example.com/100/library_600x900.jpg",
        )
    )
    db_session.add(
        models.GameArtwork(
            release_id=release.id,
            artwork_type="cover_h",
            source="steam",
            url="https://example.com/100/header.jpg",
        )
    )
    db_session.add(models.UserLibraryEntry(user_id=user.id, release_id=release.id, import_source="steam_import"))
    db_session.commit()

    r = client.get("/library?view_mode=grid_v")
    assert b"100/library_600x900.jpg" in r.content
    assert b"100/header.jpg" not in r.content

    r = client.get("/library?view_mode=grid_h")
    assert b"100/header.jpg" in r.content
    assert b"100/library_600x900.jpg" not in r.content


def test_card_without_matching_artwork_gets_placeholder(client, db_session):
    """Manual entry (no Steam artwork) in grid view renders the placeholder
    class instead of trying to use a header from another orientation."""
    token = _signup_and_login(client)
    user = db_session.query(models.User).filter_by(api_token=token).first()
    _add_game(db_session, user, title="Manual Game", platform="Switch")

    r = client.get("/library?view_mode=grid_v")
    assert b"cgt-library-card--no-art" in r.content


def test_user_artwork_h_wins_over_game_artwork(db_session):
    """UserArtwork cover_h beats a valid GameArtwork cover_h row in the
    detail-pane visuals dict — user explicit pick always wins."""
    from backend.models import User
    from backend.pages_common import _build_detail_pane_visuals

    user = User(name="t", username="t", password_hash="x", api_token="tok-cov")
    db_session.add(user)
    db_session.flush()
    game = models.Game(title="Cover Override Test")
    db_session.add(game)
    db_session.flush()
    release = models.GameRelease(game_id=game.id, platform="Steam", source="steam", external_id="900")
    db_session.add(release)
    db_session.flush()
    db_session.add(
        models.GameArtwork(
            release_id=release.id,
            artwork_type="cover_h",
            source="steam",
            url="https://cdn.example.com/steam-header.jpg",
        )
    )
    entry = models.UserLibraryEntry(user_id=user.id, release_id=release.id, import_source="steam_import")
    db_session.add(entry)
    db_session.flush()
    db_session.add(
        models.UserArtwork(
            user_id=user.id,
            entry_id=entry.id,
            artwork_type="cover_h",
            source="sgdb",
            url="https://sgdb.example.com/custom-header.jpg",
        )
    )
    db_session.commit()
    db_session.refresh(entry)

    visuals = _build_detail_pane_visuals(db_session, entry, game, release)
    assert visuals["header_url"] == "https://sgdb.example.com/custom-header.jpg"


def test_auto_fetch_grid_actually_saves_the_cover(client, db_session):
    """The fetch worked and the write did not.

    auto_fetch_grid derived art_type ("cover_h") itself and then handed that
    back to _upsert_user_artwork, which takes an image_type ("h") and maps it --
    so every grid fetch retrieved art from SGDB and then died on
    KeyError('cover_h'). A blanket `except Exception` turned that into a 204,
    which is indistinguishable from "SGDB has nothing for this game", so it read
    as missing art on every entry rather than as a bug. Hero and logo pass their
    image_type through unchanged and were the only art the pane ever saved.
    """
    from unittest.mock import patch

    from backend import steamgriddb as sgdb

    token = _signup_and_login(client)
    user = db_session.query(models.User).filter_by(api_token=token).first()
    user.steamgriddb_api_key = "sgdb-key"
    entry = _add_game(db_session, user, title="Castlevania Requiem")
    db_session.commit()

    with patch.object(sgdb, "_find_art_for_entry", return_value=({"id": 5433157}, [{"url": "https://sgdb.example.com/h.jpg"}])):
        url = sgdb.auto_fetch_grid(db_session, user, entry, orientation="h")

    assert url == "https://sgdb.example.com/h.jpg", "a found cover must be returned, not swallowed"
    db_session.refresh(entry)
    saved = {ua.artwork_type: ua.url for ua in entry.user_artwork}
    assert saved.get("cover_h") == "https://sgdb.example.com/h.jpg", "and it must reach the database"


def test_card_fragments_render(client, db_session):
    """The auto-fetch handlers redraw a tile as soon as new art lands, so these
    two fragments are the last step of the whole flow. Both called
    TemplateResponse positionally, which Starlette reads as (request, name) --
    Jinja then looked up a dict as a template name and every redraw 500'd with
    "unhashable type: 'dict'" (#206). Nothing covered them, so nothing noticed.
    """
    token = _signup_and_login(client)
    user = db_session.query(models.User).filter_by(api_token=token).first()
    entry = _add_game(db_session, user, title="Tile Redraw Test")

    for view_mode in ("list", "grid_h", "grid_v"):
        r = client.get(f"/library/entries/{entry.id}/card?view_mode={view_mode}", headers={"HX-Request": "true"})
        assert r.status_code == 200, f"library card 500s in {view_mode}: {r.status_code}"
        assert b"Tile Redraw Test" in r.content

    completion = models.Completion(
        user_id=user.id,
        library_entry_id=entry.id,
        completed_at=datetime.date(2026, 1, 1),
    )
    db_session.add(completion)
    db_session.commit()

    for view_mode in ("list", "grid_h", "grid_v"):
        r = client.get(f"/completions/{completion.id}/card?view_mode={view_mode}", headers={"HX-Request": "true"})
        assert r.status_code == 200, f"completion card 500s in {view_mode}: {r.status_code}"


def test_tile_redraw_uses_the_saved_view_when_the_url_has_none(client, db_session):
    """The page renders grid from the saved-view cookie when the URL has no
    view_mode, but the detail pane's art auto-fetch redrew the tile with the
    URL's view_mode or "list" -- so a list row landed in the grid. The redraw
    now resolves the view the way the page does."""
    token = _signup_and_login(client)
    user = db_session.query(models.User).filter_by(api_token=token).first()
    entry = _add_game(db_session, user, title="Saved View Tile")
    completion = models.Completion(user_id=user.id, library_entry_id=entry.id, completed_at=datetime.date(2026, 1, 1))
    db_session.add(completion)
    db_session.commit()
    hx = {"HX-Request": "true"}

    client.cookies.set("cgt-library-view-mode", "grid_v")
    r = client.get(f"/library/entries/{entry.id}/card", headers=hx)
    assert 'class="cgt-library-card' in r.text and "<tr" not in r.text
    # An explicit view_mode in the URL still wins over the cookie.
    r = client.get(f"/library/entries/{entry.id}/card?view_mode=list", headers=hx)
    assert r.text.lstrip().startswith("<tr")

    client.cookies.set("cgt-completions-view-mode", "grid_h")
    r = client.get(f"/completions/{completion.id}/card", headers=hx)
    assert 'class="cgt-library-card' in r.text and "<tr" not in r.text

    # And the callers no longer default the redraw to list themselves.
    from backend.pages_common import TEMPLATES_DIR

    src = TEMPLATES_DIR
    for name in ("partials/library_detail.html", "partials/completion_detail.html"):
        body = open(src + "/" + name).read()
        assert "get('view_mode')||'list'" not in body, name
        assert "(vm?'?view_mode='+encodeURIComponent(vm):'')" in body, name


def test_detail_deep_links_open_once(client, db_session):
    """/library?detail=N (and the completions equivalent) left the param in the
    address, so Back, a reload or the view toggle reopened the pane every
    time. Each page strips it as soon as it has read it."""
    from backend.pages_common import TEMPLATES_DIR

    src = TEMPLATES_DIR
    for name in ("library.html", "completions.html"):
        body = open(src + "/" + name).read()
        auto = body[body.index("(function autoOpenFromQueryParam()") :]
        auto = auto[: auto.index("})();")]
        assert "params.delete('detail');" in auto, name
        assert "history.replaceState(" in auto, name


def test_grid_cover_url_v_user_artwork_wins(client, db_session):
    """In grid_v view, UserArtwork cover_v wins over GameArtwork cover_v."""
    token = _signup_and_login(client)
    user = db_session.query(models.User).filter_by(api_token=token).first()
    game = models.Game(title="Vertical Override Test")
    db_session.add(game)
    db_session.flush()
    release = models.GameRelease(game_id=game.id, platform="Steam", source="steam", external_id="901")
    db_session.add(release)
    db_session.flush()
    db_session.add(
        models.GameArtwork(
            release_id=release.id,
            artwork_type="cover_v",
            source="steam",
            url="https://cdn.example.com/steam-600x900.jpg",
        )
    )
    entry = models.UserLibraryEntry(user_id=user.id, release_id=release.id, import_source="steam_import")
    db_session.add(entry)
    db_session.flush()
    db_session.add(
        models.UserArtwork(
            user_id=user.id,
            entry_id=entry.id,
            artwork_type="cover_v",
            source="sgdb",
            url="https://sgdb.example.com/custom-600x900.jpg",
        )
    )
    db_session.commit()

    r = client.get("/library?view_mode=grid_v")
    assert b"sgdb.example.com/custom-600x900.jpg" in r.content
    assert b"cdn.example.com/steam-600x900.jpg" not in r.content


def test_clear_cover_override_v(client, db_session):
    token = _signup_and_login(client)
    user = db_session.query(models.User).filter_by(api_token=token).first()
    entry = _add_game(db_session, user)
    db_session.add(
        models.UserArtwork(user_id=user.id, entry_id=entry.id, artwork_type="cover_v", source="sgdb", url="https://example.com/custom.jpg")
    )
    db_session.add(
        models.UserArtwork(
            user_id=user.id, entry_id=entry.id, artwork_type="cover_h", source="sgdb", url="https://example.com/custom_h.jpg"
        )
    )
    db_session.commit()

    r = client.post(f"/library/entries/{entry.id}/clear-cover-override", data={"image_type": "v"})
    assert r.status_code == 200
    remaining = db_session.query(models.UserArtwork).filter_by(entry_id=entry.id).all()
    remaining_types = {ua.artwork_type for ua in remaining}
    # cover_v cleared, cover_h untouched
    assert "cover_v" not in remaining_types
    assert "cover_h" in remaining_types


def test_clear_cover_override_h(client, db_session):
    token = _signup_and_login(client)
    user = db_session.query(models.User).filter_by(api_token=token).first()
    entry = _add_game(db_session, user)
    db_session.add(
        models.UserArtwork(user_id=user.id, entry_id=entry.id, artwork_type="cover_v", source="sgdb", url="https://example.com/custom.jpg")
    )
    db_session.add(
        models.UserArtwork(
            user_id=user.id, entry_id=entry.id, artwork_type="cover_h", source="sgdb", url="https://example.com/custom_h.jpg"
        )
    )
    db_session.commit()

    r = client.post(f"/library/entries/{entry.id}/clear-cover-override", data={"image_type": "h"})
    assert r.status_code == 200
    remaining = db_session.query(models.UserArtwork).filter_by(entry_id=entry.id).all()
    remaining_types = {ua.artwork_type for ua in remaining}
    # cover_h cleared, cover_v untouched
    assert "cover_h" not in remaining_types
    assert "cover_v" in remaining_types


def test_clear_cover_override_rejects_bad_orientation(client, db_session):
    token = _signup_and_login(client)
    user = db_session.query(models.User).filter_by(api_token=token).first()
    entry = _add_game(db_session, user)
    r = client.post(f"/library/entries/{entry.id}/clear-cover-override", data={"image_type": "x"})
    assert r.status_code == 400


# --- metadata staleness helper / detail-pane auto-refresh ---


def test_needs_metadata_refresh_for_never_fetched_steam():
    from backend.pages_common import _needs_metadata_refresh

    release = models.GameRelease(source="steam", external_id="220", metadata_fetched_at=None)
    assert _needs_metadata_refresh(release) is True


def test_needs_metadata_refresh_for_fresh_steam():
    import datetime as dt

    from backend.pages_common import _needs_metadata_refresh

    release = models.GameRelease(
        source="steam",
        external_id="220",
        metadata_fetched_at=dt.datetime.now(dt.UTC) - dt.timedelta(days=2),
    )
    assert _needs_metadata_refresh(release) is False


def test_needs_metadata_refresh_for_stale_steam():
    import datetime as dt

    from backend.pages_common import _needs_metadata_refresh

    release = models.GameRelease(
        source="steam",
        external_id="220",
        metadata_fetched_at=dt.datetime.now(dt.UTC) - dt.timedelta(days=14),
    )
    assert _needs_metadata_refresh(release) is True


def test_needs_metadata_refresh_skips_non_steam():
    from backend.pages_common import _needs_metadata_refresh

    release = models.GameRelease(source="manual", external_id=None, metadata_fetched_at=None)
    assert _needs_metadata_refresh(release) is False


def test_needs_metadata_refresh_for_psn():
    """A PSN release with a productId but no store record is stale → the pane
    auto-refetches; a trophy-only PSN release (no productId) is not."""
    from backend.pages_common import _needs_metadata_refresh

    with_pid = models.GameRelease(source="psn", external_id="CUSA1_00", raw_data={"productId": "UP0-CUSA1_00-X"}, metadata_fetched_at=None)
    trophy_only = models.GameRelease(source="psn", external_id="NPWR1", raw_data={"npCommunicationId": "NPWR1"}, metadata_fetched_at=None)
    assert _needs_metadata_refresh(with_pid) is True
    assert _needs_metadata_refresh(trophy_only) is False


# --- view_mode resolution from cookie ---


def test_library_view_mode_falls_back_to_cookie(client):
    """When no ?view_mode= in the URL, the page should pick up the cookie
    set by the toggle JS — fixes the brief 'list flashes before grid' lag."""
    _signup_and_login(client)
    client.cookies.set("cgt-library-view-mode", "grid_v")
    r = client.get("/library")
    assert r.status_code == 200
    assert b"cgt-library-grid--grid_v" in r.content


def test_library_query_param_beats_cookie(client):
    """Explicit ?view_mode= in URL takes precedence over the cookie."""
    _signup_and_login(client)
    client.cookies.set("cgt-library-view-mode", "grid_v")
    r = client.get("/library?view_mode=list")
    assert r.status_code == 200
    assert b"cgt-library-grid--grid" not in r.content


def test_completions_view_mode_falls_back_to_cookie(client):
    _signup_and_login(client)
    client.cookies.set("cgt-completions-view-mode", "grid_h")
    r = client.get("/completions")
    assert r.status_code == 200
    assert b"cgt-library-grid--grid_h" in r.content


def test_view_mode_junk_cookie_falls_back_to_list(client):
    _signup_and_login(client)
    client.cookies.set("cgt-library-view-mode", "diagonal")
    r = client.get("/library")
    assert r.status_code == 200
    assert b"cgt-library-grid--grid" not in r.content


# --- _needs_metadata_refresh tolerates naive datetimes ---


def test_needs_metadata_refresh_handles_naive_datetime():
    """SQLite stores DateTime as offset-naive; we need to handle that without
    crashing. (Bug: previously the detail-pane endpoint 500'd with
    'can't subtract offset-naive and offset-aware datetimes', blanking the
    pane for any entry that had been enriched.)"""
    import datetime as dt

    from backend.pages_common import _needs_metadata_refresh

    # Naive datetime from 14 days ago — should be considered stale, no crash.
    release = models.GameRelease(
        source="steam",
        external_id="220",
        metadata_fetched_at=dt.datetime.utcnow() - dt.timedelta(days=14),  # naive
    )
    assert _needs_metadata_refresh(release) is True

    # Naive datetime from 1 day ago — fresh, no crash.
    release.metadata_fetched_at = dt.datetime.utcnow() - dt.timedelta(days=1)
    assert _needs_metadata_refresh(release) is False


# --- "App {appid}" placeholder title backfill from appdetails ---


def test_enrich_replaces_appid_placeholder_title(db_session):
    """When sync stamped a title as 'App 12345' (appid wasn't in catalog
    cache), enrichment should overwrite it with the real name from
    appdetails. Without this, DLCs whose appid was added after our last
    catalog refresh stay forever as 'App 12345' in the UI."""
    from unittest.mock import patch

    from backend import steam

    game = models.Game(title="App 3515610")
    db_session.add(game)
    db_session.flush()
    release = models.GameRelease(game_id=game.id, platform="Steam", source="steam", external_id="3515610")
    db_session.add(release)
    db_session.commit()

    fake_details = {"type": "dlc", "name": "ELDEN RING NIGHTREIGN - Deluxe Upgrade Pack"}
    with patch("backend.steam._fetch_appdetails", return_value=fake_details):
        steam.enrich_next_batch(db_session, batch_size=10)

    db_session.refresh(game)
    assert game.title == "ELDEN RING NIGHTREIGN - Deluxe Upgrade Pack"


def test_enrich_does_not_overwrite_real_title(db_session):
    """If the title isn't the 'App {appid}' placeholder, leave it alone —
    don't stomp something the user / sync got from a legitimate source."""
    from unittest.mock import patch

    from backend import steam

    game = models.Game(title="Original Title")
    db_session.add(game)
    db_session.flush()
    release = models.GameRelease(game_id=game.id, platform="Steam", source="steam", external_id="100")
    db_session.add(release)
    db_session.commit()

    with patch("backend.steam._fetch_appdetails", return_value={"type": "game", "name": "Different Name"}):
        steam.enrich_next_batch(db_session, batch_size=10)

    db_session.refresh(game)
    assert game.title == "Original Title"


# --- Recently played sort ---


def test_library_recently_played_sort(client, db_session):
    """sort=recently_played orders by last_played_at desc, nulls last."""
    import datetime

    _signup_and_login(client)
    user = db_session.query(models.User).first()

    def _add(title, last_played):
        game = models.Game(title=title)
        db_session.add(game)
        db_session.flush()
        release = models.GameRelease(game_id=game.id, platform="Steam", source="steam", external_id=str(game.id))
        db_session.add(release)
        db_session.flush()
        entry = models.UserLibraryEntry(
            user_id=user.id,
            release_id=release.id,
            import_source="steam_import",
            last_played_at=last_played,
        )
        db_session.add(entry)

    now = datetime.datetime.now(datetime.UTC)
    _add("Older Game", now - datetime.timedelta(days=10))
    _add("Newer Game", now - datetime.timedelta(days=1))
    _add("Never Played", None)
    db_session.commit()

    r = client.get("/library?sort=recently_played&view=all")
    assert r.status_code == 200
    body = r.text
    # Newer should appear before Older; Never Played should come last
    pos_newer = body.index("Newer Game")
    pos_older = body.index("Older Game")
    pos_never = body.index("Never Played")
    assert pos_newer < pos_older < pos_never


# --- Missing artwork filter ---


def _add_steam_entry(db, user, title, appid, has_cover=True, has_header=True):
    """Helper: add a Steam entry optionally with GameArtwork rows."""
    game = models.Game(title=title)
    db.add(game)
    db.flush()
    release = models.GameRelease(game_id=game.id, platform="Steam", source="steam", external_id=str(appid))
    db.add(release)
    db.flush()
    if has_cover:
        db.add(models.GameArtwork(release_id=release.id, artwork_type="cover_v", source="steam", url=f"http://cdn/{appid}/cover.jpg"))
    if has_header:
        db.add(models.GameArtwork(release_id=release.id, artwork_type="cover_h", source="steam", url=f"http://cdn/{appid}/header.jpg"))
    entry = models.UserLibraryEntry(user_id=user.id, release_id=release.id, import_source="steam_import")
    db.add(entry)
    db.commit()
    return entry


_HX = {"HX-Request": "true"}  # triggers HTMX partial path — skips modal dropdowns


def test_missing_art_filter_grid_v(client, db_session):
    """missing_art=true in grid_v shows only entries missing a vertical cover."""
    _signup_and_login(client)
    user = db_session.query(models.User).first()

    _add_steam_entry(db_session, user, "Has Cover", 101, has_cover=True)
    _add_steam_entry(db_session, user, "No Cover", 102, has_cover=False)

    r = client.get("/library?missing_art=true&view_mode=grid_v&view=all", headers=_HX)
    assert r.status_code == 200
    assert b"No Cover" in r.content
    assert b"Has Cover" not in r.content


def test_missing_art_filter_grid_h(client, db_session):
    """missing_art=true in grid_h shows only entries missing a header."""
    _signup_and_login(client)
    user = db_session.query(models.User).first()

    _add_steam_entry(db_session, user, "Has Header", 201, has_header=True)
    _add_steam_entry(db_session, user, "No Header", 202, has_header=False)

    r = client.get("/library?missing_art=true&view_mode=grid_h&view=all", headers=_HX)
    assert r.status_code == 200
    assert b"No Header" in r.content
    assert b"Has Header" not in r.content


def test_missing_art_user_artwork_satisfies_filter(client, db_session):
    """An entry with a UserArtwork pick is NOT shown as missing art."""
    _signup_and_login(client)
    user = db_session.query(models.User).first()

    game = models.Game(title="Override Game")
    db_session.add(game)
    db_session.flush()
    release = models.GameRelease(game_id=game.id, platform="Steam", source="steam", external_id="301")
    db_session.add(release)
    db_session.flush()
    # No GameArtwork row, but has a UserArtwork pick
    entry = models.UserLibraryEntry(user_id=user.id, release_id=release.id, import_source="steam_import")
    db_session.add(entry)
    db_session.flush()
    db_session.add(
        models.UserArtwork(
            user_id=user.id,
            entry_id=entry.id,
            artwork_type="cover_v",
            source="sgdb",
            url="https://example.com/override.jpg",
        )
    )
    db_session.commit()

    r = client.get("/library?missing_art=true&view_mode=grid_v&view=all", headers=_HX)
    assert r.status_code == 200
    assert b"Override Game" not in r.content


# --- hero logo position ---


def _make_entry_with_hero_and_logo(db, user_id):
    """Manual entry with hero + logo artwork so the detail pane renders both."""
    g = models.Game(title="Logo Game")
    db.add(g)
    db.flush()
    rel = models.GameRelease(game_id=g.id, source="manual", platform="PC")
    db.add(rel)
    db.flush()
    db.add(models.GameArtwork(release_id=rel.id, artwork_type="hero", source="sgdb", url="https://example.com/hero.jpg", is_valid=True))
    entry = models.UserLibraryEntry(user_id=user_id, release_id=rel.id, import_source="manual")
    db.add(entry)
    db.flush()
    db.add(models.UserArtwork(user_id=user_id, entry_id=entry.id, artwork_type="logo", source="sgdb", url="https://example.com/logo.png"))
    db.commit()
    return entry


def test_set_logo_position_persists(client, db_session):
    _signup_and_login(client)
    user = db_session.query(models.User).first()
    entry = _make_entry_with_hero_and_logo(db_session, user.id)
    r = client.post(f"/library/entries/{entry.id}/logo-position", data={"position": "top-right"})
    assert r.status_code == 204
    db_session.expire_all()
    assert db_session.get(models.UserLibraryEntry, entry.id).logo_position == "top-right"
    # detail pane renders the anchor class
    r = client.get(f"/library/entries/{entry.id}/detail", headers=_HX)
    assert b"cgt-detail-hero__logo--top-right" in r.content
    # clearing (empty value) returns to default — no modifier class
    r = client.post(f"/library/entries/{entry.id}/logo-position", data={"position": ""})
    assert r.status_code == 204
    db_session.expire_all()
    assert db_session.get(models.UserLibraryEntry, entry.id).logo_position is None


def test_logo_position_hidden_removes_logo(client, db_session):
    _signup_and_login(client)
    user = db_session.query(models.User).first()
    entry = _make_entry_with_hero_and_logo(db_session, user.id)
    r = client.get(f"/library/entries/{entry.id}/detail", headers=_HX)
    assert b"cgt-detail-hero__logo" in r.content
    client.post(f"/library/entries/{entry.id}/logo-position", data={"position": "hidden"})
    r = client.get(f"/library/entries/{entry.id}/detail", headers=_HX)
    assert b"cgt-detail-hero__logo" not in r.content


def test_logo_position_rejects_unknown_value(client, db_session):
    _signup_and_login(client)
    user = db_session.query(models.User).first()
    entry = _make_entry_with_hero_and_logo(db_session, user.id)
    r = client.post(f"/library/entries/{entry.id}/logo-position", data={"position": "upside-down"})
    assert r.status_code == 422
    db_session.expire_all()
    assert db_session.get(models.UserLibraryEntry, entry.id).logo_position is None


def test_set_logo_scale_persists_and_renders(client, db_session):
    _signup_and_login(client)
    user = db_session.query(models.User).first()
    entry = _make_entry_with_hero_and_logo(db_session, user.id)
    r = client.post(f"/library/entries/{entry.id}/logo-scale", data={"scale": "xlarge"})
    assert r.status_code == 204
    db_session.expire_all()
    assert db_session.get(models.UserLibraryEntry, entry.id).logo_scale == "xlarge"
    r = client.get(f"/library/entries/{entry.id}/detail", headers=_HX)
    assert b"cgt-detail-hero__logo--scale-xlarge" in r.content
    # invalid value rejected, empty clears
    assert client.post(f"/library/entries/{entry.id}/logo-scale", data={"scale": "gigantic"}).status_code == 422
    assert client.post(f"/library/entries/{entry.id}/logo-scale", data={"scale": ""}).status_code == 204
    db_session.expire_all()
    assert db_session.get(models.UserLibraryEntry, entry.id).logo_scale is None


# --- import candidate whose matched entry was deleted ---


def _dangling_candidate(db, user_id):
    """add_to_existing candidate pointing at a library entry that no longer
    exists -- the state purge_psn.py left 243 of 244 PlayStation rows in."""
    # The app runs with PRAGMA foreign_keys=ON (models.py), so this state cannot
    # be created through it -- which is the point: purge_psn.py opens its own
    # raw sqlite3 connection, where the pragma defaults OFF, and deleted the
    # entries out from under these rows without a word. Reproduce it the same
    # way, or the bug is untestable.
    from sqlalchemy import text

    db.execute(text("PRAGMA foreign_keys=OFF"))
    cand = models.ImportCandidate(
        user_id=user_id,
        raw_title="Astro Bot",
        raw_platform="PS5",
        library_entry_id=999999,
        status="pending",
        proposed_action="add_to_existing",
    )
    db.add(cand)
    db.flush()
    db.add(
        models.ImportRow(
            candidate_id=cand.id,
            raw_title="Astro Bot",
            raw_platform="PS5",
            row_number=1,
            completed_at=datetime.date(2025, 1, 4),
            completed_at_precision="day",
        )
    )
    db.commit()
    db.execute(text("PRAGMA foreign_keys=ON"))
    return cand


def test_confirm_refuses_when_the_matched_entry_is_gone(client, db_session):
    """_confirm_add_to_existing writes a Completion with the candidate's
    library_entry_id and never checks the entry exists, so confirming one of
    these produced a completion attached to nothing: invisible in the library
    and unrecoverable, which is the single loss purge_psn.py refuses to risk.

    The card and row show the state, but a stale page can still post.
    """
    token = _signup_and_login(client)
    user = db_session.query(models.User).filter_by(api_token=token).first()
    cand = _dangling_candidate(db_session, user.id)

    before = db_session.query(models.Completion).count()
    r = client.post(f"/tools/import/{cand.id}/confirm", headers={"HX-Request": "true"})

    assert r.status_code == 409, "a confirm that cannot land must be refused"
    assert db_session.query(models.Completion).count() == before, "no orphaned completion"
    db_session.refresh(cand)
    assert cand.status == "pending", "the row stays in the queue to be fixed"


def test_rematch_relinks_one_candidate_to_the_current_library(client, db_session):
    """Re-matching a single row, rather than /tools/import/recheck, which
    re-runs every pending candidate and takes minutes on a real library."""
    token = _signup_and_login(client)
    user = db_session.query(models.User).filter_by(api_token=token).first()
    plat = models.Platform(name="PS5", display_name="PlayStation 5")
    db_session.add(plat)
    db_session.flush()
    entry = _add_game(db_session, user, title="Astro Bot", platform="PS5")
    entry.release.platform_id = plat.id
    db_session.commit()
    cand = _dangling_candidate(db_session, user.id)
    cand.platform_id = plat.id
    db_session.commit()

    r = client.post(f"/tools/import/{cand.id}/rematch", headers={"HX-Request": "true"})
    assert r.status_code == 200

    db_session.refresh(cand)
    assert cand.library_entry_id == entry.id, "re-pointed at the entry that exists now"
    assert cand.proposed_action == "add_to_existing"


def test_rematch_falls_back_to_create_new_when_nothing_matches(client, db_session):
    """No entry to attach to is a real answer, and create_new is the tab whose
    action actually works -- leaving it as add_to_existing offers a Confirm
    that cannot land."""
    token = _signup_and_login(client)
    user = db_session.query(models.User).filter_by(api_token=token).first()
    cand = _dangling_candidate(db_session, user.id)

    r = client.post(f"/tools/import/{cand.id}/rematch", headers={"HX-Request": "true"})
    assert r.status_code == 200

    db_session.refresh(cand)
    assert cand.library_entry_id is None
    assert cand.proposed_action == "create_new"


# --- import candidate reopen ---


def _make_confirmed_candidate(db, user_id, entry_id, link=True):
    """Confirmed add_to_existing candidate with one row + the completion its
    confirm would have created. link=False simulates a pre-linkage confirm."""
    cand = models.ImportCandidate(
        user_id=user_id,
        raw_title="Old Game",
        raw_platform="SNES",
        library_entry_id=entry_id,
        status="confirmed",
        proposed_action="add_to_existing",
    )
    db.add(cand)
    db.flush()
    comp = models.Completion(
        user_id=user_id,
        library_entry_id=entry_id,
        completed_at=datetime.date(2009, 6, 1),
        completed_at_precision="month",
        sort_order=7,
    )
    db.add(comp)
    db.flush()
    row = models.ImportRow(
        candidate_id=cand.id,
        raw_title="Old Game",
        raw_platform="SNES",
        row_number=7,
        completed_at=datetime.date(2009, 6, 1),
        completed_at_precision="month",
        created_completion_id=comp.id if link else None,
    )
    db.add(row)
    db.commit()
    return cand, comp


def _make_plain_entry(db, user_id):
    g = models.Game(title="Old Game")
    db.add(g)
    db.flush()
    rel = models.GameRelease(game_id=g.id, source="manual", platform="SNES")
    db.add(rel)
    db.flush()
    entry = models.UserLibraryEntry(user_id=user_id, release_id=rel.id, import_source="manual")
    db.add(entry)
    db.commit()
    return entry


def test_reopen_deletes_linked_completion_and_flips_pending(client, db_session):
    _signup_and_login(client)
    user = db_session.query(models.User).first()
    entry = _make_plain_entry(db_session, user.id)
    cand, comp = _make_confirmed_candidate(db_session, user.id, entry.id, link=True)
    comp_id, cand_id = comp.id, cand.id
    r = client.post(f"/tools/import/{cand_id}/reopen")
    assert r.status_code == 200
    db_session.expire_all()
    assert db_session.get(models.Completion, comp_id) is None
    reopened = db_session.get(models.ImportCandidate, cand_id)
    assert reopened.status == "pending"
    assert reopened.reviewed_at is None


def test_reopen_legacy_candidate_matches_by_row_fields(client, db_session):
    """Rows confirmed before created_completion_id existed still reopen —
    the completion is found by entry + date + sheet-row sort_order."""
    _signup_and_login(client)
    user = db_session.query(models.User).first()
    entry = _make_plain_entry(db_session, user.id)
    cand, comp = _make_confirmed_candidate(db_session, user.id, entry.id, link=False)
    comp_id, cand_id = comp.id, cand.id
    r = client.post(f"/tools/import/{cand_id}/reopen")
    assert r.status_code == 200
    db_session.expire_all()
    assert db_session.get(models.Completion, comp_id) is None
    assert db_session.get(models.ImportCandidate, cand_id).status == "pending"


def test_reopen_rejects_pending_candidate(client, db_session):
    _signup_and_login(client)
    user = db_session.query(models.User).first()
    entry = _make_plain_entry(db_session, user.id)
    cand, _ = _make_confirmed_candidate(db_session, user.id, entry.id)
    cand.status = "pending"
    db_session.commit()
    assert client.post(f"/tools/import/{cand.id}/reopen").status_code == 404


def test_confirmed_tab_lists_candidate_with_reopen_action(client, db_session):
    _signup_and_login(client)
    user = db_session.query(models.User).first()
    entry = _make_plain_entry(db_session, user.id)
    cand, _ = _make_confirmed_candidate(db_session, user.id, entry.id)
    r = client.get("/tools/import/review?tab=confirmed", headers=_HX)
    assert r.status_code == 200
    assert f"/tools/import/{cand.id}/reopen".encode() in r.content


def _make_import_candidate(db, user_id, title, platform_obj, action="create_new"):
    cand = models.ImportCandidate(
        user_id=user_id,
        raw_title=title,
        raw_platform=platform_obj.name,
        platform_id=platform_obj.id,
        status="pending",
        proposed_action=action,
    )
    db.add(cand)
    db.flush()
    return cand


def _make_named_entry(db, user_id, title, platform="Steam"):
    g = models.Game(title=title, display_name=title)
    db.add(g)
    db.flush()
    rel = models.GameRelease(game_id=g.id, source="manual", platform=platform)
    db.add(rel)
    db.flush()
    entry = models.UserLibraryEntry(user_id=user_id, release_id=rel.id, import_source="manual")
    db.add(entry)
    db.flush()
    return entry


def test_library_search_ranks_exact_over_substring_and_survives_cap(client, db_session):
    """Searching an exact title must return (and rank first) that entry even
    when many longer titles contain the query. Regression: alphabetical order +
    LIMIT dropped "Marvel Super Heroes" under 15+ "LEGO Marvel Super Heroes …"."""
    _signup_and_login(client)
    user = db_session.query(models.User).first()
    exact = _make_named_entry(db_session, user.id, "Marvel Super Heroes")
    # 30 substring decoys that sort BEFORE the exact title alphabetically and
    # would fill the old 15-cap (and even the new 25-cap) on their own.
    for i in range(30):
        _make_named_entry(db_session, user.id, f"LEGO Marvel Super Heroes {i:02d}")
    db_session.commit()
    exact_id = exact.id

    r = client.get("/library/games/search?q=Marvel+Super+Heroes&id_field=entry")
    assert r.status_code == 200
    body = r.text
    # the exact entry is present despite 30 substring matches sorting ahead of it
    marker = f'data-cgt-id="{exact_id}"'
    assert marker in body
    # and it ranks first — before any LEGO row
    assert body.index(marker) < body.index("LEGO Marvel Super Heroes")


def test_confirm_endpoint_rejects_non_add_to_existing(client, db_session):
    """create_new / needs_review candidates are confirmed via the in-place add
    modal (POST /library/games), so the confirm endpoint only handles
    add_to_existing and 400s otherwise (dead redirect branch removed)."""
    _signup_and_login(client)
    user = db_session.query(models.User).first()
    plat = models.Platform(name="Steam", display_name="Steam")
    db_session.add(plat)
    db_session.flush()
    cand = _make_import_candidate(db_session, user.id, "Some Game", plat, action="create_new")
    db_session.commit()
    r = client.post(f"/tools/import/{cand.id}/confirm")
    assert r.status_code == 400


def test_inplace_add_confirms_candidate_and_returns_oob_counts(client, db_session):
    """Adding a game with an import_candidate_id (the import page's in-place
    "Add new" modal) confirms the candidate, logs its completions, and returns
    the OOB count refresh — not a library row — so the page updates without a
    reload."""
    import datetime as _dt

    _signup_and_login(client)
    user = db_session.query(models.User).first()
    cand = models.ImportCandidate(
        user_id=user.id,
        raw_title="Chibi-Robo",
        raw_platform="GameCube",
        status="pending",
        proposed_action="create_new",
    )
    db_session.add(cand)
    db_session.flush()
    db_session.add(
        models.ImportRow(
            candidate_id=cand.id,
            raw_title="Chibi-Robo",
            raw_platform="GameCube",
            row_number=1,
            completed_at=_dt.date(2007, 12, 1),
            completed_at_precision="month",
            playthroughs=1,
        )
    )
    db_session.commit()
    cand_id = cand.id

    r = client.post(
        "/library/games",
        data={"title": "Chibi-Robo", "platform": "GameCube", "import_candidate_id": str(cand_id)},
    )
    assert r.status_code == 200
    # OOB count refresh, not a library row
    assert 'id="import-pending-count"' in r.text
    assert 'hx-swap-oob="true"' in r.text

    db_session.expire_all()
    reloaded = db_session.get(models.ImportCandidate, cand_id)
    assert reloaded.status == "confirmed"
    assert reloaded.library_entry_id is not None
    # completion logged from the sheet row, linkage stamped for Reopen
    row = db_session.query(models.ImportRow).filter_by(candidate_id=cand_id).first()
    assert row.created_completion_id is not None


def test_per_tab_cookie_filters_initial_render_and_is_tab_scoped(client, db_session):
    """A per-tab filter cookie binds into the initial SQL query (no query param,
    no client re-fetch) — and only for its own tab. This is the whole point of
    using cookies over localStorage: the server can render already filtered."""
    _signup_and_login(client)
    user = db_session.query(models.User).first()
    steam = models.Platform(name="Steam", display_name="Steam")
    switch = models.Platform(name="Switch", display_name="Switch")
    db_session.add_all([steam, switch])
    db_session.flush()
    _make_import_candidate(db_session, user.id, "Steam Game", steam, action="create_new")
    _make_import_candidate(db_session, user.id, "Switch Game", switch, action="create_new")
    _make_import_candidate(db_session, user.id, "Other Steam", steam, action="needs_review")
    db_session.commit()

    # Stored the way the browser actually writes it: encodeURIComponent turns
    # the ":" into "%3A", so the server must decode before matching.
    client.cookies.set("cgt-import-remember", "1")  # filter memory is opt-in (#189)
    client.cookies.set("cgt-import-create_new-platform", f"pid%3A{steam.id}")

    # create_new: cookie applies, no query param needed — server renders filtered
    r = client.get("/tools/import/review?tab=create_new", headers=_HX)
    assert "Steam Game" in r.text
    assert "Switch Game" not in r.text

    # needs_review: the create_new cookie must NOT leak here
    r2 = client.get("/tools/import/review?tab=needs_review", headers=_HX)
    assert "Other Steam" in r2.text


def test_platform_filter_narrows_results_and_marks_selection(client, db_session):
    """The platform filter actually filters (only matching rows) and marks the
    chosen option selected — regression for the swap that showed every platform
    unfiltered."""
    _signup_and_login(client)
    user = db_session.query(models.User).first()
    steam = models.Platform(name="Steam", display_name="Steam")
    switch = models.Platform(name="Switch", display_name="Switch")
    db_session.add_all([steam, switch])
    db_session.flush()
    _make_import_candidate(db_session, user.id, "Steam Game", steam)
    _make_import_candidate(db_session, user.id, "Switch Game", switch)
    db_session.commit()

    # HX filter-change response: only the filtered rows (selects are not
    # re-emitted on a plain filter change — see the OOB test below).
    r = client.get(f"/tools/import/review?tab=create_new&platform=pid:{steam.id}", headers=_HX)
    assert r.status_code == 200
    assert "Steam Game" in r.text
    assert "Switch Game" not in r.text

    # Full page render carries the selects inline, with the chosen option marked.
    full = client.get(f"/tools/import/review?tab=create_new&platform=pid:{steam.id}")
    assert "Steam Game" in full.text
    assert "Switch Game" not in full.text
    assert f'value="pid:{steam.id}" selected' in full.text


def test_filter_selects_self_trigger_so_oob_replacement_keeps_them_working(client, db_session):
    """Each filter select must carry its own hx-get. The form used to listen via
    `change from:#import-platform-filter`, which binds to the element at load
    time — a tab switch replaces the selects out-of-band and orphaned that
    listener, silently killing filtering. Self-contained triggers get re-bound
    on every swap. Guard so nobody moves the trigger back onto the form."""
    _signup_and_login(client)
    user = db_session.query(models.User).first()
    steam = models.Platform(name="Steam", display_name="Steam")
    db_session.add(steam)
    db_session.flush()
    _make_import_candidate(db_session, user.id, "Steam Game", steam)
    db_session.commit()

    full = client.get("/tools/import/review?tab=create_new")
    body = full.text
    # the platform select block itself carries hx-get (self-triggering)
    seg = body[body.index('id="import-platform-filter"') :]
    seg = seg[: seg.index("</select>")]
    assert "hx-get=" in seg
    # and the form no longer re-declares a change-from listener for the selects
    assert "change from:#import-platform-filter" not in body


def test_tab_switch_refreshes_selects_oob_but_filter_change_does_not(client, db_session):
    """refresh_filters=1 (tab buttons) re-emits the selects out-of-band; a plain
    filter-change request must NOT — otherwise it repaints the select the user
    is mid-interaction with, which broke live filtering before."""
    _signup_and_login(client)
    user = db_session.query(models.User).first()
    steam = models.Platform(name="Steam", display_name="Steam")
    db_session.add(steam)
    db_session.flush()
    _make_import_candidate(db_session, user.id, "Steam Game", steam)
    db_session.commit()

    with_refresh = client.get("/tools/import/review?tab=create_new&refresh_filters=1", headers=_HX)
    assert 'hx-swap-oob="true"' in with_refresh.text

    without = client.get("/tools/import/review?tab=create_new", headers=_HX)
    assert 'hx-swap-oob="true"' not in without.text


def test_full_page_load_never_duplicates_selects_even_with_refresh_flag(client, db_session):
    """A pushed tab-switch URL can carry refresh_filters=1; reloading it does a
    full (non-HX) render. That must not emit a second, OOB copy of the selects
    inside the content div (duplicate ids)."""
    _signup_and_login(client)
    user = db_session.query(models.User).first()
    steam = models.Platform(name="Steam", display_name="Steam")
    db_session.add(steam)
    db_session.flush()
    _make_import_candidate(db_session, user.id, "Steam Game", steam)
    db_session.commit()

    r = client.get("/tools/import/review?tab=create_new&refresh_filters=1")
    assert r.status_code == 200
    assert 'hx-swap-oob="true"' not in r.text
    assert r.text.count('id="import-platform-filter"') == 1


def test_confirmed_tab_filter_dropdowns_populate_from_confirmed_candidates(client, db_session):
    """The confirmed tab lists status=="confirmed" candidates with ANY
    proposed_action, but the dropdown builders used to hardcode
    status=="pending" AND proposed_action==tab — matching nothing there, so
    platform/year selects rendered empty on that tab."""
    _signup_and_login(client)
    user = db_session.query(models.User).first()
    entry = _make_plain_entry(db_session, user.id)
    # confirmed candidate (SNES platform row + 2009 completion row via helper)
    cand, _ = _make_confirmed_candidate(db_session, user.id, entry.id)
    snes = models.Platform(name="SNES", display_name="Super Nintendo")
    db_session.add(snes)
    db_session.flush()
    cand.platform_id = snes.id
    # pending decoy on another platform/year — must NOT bleed into confirmed's options
    steam = models.Platform(name="Steam", display_name="Steam")
    db_session.add(steam)
    db_session.flush()
    decoy = _make_import_candidate(db_session, user.id, "Pending Game", steam)
    db_session.add(
        models.ImportRow(
            candidate_id=decoy.id,
            raw_title="Pending Game",
            raw_platform="Steam",
            row_number=1,
            completed_at=datetime.date(2021, 3, 2),
            completed_at_precision="day",
        )
    )
    db_session.commit()

    # Full render of the confirmed tab: selects carry the confirmed set's options
    full = client.get("/tools/import/review?tab=confirmed")
    assert full.status_code == 200
    assert f'value="pid:{snes.id}"' in full.text
    assert 'value="2009"' in full.text
    assert f'value="pid:{steam.id}"' not in full.text
    assert 'value="2021"' not in full.text

    # and the platform filter actually narrows the confirmed list
    r = client.get(f"/tools/import/review?tab=confirmed&platform=pid:{snes.id}", headers=_HX)
    assert "Old Game" in r.text


def test_bulk_confirm_confirms_only_eligible_candidates(client, db_session):
    _signup_and_login(client)
    user = db_session.query(models.User).first()
    entry = _make_plain_entry(db_session, user.id)

    def make_pending(title, action="add_to_existing", entry_id=entry.id, row_number=1):
        cand = models.ImportCandidate(
            user_id=user.id,
            raw_title=title,
            raw_platform="SNES",
            library_entry_id=entry_id if action == "add_to_existing" else None,
            status="pending",
            proposed_action=action,
        )
        db_session.add(cand)
        db_session.flush()
        db_session.add(
            models.ImportRow(
                candidate_id=cand.id,
                raw_title=title,
                raw_platform="SNES",
                row_number=row_number,
                completed_at=datetime.date(2010, 1, 1),
                completed_at_precision="day",
            )
        )
        db_session.commit()
        return cand

    a = make_pending("Bulk A", row_number=1)
    # Distinct sheet row number — same entry+date+row_number would trip the
    # intentional duplicate-skip guard (that's re-upload protection, not a bug)
    b = make_pending("Bulk B", row_number=2)
    c = make_pending("Not Matched", action="create_new")
    ids = f"{a.id},{b.id},{c.id},99999"
    a_id, b_id, c_id = a.id, b.id, c.id

    r = client.post("/tools/import/confirm-bulk", data={"ids": ids})
    assert r.status_code == 200
    assert b"Confirmed 2 candidates" in r.content
    db_session.expire_all()
    assert db_session.get(models.ImportCandidate, a_id).status == "confirmed"
    assert db_session.get(models.ImportCandidate, b_id).status == "confirmed"
    assert db_session.get(models.ImportCandidate, c_id).status == "pending"
    comps = db_session.query(models.Completion).filter(models.Completion.library_entry_id == entry.id).all()
    assert len(comps) == 2
    # linkage stamped so these are reopen-able
    rows = db_session.query(models.ImportRow).filter(models.ImportRow.created_completion_id.isnot(None)).count()
    assert rows == 2


def test_bulk_confirm_requires_ids(client):
    _signup_and_login(client)
    assert client.post("/tools/import/confirm-bulk", data={"ids": ""}).status_code == 422


def test_bulk_dismiss_dismisses_pending_candidates(client, db_session):
    _signup_and_login(client)
    user = db_session.query(models.User).first()
    entry = _make_plain_entry(db_session, user.id)
    cand = models.ImportCandidate(
        user_id=user.id,
        raw_title="Bulk Dismiss Me",
        raw_platform="SNES",
        library_entry_id=entry.id,
        status="pending",
        proposed_action="add_to_existing",
    )
    db_session.add(cand)
    db_session.commit()
    cand_id = cand.id
    r = client.post("/tools/import/dismiss-bulk", data={"ids": str(cand_id)})
    assert r.status_code == 200
    assert b"Dismissed 1 candidate" in r.content
    db_session.expire_all()
    assert db_session.get(models.ImportCandidate, cand_id).status == "dismissed"


def test_link_confirms_immediately(client, db_session):
    """Picking a library entry in the Link modal IS the decision — the
    candidate confirms against it in the same save."""
    _signup_and_login(client)
    user = db_session.query(models.User).first()
    entry = _make_plain_entry(db_session, user.id)
    cand = models.ImportCandidate(
        user_id=user.id,
        raw_title="Ninja Gaiden Sigma B",
        raw_platform="Steam",
        status="pending",
        proposed_action="create_new",
    )
    db_session.add(cand)
    db_session.flush()
    row = models.ImportRow(
        candidate_id=cand.id,
        raw_title="Ninja Gaiden Sigma B",
        raw_platform="Steam",
        row_number=3,
        completed_at=datetime.date(2026, 7, 1),
        completed_at_precision="day",
        raw_notes="Played with Ninja Gaiden Sigma Black mod.",
    )
    db_session.add(row)
    db_session.commit()
    cand_id, row_id, entry_id = cand.id, row.id, entry.id

    r = client.post(f"/tools/import/{cand_id}/link", data={"library_entry_id": str(entry_id)})
    assert r.status_code == 200
    assert b"Confirmed against" in r.content
    db_session.expire_all()
    cand = db_session.get(models.ImportCandidate, cand_id)
    assert cand.status == "confirmed"
    assert cand.library_entry_id == entry_id
    comp = db_session.query(models.Completion).filter(models.Completion.library_entry_id == entry_id).one()
    assert "Sigma Black mod" in comp.notes
    # linkage stamped -> reopenable
    assert db_session.get(models.ImportRow, row_id).created_completion_id == comp.id
    # link modal only offered for pending candidates
    assert client.get(f"/tools/import/{cand_id}/link").status_code == 404


def test_edit_without_link_saves_row_edits_and_rematches(client, db_session):
    _signup_and_login(client)
    user = db_session.query(models.User).first()
    cand = models.ImportCandidate(
        user_id=user.id,
        raw_title="Some Unmatched Game",
        raw_platform="",
        status="pending",
        proposed_action="needs_review",
    )
    db_session.add(cand)
    db_session.flush()
    row = models.ImportRow(
        candidate_id=cand.id,
        raw_title="Some Unmatched Game",
        raw_platform="",
        row_number=1,
        completed_at=datetime.date(2020, 5, 5),
        completed_at_precision="day",
    )
    db_session.add(row)
    db_session.commit()
    cand_id, row_id = cand.id, row.id

    r = client.post(
        f"/tools/import/{cand_id}/edit",
        data={
            "raw_title": "Some Unmatched Game",
            "raw_platform": "",
            "row_id": str(row_id),
            "row_date": "",
            "row_playthroughs": "1+",
            "row_notes": "note here",
        },
    )
    assert r.status_code == 200
    db_session.expire_all()
    assert db_session.get(models.ImportCandidate, cand_id).status == "pending"
    row = db_session.get(models.ImportRow, row_id)
    assert row.completed_at is None
    assert row.playthroughs == "1+"
    assert row.raw_notes == "note here"


def test_confirm_and_dismiss_are_noops_on_confirmed_candidate(client, db_session):
    """Stale duplicate rows (from overlapping infinite-scroll fetches) must
    not re-process or dismiss an already-confirmed candidate."""
    _signup_and_login(client)
    user = db_session.query(models.User).first()
    entry = _make_plain_entry(db_session, user.id)
    cand, comp = _make_confirmed_candidate(db_session, user.id, entry.id, link=True)
    cand_id, comp_id = cand.id, comp.id

    r = client.post(f"/tools/import/{cand_id}/confirm")
    assert r.status_code == 200
    db_session.expire_all()
    assert db_session.get(models.ImportCandidate, cand_id).status == "confirmed"
    assert db_session.query(models.Completion).count() == 1

    r = client.post(f"/tools/import/{cand_id}/dismiss")
    assert r.status_code == 200
    db_session.expire_all()
    assert db_session.get(models.ImportCandidate, cand_id).status == "confirmed"
    assert db_session.get(models.Completion, comp_id) is not None


def test_matcher_spaceless_exact_and_display_name(client, db_session):
    """'Blade Chimera' matches Steam's 'BLADECHIMERA' (spaceless tier), and
    a user-corrected display name is matchable at the exact tier."""
    from backend import importer

    _signup_and_login(client)
    user = db_session.query(models.User).first()
    plat = models.Platform(name="Steam", display_name="Steam", is_custom=True)
    db_session.add(plat)
    db_session.flush()

    def make_entry(title, display_name=None):
        g = models.Game(title=title, display_name=display_name)
        db_session.add(g)
        db_session.flush()
        rel = models.GameRelease(game_id=g.id, source="steam", platform="Steam", platform_id=plat.id)
        db_session.add(rel)
        db_session.flush()
        e = models.UserLibraryEntry(user_id=user.id, release_id=rel.id, import_source="steam_import")
        db_session.add(e)
        db_session.commit()
        return e

    chimera = make_entry("BLADECHIMERA")
    renamed = make_entry("2", display_name="Dead Rising 3: Operation Broken Eagle")

    hit = importer._best_matching_entry(db_session, user.id, "Blade Chimera", plat.id)
    assert hit is not None and hit.id == chimera.id

    hit = importer._best_matching_entry(db_session, user.id, "Dead Rising 3: Operation Broken Eagle", plat.id)
    assert hit is not None and hit.id == renamed.id

    # sequels must never spaceless-collide: II vs III differ spaceless too,
    # but prove it end-to-end
    make_entry("Golden Axe III")
    hit = importer._best_matching_entry(db_session, user.id, "Golden Axe II", plat.id)
    assert hit is None or "III" not in hit.release.game.title

    # fuzzy pass: single-letter sheet typo still matches...
    fashion = make_entry("Fashion Police Squad")
    hit = importer._best_matching_entry(db_session, user.id, "Fasion Police Squad", plat.id)
    assert hit is not None and hit.id == fashion.id
    # ...but near-miss DIFFERENT titles stay unmatched (ratio below bar)
    make_entry("Mass Effect")
    hit = importer._best_matching_entry(db_session, user.id, "Mass Defect", plat.id)
    assert hit is None or hit.release.game.title != "Mass Effect"

    # number words == digits: sheet "Episode 2" matches Steam's "Episode Two"
    ep2 = make_entry("BioShock Infinite: Burial at Sea - Episode Two")
    hit = importer._best_matching_entry(db_session, user.id, "Bioshock Infinite: Burial at Sea Episode 2", plat.id)
    assert hit is not None and hit.id == ep2.id
    # ...and Roman numerals deliberately do NOT map to digits
    mmx = make_entry("Mega Man X")
    make_entry("Mega Man 10")
    hit = importer._best_matching_entry(db_session, user.id, "Mega Man X", plat.id)
    assert hit is not None and hit.id == mmx.id

    # single-letter numeral fallback: X↔10 converts ONLY when the literal
    # has no exact match — library with just "Final Fantasy 10" catches a
    # sheet "Final Fantasy X" (and Mega Man X above still prefers its
    # literal because exact runs first)
    ff10 = make_entry("Final Fantasy 10")
    hit = importer._best_matching_entry(db_session, user.id, "Final Fantasy X", plat.id)
    assert hit is not None and hit.id == ff10.id

    # multi-char Roman numerals == digits: Blasphemous II matches 2
    blas2 = make_entry("Blasphemous 2")
    hit = importer._best_matching_entry(db_session, user.id, "Blasphemous II", plat.id)
    assert hit is not None and hit.id == blas2.id

    # containment tier: multi-candidate pools resolve to the entry with
    # strictly fewest leftover tokens — RE VII picks Biohazard over the
    # Teaser demo; identical-leftover ties (RE2 original vs remake) refuse
    re7b = make_entry("Resident Evil 7 Biohazard")
    make_entry("Resident Evil 7 Teaser: Beginning Hour")
    hit = importer._best_matching_entry(db_session, user.id, "Resident Evil VII", plat.id)
    assert hit is not None and hit.id == re7b.id
    # tie at equal leftovers → genuinely ambiguous → refuse
    make_entry("Silent Hill 2 Remake")
    make_entry("Silent Hill 2 Classic")
    hit = importer._best_matching_entry(db_session, user.id, "Silent Hill 2", plat.id)
    assert hit is None

    # rogue-match regressions (live 2026-07-12): bare title must not bind a
    # numbered sequel, numbers must not jump structures, and DLC sheet rows
    # must not collapse onto their base game (forward-only containment)
    make_entry("Mega Man 11")
    make_entry("Mega Man Legacy Collection 2")
    hit = importer._best_matching_entry(db_session, user.id, "Mega Man", plat.id)
    assert hit is None
    hit = importer._best_matching_entry(db_session, user.id, "Mega Man 2", plat.id)
    assert hit is None
    make_entry("Alan Wake")
    hit = importer._best_matching_entry(db_session, user.id, "Alan Wake: The Signal", plat.id)
    assert hit is None
    # a LEADING extra word is a different game, not a decorated title
    make_entry("LEGO MARVEL Super Heroes")
    hit = importer._best_matching_entry(db_session, user.id, "Marvel Super Heroes", plat.id)
    assert hit is None

    # accented characters normalize to their plain forms: Abzu == ABZÛ
    abzu = make_entry("ABZ\u00db")
    hit = importer._best_matching_entry(db_session, user.id, "Abzu", plat.id)
    assert hit is not None and hit.id == abzu.id


# --- Bulk edit (#175) ---


def _bulk_entry(db, user, *, source="manual", hidden=False, platform="PS4", n=1):
    game = models.Game(title=f"Bulk {source} {n}")
    db.add(game)
    db.flush()
    rel = models.GameRelease(game_id=game.id, platform=platform, source=source, external_id=f"BULK{source}{n}")
    db.add(rel)
    db.flush()
    e = models.UserLibraryEntry(user_id=user.id, release_id=rel.id, import_source=source, is_hidden=hidden)
    db.add(e)
    db.commit()
    return e


def test_bulk_edit_only_touches_fields_you_changed(client, db_session):
    """Setting one field must not disturb another (every field defaults to keep)."""
    token = _signup_and_login(client)
    user = db_session.query(models.User).filter_by(api_token=token).first()
    e = _bulk_entry(db_session, user, hidden=True, n=3)

    client.post("/library/entries/bulk-edit", data={"ids": str(e.id), "is_hidden": "true"})
    db_session.refresh(e)
    assert e.is_hidden is True


def test_bulk_edit_hidden(client, db_session):
    token = _signup_and_login(client)
    user = db_session.query(models.User).filter_by(api_token=token).first()
    e = _bulk_entry(db_session, user, hidden=False, n=5)
    client.post("/library/entries/bulk-edit", data={"ids": str(e.id), "is_hidden": "true"})
    db_session.refresh(e)
    assert e.is_hidden is True and e.is_hidden_user_set is True


def test_bulk_edit_platform_rejected_when_any_entry_is_synced(client, db_session):
    """Rewriting a synced entry's platform would break its next re-sync match,
    so the whole request is refused rather than partially applied."""
    token = _signup_and_login(client)
    user = db_session.query(models.User).filter_by(api_token=token).first()
    manual = _bulk_entry(db_session, user, source="manual", n=6)
    synced = _bulk_entry(db_session, user, source="psn", n=7)

    r = client.post("/library/entries/bulk-edit", data={"ids": f"{manual.id},{synced.id}", "platform": "PS5"})
    assert r.status_code == 422
    assert b"manually-added" in r.content
    db_session.refresh(manual)
    assert manual.release.platform == "PS4"  # nothing applied


def test_bulk_edit_platform_applies_to_all_manual_selection(client, db_session):
    token = _signup_and_login(client)
    user = db_session.query(models.User).filter_by(api_token=token).first()
    e = _bulk_entry(db_session, user, source="manual", platform="PS4", n=8)
    r = client.post("/library/entries/bulk-edit", data={"ids": str(e.id), "platform": "PS5"})
    assert r.status_code == 200
    db_session.refresh(e)
    assert e.release.platform == "PS5"


def test_bulk_edit_rejects_empty_selection_and_no_changes(client, db_session):
    token = _signup_and_login(client)
    user = db_session.query(models.User).filter_by(api_token=token).first()
    e = _bulk_entry(db_session, user, n=9)
    assert client.post("/library/entries/bulk-edit", data={"ids": ""}).status_code == 422
    assert client.post("/library/entries/bulk-edit", data={"ids": str(e.id)}).status_code == 422


def test_bulk_edit_ignores_other_users_entries(client, db_session):
    _signup_and_login(client, username="alice")
    alice = db_session.query(models.User).filter_by(username="alice").first()
    theirs = _bulk_entry(db_session, alice, n=10)
    _signup_and_login(client, username="bob")
    r = client.post("/library/entries/bulk-edit", data={"ids": str(theirs.id), "is_hidden": "true"})
    assert r.status_code == 404
    db_session.refresh(theirs)


def test_stale_filter_cookie_is_dropped_not_silently_applied(client, db_session):
    """A remembered filter only survives while it's still an option for the tab.

    The dropdowns are built from the tab's own candidates, so confirming the
    last row on a platform drops it from the list — but the cookie still named
    it. The server kept filtering by it while the select, having no option to
    render, showed "All platforms": a queue that read as empty with no filter
    visible to clear, fixable only by changing the filter and changing back."""
    _signup_and_login(client)
    user = db_session.query(models.User).first()
    steam = models.Platform(name="Steam", display_name="Steam")
    db_session.add(steam)
    db_session.flush()
    _make_import_candidate(db_session, user.id, "Steam Game", steam)
    db_session.commit()

    # A cookie naming a platform this tab has no candidates for.
    client.cookies.set("cgt-import-remember", "1")  # filter memory is opt-in (#189)
    client.cookies.set("cgt-import-create_new-platform", "pid%3A999999")
    body = client.get("/tools/import/review?tab=create_new").text
    client.cookies.delete("cgt-import-create_new-platform")

    assert "Steam Game" in body
    assert "Nothing matches these filters" not in body


def test_valid_filter_cookie_is_still_honoured(client, db_session):
    """The fix must not break stickiness itself — a cookie naming a real option
    still filters."""
    _signup_and_login(client)
    user = db_session.query(models.User).first()
    steam = models.Platform(name="Steam", display_name="Steam")
    switch = models.Platform(name="Switch", display_name="Nintendo Switch")
    db_session.add_all([steam, switch])
    db_session.flush()
    _make_import_candidate(db_session, user.id, "Steam Game", steam)
    _make_import_candidate(db_session, user.id, "Switch Game", switch)
    db_session.commit()

    client.cookies.set("cgt-import-remember", "1")  # filter memory is opt-in (#189)
    client.cookies.set("cgt-import-create_new-platform", f"pid%3A{steam.id}")
    body = client.get("/tools/import/review?tab=create_new").text
    client.cookies.delete("cgt-import-create_new-platform")
    assert "Steam Game" in body
    assert "Switch Game" not in body


def test_review_pages_defer_their_card_stack_init(client, db_session):
    """A body <script> runs DURING parse; app.js carries `defer` and runs after.

    So an inline block that reaches cgtPlaceCards on its way in throws
    ReferenceError, and match review's cards are rendered with
    cgt-match-card--hidden (opacity: 0) waiting to be placed -- the stack came
    up blank on every load and nothing in the suite noticed, because the failure
    is browser-side and the HTML is identical either way (#195).

    Mechanical guard: any inline script that calls the shared placer must also
    wait for DOMContentLoaded, which fires after deferred scripts have run.
    """
    import re
    from html.parser import HTMLParser

    # A real parser, not a regex. The first version matched <script ...>(.*?)
    # </script> and CodeQL flagged it as an HTML filter that misses <SCRIPT>,
    # then </script >, and would keep finding spellings -- because it reads any
    # tag-shaped regex as a sanitizer. Parsing the page the way a browser does
    # ends that argument and is the honest way to find the inline blocks anyway.
    class _InlineScripts(HTMLParser):
        def __init__(self):
            super().__init__()
            self.blocks: list[str] = []
            self._open = False

        def handle_starttag(self, tag, attrs):
            if tag == "script" and not any(k == "src" for k, _ in attrs):
                self._open = True
                self.blocks.append("")

        def handle_endtag(self, tag):
            if tag == "script":
                self._open = False

        def handle_data(self, data):
            if self._open:
                self.blocks[-1] += data

    _signup_and_login(client)
    for path in ("/tools/match-review", "/tools/import/review", "/tools/psn-review"):
        parser = _InlineScripts()
        parser.feed(client.get(path).text)
        for block in parser.blocks:
            if "cgtPlaceCards" not in block:
                continue
            registered = re.search(r"addEventListener\(\s*['\"]DOMContentLoaded", block)
            assert registered, f"{path}: places cards during parse, before app.js exists"


def test_html_is_never_cached_but_static_still_is(client, db_session):
    """The asset version lives in the PAGE, so a cached page pins a stale
    stylesheet and the browser never even asks for the new one — the mechanism
    behind three separate false bug hunts in this project. Per-route headers
    didn't catch it: one page of nine had them."""
    _signup_and_login(client)
    for path in ("/", "/tools", "/library", "/completions", "/tools/psn-review", "/tools/import/review", "/tools/match-review"):
        r = client.get(path)
        assert r.headers.get("cache-control") == "no-store", path

    # HTMX partials are dynamic data too.
    partial = client.get("/tools/psn-review", headers={"HX-Request": "true"})
    assert partial.headers.get("cache-control") == "no-store"

    # /static stays cacheable — versioning it is the whole point.
    css = client.get("/static/css/theme.css")
    assert css.status_code == 200
    assert css.headers.get("cache-control") != "no-store"


def test_static_version_tracks_edits_without_a_restart(tmp_path, monkeypatch):
    """uvicorn --reload watches .py only, so a CSS-only edit produced no
    restart, no new version, and a browser correctly serving the old file.
    Recomputing per render is ~0.07ms over six files."""
    import os
    import time

    from backend import main

    static = tmp_path / "static"
    (static / "css").mkdir(parents=True)
    asset = static / "css" / "theme.css"
    asset.write_text("a{}")
    monkeypatch.setattr(main, "STATIC_DIR", str(static))

    first = main._compute_static_version()
    time.sleep(0.01)
    asset.write_text("b{}")
    os.utime(asset, (time.time() + 5, time.time() + 5))

    assert main._compute_static_version() != first, "a CSS edit must change the version"


def test_base_template_calls_the_version_rather_than_baking_it_in():
    """{{ static_version }} on a callable renders its repr, silently producing a
    constant cache-bust — guard the call parentheses."""
    html = open("frontend/templates/base.html").read()
    assert "?v={{ static_version }}" not in html
    assert html.count("?v={{ static_version() }}") == 5


def test_home_widgets_use_linked_numbers_not_footer_buttons(client, db_session):
    """The footer buttons duplicated destinations the numbers already imply, and
    at three per row they wrapped — cluttered and asymmetric. The numbers are the
    links now, and the reclaimed space goes to content."""
    _signup_and_login(client)
    body = client.get("/").text

    assert "cgt-tool-card__actions" not in body, "no footer buttons on Home"
    # The headline stats are the links.
    assert 'class="cgt-tool-stat cgt-tool-stat--blue cgt-tool-stat--link" href="/completions"' in body
    assert 'class="cgt-tool-stat cgt-tool-stat--lavender cgt-tool-stat--link" href="/library"' in body
    # Undecorated, with the hover carrying the affordance.
    css = open("frontend/static/css/theme.css").read()
    assert "a.cgt-tool-stat--link {" in css
    assert "text-decoration: none;" in css[css.index("a.cgt-tool-stat--link {") :][:400]
    assert "a.cgt-tool-stat--link:hover" in css


def test_this_year_widget_shows_progress_against_the_goal(client, db_session):
    """Count + Goal is the original pairing. To go, Best month and last year's
    total were added later to fill a stretched card, making five stats that
    wrapped onto two rows — clutter once the cards shrank. The card fills
    itself via the bar strip now, so the extra stats stay gone."""
    from backend import models

    token = _signup_and_login(client)
    user = db_session.query(models.User).filter_by(api_token=token).first()
    import datetime

    entry = _make_named_entry(db_session, user.id, "Done Game")
    year = datetime.date.today().year
    db_session.add(models.Completion(user_id=user.id, library_entry_id=entry.id, completed_at=datetime.date(year, 3, 14)))
    db_session.commit()

    body = client.get("/").text
    assert f"Completions in {year}" in body
    assert ">Goal<" in body
    # The three later additions stay retired.
    assert "To go" not in body
    assert "Best &mdash;" not in body and "Best —" not in body
    assert f"{year - 1} total" not in body
    # Two stats in the card, not five.
    card = body[body.index("This year") :]
    card = card[: card.index("cgt-month-bars")]
    assert card.count("cgt-tool-stat__value") == 2, "This-year card should carry count + goal"


def test_this_year_widget_does_not_query_last_year(client, db_session):
    """Dropping the stat should drop its query too, not leave it computed and
    thrown away."""
    import inspect

    from backend import pages

    src = inspect.getsource(pages.home_page)
    assert "year - 1" not in src, "last-year count is still being queried"
    assert "best_month" not in src, "best-month is still being computed"


def test_needs_attention_surfaces_missing_artwork(client, db_session):
    """Every card is forced to the tallest one's height, so a sparse card is
    dead space. Missing artwork is real work and already links somewhere."""
    from backend import models

    token = _signup_and_login(client)
    user = db_session.query(models.User).filter_by(api_token=token).first()
    _make_named_entry(db_session, user.id, "Artless Game")
    db_session.commit()

    body = client.get("/").text
    assert "library &middot; missing artwork" in body or "library · missing artwork" in body
    assert "/library?missing_art=true" in body
    # ...and it counts toward "caught up", or the card would claim done with
    # work still listed under it.
    assert "All caught up." not in body


def test_home_places_each_widget_in_its_named_area(client, db_session):
    """Every card used to be forced to the tallest one's height, so widening the
    Library list handed the two short cards a screenful of dead space. They
    share a column; the list-shaped cards span both rows beside them. Three
    columns at most -- four squeezed every list -- so each card names its
    area in the grid rather than relying on where auto-flow drops it."""
    _signup_and_login(client)
    body = client.get("/").text

    assert "cgt-home-grid" in body
    # Scope to the grid — "Library" also appears in the nav, ahead of it.
    grid = body[body.index('id="home-widgets"') :]
    for area, title in (("year", "This year"), ("attn", "Needs attention"), ("lib", "Library"), ("done", "Recently completed")):
        card = grid[grid.index(f"cgt-home-{area}") :]
        assert card[: card.index("</div>")].endswith(title), f"{title} sits in the {area} area"
    assert grid.count("cgt-tool-card--tall") == 2

    # Tools keeps the plain uniform grid — this is a Home-only layout.
    tools = client.get("/tools").text
    assert "cgt-home-grid" not in tools


def test_home_achievements_widget_is_absent_until_something_is_on_file(client, db_session):
    """No Steam or PSN sync means no card -- not a card of zeros beside the
    real ones."""
    _signup_and_login(client)
    body = client.get("/").text
    grid = body[body.index('id="home-widgets"') :]
    assert "Achievements" not in grid and "cgt-home-ach" not in grid
    assert grid.count("cgt-tool-card--tall") == 2


def _home_sets(db, user):
    """Seed the account the way the syncs leave it: per-set summaries for
    totals, per-account rows for unlocks, and library entries that own some
    of the sets. Half-Life 2 (Steam) and God of War (PSN) are in the library;
    Journey is a set with no game yet -- still in review."""
    import datetime

    def _entry(source, ext, title, raw=None):
        game = models.Game(title=title)
        db.add(game)
        db.flush()
        platform = "Steam" if source == "steam" else "PS4"
        rel = models.GameRelease(game_id=game.id, platform=platform, source=source, external_id=ext, raw_data=raw)
        db.add(rel)
        db.flush()
        db.add(models.UserLibraryEntry(user_id=user.id, release_id=rel.id))
        db.flush()

    def _summary(source, set_id, title, earned, total, progress, tiers=None):
        db.add(
            models.UserAchievementSet(
                user_id=user.id, source=source, set_id=set_id, title=title, earned=earned, total=total, progress=progress, tiers=tiers
            )
        )

    def _ach(source, set_id, ext, name, *, earned, when=None, tier=None, icon=None):
        d = models.AchievementDefinition(source=source, set_id=set_id, external_id=ext, name=name, tier=tier, icon_url=icon)
        db.add(d)
        db.flush()
        db.add(models.UserAchievement(user_id=user.id, definition_id=d.id, earned=earned, earned_at=when))

    def _tiers(plat, gold, silver, bronze):
        return {
            t: {"earned": e, "total": n}
            for t, (e, n) in zip(("platinum", "gold", "silver", "bronze"), (plat, gold, silver, bronze), strict=True)
        }

    _entry("steam", "220", "Half-Life 2")
    _summary("steam", "220", "Half-Life 2", 1, 2, 50)
    _ach("steam", "220", "HL2_A", "Defiant", earned=True, when=datetime.datetime(2024, 3, 8, 12, 0), icon="https://x/defiant.jpg")
    _ach("steam", "220", "HL2_B", "Lambda Locator", earned=False)

    _entry("psn", "CUSA1", "God of War", raw={"npCommunicationId": "NPWR1"})
    _summary("psn", "NPWR1", "God of War", 2, 3, 80, _tiers((1, 1), (1, 1), (0, 0), (0, 1)))
    _ach("psn", "NPWR1", "0", "Father and Son", earned=True, when=datetime.datetime(2024, 5, 1, 9, 0), tier="platinum")
    _ach("psn", "NPWR1", "1", "Past Haunts", earned=True, when=datetime.datetime(2024, 4, 2, 9, 0), tier="gold")
    _ach("psn", "NPWR1", "2", "Chosen Guest", earned=False, tier="bronze")

    _summary("psn", "NPWR9", "Journey", 2, 2, 100, _tiers((0, 0), (2, 2), (0, 0), (0, 0)))
    _ach("psn", "NPWR9", "0", "Transcendence", earned=True, when=datetime.datetime(2023, 1, 1), tier="gold")
    db.commit()


def test_home_achievements_widget_counts_per_platform_and_lists_recent_unlocks(client, db_session):
    """The one place achievement data shows until the detail pane learns a
    set (#136). Totals read the account's per-set summaries, which a sync
    records for every set the source reports -- a game in review counts as
    much as a confirmed one (#222). Each platform counts on its own: Steam
    achievements and PlayStation trophies are never summed. Each platform's
    card lists its own unlocks, newest first, linking to a game that shows
    the set, or naming the set when no game does yet."""
    import datetime

    _signup_and_login(client)
    user = db_session.query(models.User).first()
    _home_sets(db_session, user)

    body = client.get("/").text
    grid = body[body.index('id="home-widgets"') :]
    band = grid[grid.index("cgt-home-ach") :]
    # A band of platform cards, not a third tall one.
    assert grid.count("cgt-tool-card--tall") == 2
    assert "Recent unlocks" not in band, "no mixed list: each platform has its own"

    split = band.index("tag-platform-lavender")
    steam, psn = band[band.index("tag-platform-teal") : split], band[split:]
    # Steam: 1 of Half-Life 2's 2 achievements; nothing at 100%; no platinums.
    assert "Steam" in steam and ">1<" in steam and "Achievements" in steam and "cgt-tool-stat--teal" in steam
    assert "At 100%" in steam and ">0<" in steam and "Platinums" not in steam
    # PlayStation: God of War 2 + Journey 2 = 4 trophies; Journey at 100%; one platinum.
    assert "PlayStation" in psn and ">4<" in psn and "Trophies" in psn and "cgt-tool-stat--lavender" in psn
    assert "At 100%" in psn and "cgt-tool-stat--green" in psn and "Platinums" in psn
    # The other tiers ride on the trophy count's tooltip; no silver anywhere.
    assert 'title="Platinum 1 of 1 · Gold 3 of 3 · Bronze 0 of 1"' in psn
    assert "Earned" not in band and ">5<" not in band, "no cross-platform sum"

    # Each card lists only its own platform's unlocks.
    assert "Defiant" in steam and "Father and Son" not in steam and "Transcendence" not in steam
    assert "Defiant" not in psn
    order = [psn.index(n) for n in ("Father and Son", "Past Haunts", "Transcendence")]
    assert order == sorted(order), "newest unlock first"
    assert "Lambda Locator" not in band and "Chosen Guest" not in band, "unearned rows are not unlocks"
    hl = db_session.query(models.GameRelease).filter_by(source="steam", external_id="220").one().library_entries[0]
    assert f'href="/library?detail={hl.id}"' in steam
    assert 'src="https://x/defiant.jpg"' in steam and "cgt-ach-icon--empty" in psn
    assert "Half-Life 2" in steam and "Mar 8, 2024" in steam
    # Journey is still in review: its unlock lists under the set's own name,
    # with nothing to link to.
    at = psn.index("Transcendence")
    row_start = psn.rindex("cgt-detail-list-row", 0, at)
    journey = psn[row_start - len('<div class="') : at + 200]
    assert journey.startswith('<div class="cgt-detail-list-row'), "no link: no game shows the set yet"
    assert "Journey" in journey and datetime.date(2023, 1, 1).strftime("%b %-d, %Y") in journey


def test_home_counts_a_pc_copys_trophies_once_and_beside_its_steam_achievements(client, db_session):
    """Playing a game on Steam can earn BOTH: Steam achievements and, through
    PSN's PC integration, real PSN trophies. Both count, on their own rows.

    And if the game is later rebought on PS5, a second copy shows the same
    set -- one trophy list on the account, so the figures do not move (#222).
    """
    from backend import psn

    _signup_and_login(client)
    user = db_session.query(models.User).first()
    tokon_set = {"npCommunicationId": "NPWR30000_00"}

    def _entry(source, platform, ext, title, raw):
        game = models.Game(title=title)
        db_session.add(game)
        db_session.flush()
        rel = models.GameRelease(game_id=game.id, platform=platform, source=source, external_id=ext, raw_data=raw)
        db_session.add(rel)
        db_session.flush()
        entry = models.UserLibraryEntry(user_id=user.id, release_id=rel.id)
        db_session.add(entry)
        db_session.flush()
        return entry

    _entry("steam", "Steam", "3787240", "MARVEL Tōkon", {psn.PC_SET_KEY: tokon_set})
    db_session.add_all(
        [
            models.UserAchievementSet(user_id=user.id, source="steam", set_id="3787240", title="MARVEL Tōkon", earned=1, total=1),
            models.UserAchievementSet(
                user_id=user.id,
                source="psn",
                set_id="NPWR30000_00",
                title="MARVEL Tōkon: Fighting Souls",
                earned=2,
                total=2,
                tiers={"platinum": {"earned": 1, "total": 1}, "gold": {"earned": 1, "total": 1}},
            ),
        ]
    )
    db_session.commit()

    stats = client.get("/").text.split('id="home-widgets"')[1]
    stats = stats[stats.index("cgt-home-ach") :]
    # Steam 1 achievement and PlayStation 2 trophies, both from one game --
    # each on its own platform, never summed.
    split = stats.index("tag-platform-lavender")
    assert "tag-platform-teal" in stats[:split] and ">1<" in stats[:split] and "Achievements" in stats[:split]
    assert ">2<" in stats[split:] and "Trophies" in stats[split:]
    assert ">3<" not in stats

    # Rebought on PS5: a second copy that shows the same set. Still one trophy
    # list on the account -- the figures do not move.
    _entry("psn", "PS5", "PPSA30000_00", "MARVEL Tōkon (PS5)", tokon_set)
    db_session.commit()
    again = client.get("/").text.split('id="home-widgets"')[1]
    again = again[again.index("cgt-home-ach") :]
    psn_block = again[again.index("tag-platform-lavender") :]
    assert ">2<" in psn_block and ">4<" not in psn_block, "one NPWR, counted once"


def test_home_achievements_widget_shows_a_psn_only_library_from_its_totals(client, db_session):
    """No PSN entries, nothing for Steam -- just a set the sync recorded for a
    game still in review -- is still an account with trophies."""
    _signup_and_login(client)
    user = db_session.query(models.User).first()
    db_session.add(
        models.UserAchievementSet(
            user_id=user.id,
            source="psn",
            set_id="NPWR9",
            title="Journey",
            earned=1,
            total=2,
            progress=50,
            tiers={"gold": {"earned": 1, "total": 2}},
        )
    )
    db_session.commit()
    grid = client.get("/").text.split('id="home-widgets"')[1]
    assert "cgt-home-ach" in grid
    stats = grid[grid.index("cgt-home-ach") :]
    assert ">1<" in stats and "PlayStation" in stats and "Trophies" in stats
    assert "tag-platform-teal" not in stats, "no Steam card without Steam sets"
    assert "cgt-ach-card__recent" not in stats, "no rows, no unlock list"


def test_match_review_list_shows_what_confirm_produces(client, db_session):
    """#221: a row is the RESULT of the merge -- the synced game, its playtime
    and its own trophy or achievement list, plus every completion -- with the
    two inputs under it, and your title marked when it is the one that goes
    (casing counts: the merge keeps the synced spelling). Confidence is a
    group, not a chip; only a group of more than one offers Approve all."""
    import datetime

    _signup_and_login(client)
    user = db_session.query(models.User).first()

    def _entry(source, platform, ext, title, *, raw=None, playtime=None):
        game = models.Game(title=title)
        db_session.add(game)
        db_session.flush()
        rel = models.GameRelease(game_id=game.id, platform=platform, source=source, external_id=ext, raw_data=raw)
        db_session.add(rel)
        db_session.flush()
        entry = models.UserLibraryEntry(user_id=user.id, release_id=rel.id, playtime_minutes=playtime)
        db_session.add(entry)
        db_session.flush()
        return entry

    def _match(manual, source, ext, title, score):
        db_session.add(
            models.SyncMatchCandidate(
                manual_entry_id=manual.id, platform_source=source, external_id=ext, synced_title=title, match_score=score
            )
        )

    psn_title = "Castlevania Requiem: Symphony Of The Night & Rondo Of Blood"
    mine = _entry("manual", "PS4", None, "Castlevania Requiem: Symphony of the Night & Rondo of Blood")
    db_session.add(models.Completion(user_id=user.id, library_entry_id=mine.id, completed_at=datetime.date(2019, 11, 3), playthroughs="1"))
    _entry("psn", "PS4", "CUSA1", psn_title, raw={"npCommunicationId": "NPWR1"}, playtime=1518)
    db_session.add(models.UserAchievementSet(user_id=user.id, source="psn", set_id="NPWR1", earned=34, total=34))
    _match(mine, "psn", "CUSA1", psn_title, 1.0)

    hades = _entry("manual", "PC", None, "Hades")
    _entry("steam", "Steam", "2", "Hades", playtime=60)
    _match(hades, "steam", "2", "Hades", 0.95)

    chrome = _entry("manual", "PC", None, "Blazing Chrome")
    _entry("steam", "Steam", "1", "Blazing Chrome", playtime=366)
    db_session.add(models.UserAchievementSet(user_id=user.id, source="steam", set_id="1", earned=21, total=40))
    _match(chrome, "steam", "1", "Blazing Chrome", 0.8)
    db_session.commit()

    def _listing(page):
        return page[page.index('id="candidate-list"') : page.index('id="candidate-stack"')]

    # Opens on the first tab with something in it; each badge is its count.
    body = client.get("/tools/match-review").text
    for key, n in (("high", 2), ("medium", 1), ("low", 0), ("several", 0), ("dismissed", 0)):
        assert f'id="match-tab-count-{key}">{n}<' in body, key
    high = _listing(body)
    assert "Castlevania Requiem" in high and "Hades" in high and "Blazing Chrome" not in high, "a tab holds only its own rows"
    medium = _listing(client.get("/tools/match-review?tab=medium").text)

    # One slot per fact on line two; an empty slot shows nothing but keeps
    # its width, so the next one still lines up.
    assert 'cgt-result-stat--hours">25.3 hrs<' in high
    assert 'cgt-result-stat--progress">34/34 trophies<' in high
    assert 'cgt-result-stat--completions">1 completion<' in high
    assert 'cgt-result-stat--progress">21/40 achievements<' in medium, "a Steam game counts achievements"
    assert 'cgt-result-stat--completions"><' in medium, "no completions on either side: blank, not a dash"
    assert "no completions" not in body and 'stat--hours">—' not in body
    assert "PSN sync" in high and "Steam sync" in medium
    assert "cgt-result-source--replaced" in high, "your differently-cased title is the one that goes"
    assert "(November 3, 2019)" in high
    assert medium.count("cgt-result-source--replaced") == 0, "same title: nothing is replaced"
    assert "Not a match" in high and ">Dismiss<" not in high

    # The footer is the same on every tab: Scan for matches always, bulk
    # actions behind Bulk mode, and Clear only where there is something to clear.
    assert "Scan for matches" in body and 'id="match-bulk-toggle"' in body and "Confirm selected" in body
    assert "Clear selected" not in body and "Show dismissed" not in body and "Merge all high-confidence" not in body


def test_match_review_dismissed_tab_and_clear(client, db_session):
    """Dismissed matches have a tab of their own, at full strength -- they used
    to sit faded in with the live ones, and a faded card let the stack behind
    it show through. Clear forgets the answer: the record is the only thing
    stopping the scanner re-proposing the pair, so it goes, and the pair comes
    back on the next scan. Only a dismissed match can be cleared."""
    _signup_and_login(client)
    user = db_session.query(models.User).first()

    def _pair(title, ext, status):
        rows = []
        for source in ("manual", "steam"):
            game = models.Game(title=title)
            db_session.add(game)
            db_session.flush()
            rel = models.GameRelease(
                game_id=game.id,
                platform="Steam" if source == "steam" else "PC",
                source=source,
                external_id=ext if source == "steam" else None,
            )
            db_session.add(rel)
            db_session.flush()
            entry = models.UserLibraryEntry(user_id=user.id, release_id=rel.id)
            db_session.add(entry)
            db_session.flush()
            rows.append(entry)
        cand = models.SyncMatchCandidate(
            manual_entry_id=rows[0].id, platform_source="steam", external_id=ext, synced_title=title, match_score=0.95, status=status
        )
        db_session.add(cand)
        db_session.flush()
        return cand

    gone = _pair("Sword of Asumi", "1", "dismissed")
    live = _pair("Hades", "2", "pending")
    db_session.commit()

    body = client.get("/tools/match-review?tab=dismissed").text
    listing = body[body.index('id="candidate-list"') : body.index('id="candidate-stack"')]
    assert 'id="match-tab-count-dismissed">1<' in body and 'id="match-tab-count-high">1<' in body
    assert "Sword of Asumi" in listing and "Hades" not in listing
    assert f'hx-post="/tools/match-review/{gone.id}/clear"' in listing and "Merge anyway" not in body
    assert "cgt-match-row--skipped" not in body and "cgt-match-card--skipped" not in body, "nothing faded"
    assert "Clear selected" in body and "Scan for matches" in body

    gone_id, live_id = gone.id, live.id
    assert client.post(f"/tools/match-review/{live_id}/clear").status_code == 404, "a pending match is not an answer to forget"
    assert client.post(f"/tools/match-review/{gone_id}/clear").status_code == 204
    db_session.expunge_all()
    assert db_session.get(models.SyncMatchCandidate, gone_id) is None
    assert db_session.get(models.SyncMatchCandidate, live_id) is not None


def test_match_review_cards_and_the_psn_preview(client, db_session):
    """#221: the card is the list row stood up -- hero, result, stats, the two
    inputs, the decision -- and an entry with several candidates is one result
    per candidate in both views, under the card stack's option ids. The
    preview reads a PSN game's PS Store record where Steam's appdetails would
    be (#210), and counts both sides' completions."""
    import datetime

    _signup_and_login(client)
    user = db_session.query(models.User).first()

    def _entry(source, platform, ext, title, *, raw=None, playtime=None):
        game = models.Game(title=title)
        db_session.add(game)
        db_session.flush()
        rel = models.GameRelease(game_id=game.id, platform=platform, source=source, external_id=ext, raw_data=raw)
        db_session.add(rel)
        db_session.flush()
        entry = models.UserLibraryEntry(user_id=user.id, release_id=rel.id, playtime_minutes=playtime)
        db_session.add(entry)
        db_session.flush()
        return entry

    def _match(manual, source, ext, title, score):
        cand = models.SyncMatchCandidate(
            manual_entry_id=manual.id, platform_source=source, external_id=ext, synced_title=title, match_score=score
        )
        db_session.add(cand)
        db_session.flush()
        return cand

    store = {
        "publisher": "Konami",
        "genres": ["Action"],
        "description": "Two classics in one.",
        "release_date": "2018-10-26T00:00:00Z",
    }
    mine = _entry("manual", "PS4", None, "Castlevania Requiem")
    db_session.add(models.Completion(user_id=user.id, library_entry_id=mine.id, completed_at=datetime.date(2019, 11, 3), playthroughs="1"))
    psn = _entry("psn", "PS4", "CUSA1", "Castlevania Requiem", raw={"productId": "UP0101-CUSA1_00-CVREQUIEM", "store": store}, playtime=90)
    db_session.add(models.Completion(user_id=user.id, library_entry_id=psn.id, completed_at=datetime.date(2021, 2, 1), playthroughs="1"))
    single = _match(mine, "psn", "CUSA1", "Castlevania Requiem", 1.0)

    tsushima = _entry("manual", "PS4", None, "Ghost of Tsushima")
    _entry("psn", "PS5", "PPSA1", "Ghost of Tsushima", playtime=600)
    _entry("steam", "Steam", "2215430", "Ghost of Tsushima DIRECTOR'S CUT", playtime=478)
    a = _match(tsushima, "psn", "PPSA1", "Ghost of Tsushima", 0.95)
    b = _match(tsushima, "steam", "2215430", "Ghost of Tsushima DIRECTOR'S CUT", 0.9)
    db_session.commit()

    body = client.get("/tools/match-review").text
    stack = body[body.index('id="candidate-stack"') :]
    card = stack[stack.index(f'id="candidate-{single.id}"') :]
    card = card[: card.index("cgt-match-card__actions") + 1500]
    assert "cgt-result-card__hero" in card and ">High<" in card
    assert 'cgt-result-stat--hours">1.5 hrs<' in card and 'cgt-result-stat--completions">2 completions<' in card
    assert "Not a match" in stack and ">Dismiss<" not in stack
    assert "Ghost of Tsushima" not in stack, "an entry with several candidates is the Several matches tab's"

    # Several candidates: one result each, in both views, with the ids each
    # view's script looks for. The list rows can be bulk-ticked -- one per
    # entry, which the page's script enforces.
    several = client.get("/tools/match-review?tab=several").text
    assert 'id="match-tab-count-several">1<' in several
    listing = several[several.index('id="candidate-list"') : several.index('id="candidate-stack"')]
    stack = several[several.index('id="candidate-stack"') :]
    assert f'id="list-row-{a.id}"' in listing and f'id="list-row-{b.id}"' in listing
    assert f'id="option-{a.id}"' in stack and f'id="option-{b.id}"' in stack
    assert f'data-id="{a.id}"' in listing and f'data-id="{a.id}"' not in stack

    # The preview is the real library detail pane for the merged entry, not a
    # copy of it: the pane's own completion records and DLC list, with links
    # that stay in match review's pane and match review's decision in the
    # footer.
    dlc = models.Game(title="Castlevania Requiem Theme", is_dlc=True, parent_id=psn.release.game.id)
    db_session.add(dlc)
    db_session.flush()
    dlc_rel = models.GameRelease(game_id=dlc.id, platform="PS4", source="psn", external_id="CUSA1-DLC")
    db_session.add(dlc_rel)
    db_session.flush()
    db_session.add(models.UserLibraryEntry(user_id=user.id, release_id=dlc_rel.id))
    db_session.commit()

    preview = client.get(f"/tools/match-review/{single.id}/preview").text
    assert "Konami" in preview and "Action" in preview and "Two classics in one." in preview
    assert "Oct 26, 2018" in preview
    assert "store.playstation.com/en-us/product/UP0101-CUSA1_00-CVREQUIEM" in preview
    assert "(2)" in preview and "cgt-completion-record" in preview, "both sides' completions, as the pane lists them"
    assert "Castlevania Requiem Theme" in preview and 'hx-target="#match-review-detail-content"' in preview
    assert 'hx-target="#library-detail-content"' not in preview
    assert "as it will be after Confirm" in preview
    assert f"/tools/match-review/{single.id}/merge" in preview and f"/tools/match-review/{single.id}/skip" in preview
    assert "/tools/import/" not in preview and ">\n      Dismiss" not in preview


def test_home_rows_share_one_hover_treatment():
    """Home had three: a mauve tint on the list rows, an underline with no
    background on the Needs-attention rows, and a flat surface fill on the
    linked stats. Same page, same gesture, three answers."""
    css = open("frontend/static/css/theme.css").read()
    tint = "color-mix(in srgb, var(--ctp-mauve) 10%, transparent)"
    for selector in (".cgt-detail-list-row:hover", "a.cgt-breakdown__row:hover", "a.cgt-tool-stat--link:hover"):
        block = css[css.index(selector) :][:200]
        assert tint in block, selector
    # The underline-only treatment is gone.
    assert "text-decoration: underline;" not in css[css.index(".cgt-breakdown__row {") :][:600]


def test_vendored_assets_do_not_request_missing_source_maps(client):
    """We don't ship the .map files, so every page load requested two that don't
    exist and logged 404s. Console noise buries real errors, and the desktop
    shell's devtools is where anything actually gets diagnosed."""
    for asset in ("vendor/bootstrap.bundle.min.js", "vendor/bootstrap.min.css", "vendor/htmx.min.js"):
        r = client.get(f"/static/{asset}")
        assert r.status_code == 200, asset
        assert "sourceMappingURL" not in r.text, f"{asset} would request a .map we don't ship"


def test_missing_artwork_count_survives_a_null_release_id(client, db_session):
    """NOT IN against a subquery containing NULL is never true, so one
    GameArtwork row with a NULL release_id silently made "missing artwork"
    return nothing at all — the Tools card read 0 missing while hundreds were.
    cover_h happened to have no such rows, so the horizontal view worked and hid
    it."""
    from backend.pages_common import _build_lib_query

    token = _signup_and_login(client)
    user = db_session.query(models.User).filter_by(api_token=token).first()
    entry = _make_named_entry(db_session, user.id, "Artless")
    db_session.commit()

    before = _build_lib_query(db_session, user, "", "", "default", "name", False, True, "grid_v")[0].count()
    assert before >= 1, "the entry has no cover, so it must count as missing"

    # A game-level artwork row with no release attached — exactly what poisoned it.
    db_session.add(models.GameArtwork(release_id=None, artwork_type="cover_v", source="sgdb", url="https://x/y.png", is_valid=True))
    db_session.commit()

    after = _build_lib_query(db_session, user, "", "", "default", "name", False, True, "grid_v")[0].count()
    assert after == before, "a NULL release_id must not zero the whole count"
    assert entry is not None


def _theme_css():
    return open("frontend/static/css/theme.css").read()


def _palette_block(css, selector):
    i = css.index(selector)
    j = css.index("{", i)
    depth = 0
    for k in range(j, len(css)):
        if css[k] == "{":
            depth += 1
        elif css[k] == "}":
            depth -= 1
            if depth == 0:
                return css[j:k]
    raise AssertionError(f"unterminated block for {selector}")


def test_stat_values_are_not_mixed_toward_ink():
    """Light mode used to render every stat number as
    color-mix(accent 65%, --ctp-text). That stripped ~42% of each accent's
    saturation, unevenly (teal -29%, pink -55%), so the triplets chosen for
    colorblind separation stopped separating — the light theme read as
    arbitrary. The hairline stroke solves legibility instead, leaving hue
    intact. This is the exact regression to prevent."""
    css = _theme_css()
    for accent in ("teal", "peach", "lavender", "yellow", "green", "blue", "pink", "maroon", "flamingo"):
        needle = f"color-mix(in srgb, var(--ctp-{accent})"
        for hit in range(css.count(needle)):
            idx = -1
            for _ in range(hit + 1):
                idx = css.index(needle, idx + 1)
            line_start = css.rfind("\n", 0, idx) + 1
            line = css[line_start : css.index("\n", idx)]
            assert "--ctp-text" not in line, f"accent mixed toward ink again: {line.strip()[:100]}"


def test_every_palette_declares_the_stat_stroke():
    """The outline is what makes pale accents legible. A palette that forgets
    --cgt-stat-stroke renders it as an invalid value — no stroke, no error."""
    css = _theme_css()
    for selector in ('html[data-bs-theme="dark"] {', 'html[data-bs-theme="light"] {', 'html[data-palette="latte"] {'):
        assert "--cgt-stat-stroke:" in _palette_block(css, selector), selector


def test_latte_overrides_come_after_the_default_light_palette():
    """html[data-bs-theme="light"] and html[data-palette="latte"] have equal
    specificity, so source order alone decides. Move the Latte block above the
    Nord one and Latte silently renders as Nord."""
    css = _theme_css()
    assert css.index('html[data-palette="latte"] {') > css.index('html[data-bs-theme="light"] {')


def test_button_shade_tokens_exist_in_every_palette():
    """--cgt-btn-* used to be declared only in the light palettes, so any use
    that wasn't light-scoped resolved to nothing under Mocha — an invisible
    element, not a build error. The old guard enforced that by demanding every
    USE be light-scoped, which blocked deriving anything from them.

    Dark now declares them too (#180), so the invariant is the stronger one:
    every token consumed anywhere exists in all three palettes. That is what
    makes it safe for a progress fill to take the button's own hue."""
    import re

    css = _theme_css()
    used = set(re.findall(r"var\((--cgt-btn-[a-z-]+)\)", css))
    assert used, "no button tokens consumed — did they get renamed?"

    def block_at(start: int) -> str:
        return css[start : css.index("\n}", start)]

    dark = block_at(css.index('html[data-bs-theme="dark"] {'))
    light = block_at(css.index('html[data-bs-theme="light"] {'))
    latte = block_at(css.index('html[data-palette="latte"] {'))
    # The tinted-button fills (#207) are built once from each palette's own
    # strengths, in a bare `html {` block that applies under every palette.
    shared = block_at(css.index("\nhtml {") + 1)
    # What each palette actually sees: Latte is also data-bs-theme="light", so
    # it inherits whatever the Nord block declares and it doesn't override.
    sees = {"dark": dark + shared, "light": light + shared, "latte": latte + light + shared}
    for token in sorted(used):
        for palette, scope in sees.items():
            assert f"{token}:" in scope, f"{token} is consumed but undefined in {palette} — invisible there only"


def test_boot_script_migrates_pre_nord_theme_settings():
    """Existing installs have 'light'/'dark' in localStorage. Without migration
    the picker opens blank and the stored preference is silently ignored."""
    for name in ("base.html", "login.html", "signup.html"):
        html = open(f"frontend/templates/{name}").read()
        assert "localStorage.getItem('theme')" in html, name
        assert "p==='light'" in html and "'nord'" in html, f"{name} drops old light setting"
        assert "p==='dark'" in html and "'mocha'" in html, f"{name} drops old dark setting"
        # data-bs-theme must stay a value Bootstrap understands.
        assert "d.dataset.bsTheme=(p==='mocha'?'dark':'light')" in html, name


def test_month_strip_grows_to_fill_the_card():
    """Home forces every card to the tallest sibling's height. A fixed track
    height is only ever right for one such height — it left dead space under
    the strip, which is what the extra stats were originally added to hide."""
    css = open("frontend/static/css/theme.css").read()
    import re

    track = css[css.index(".cgt-month-bars__track {") :][:220]
    assert "flex: 1 1 auto;" in track, "track must absorb the card's slack"
    assert "min-height: 88px;" in track, "keep 88px as the floor"
    # A bare `height:` (not min-/max-) pins the track and brings the dead space back.
    assert not re.search(r"(?<![-\w])height:\s*\d", track), "a fixed height reintroduces the dead space"


def test_tools_cards_lead_with_a_primary_action(client, db_session):
    """Every tool card's first action is the primary one. Artwork's had
    regressed to btn-surface twice, so the card read as having no main action
    while its neighbours all did."""
    _signup_and_login(client)
    body = client.get("/tools").text
    assert '<a href="/integrations/steamgriddb" class="btn btn-primary btn-sm">' in body
    # Not asserting a global count: some cards legitimately have no primary
    # until they're connected. This is the one that keeps slipping.


def test_tools_cards_do_not_badge_a_count_they_already_show():
    """The pill on a card title repeated the headline stat directly beneath it
    — 578 above "578 imports to review". Checked against the template rather
    than a rendered page: the badges sit behind {% if count %}, so a fixture
    that fails to produce a count would make a rendered assertion pass while
    proving nothing.

    The nav badge in base.html is a different case and stays — it's the only
    place that count appears when you're not on the page."""
    import re

    tools = open("frontend/templates/tools.html").read()
    for m in re.finditer(r'<div class="cgt-tool-card__title">(.*?)</div>', tools, re.S):
        assert "cgt-pending-badge" not in m.group(1), f"count badge back on: {m.group(1)[:60]!r}"

    base = open("frontend/templates/base.html").read()
    assert "cgt-pending-badge" in base, "the nav badge should not have been removed"


def test_card_body_text_has_one_declared_size():
    """Blurbs, the account identity block and the breakdown rows each used to
    opt into Bootstrap's .small on their own, so they matched by coincidence
    rather than by rule and any one could drift. One class owns the size now."""
    import re

    css = open("frontend/static/css/theme.css").read()
    block = css[css.index(".cgt-tool-card__body {") :][:200]
    assert "font-size:" in block, "the body class must declare the size itself"
    # rem, not em: a body element nested inside another would compound.
    assert re.search(r"font-size:\s*[0-9.]+rem", block), "use rem so it cannot compound"

    for name in ("tools.html", "home.html"):
        html = open(f"frontend/templates/{name}").read()
        assert 'class="small' not in html, f"{name} still opts into Bootstrap .small for card text"


def test_psn_card_drops_its_blurb_once_connected(client, db_session):
    """The Steam card replaces its copy with the identity block and stats once
    connected. PSN kept showing "fetch your PlayStation library" to someone who
    already had — instructions for a job already done, and the reason the two
    sync cards didn't read as the same component."""
    from backend import models

    token = _signup_and_login(client)
    user = db_session.query(models.User).filter_by(api_token=token).first()

    body = client.get("/tools").text
    assert "Capture your PlayStation sign-in" in body, "disconnected state keeps its copy"

    user.psn_npsso = "npsso-token"
    user.psn_online_id = "tester"
    db_session.commit()

    body = client.get("/tools").text
    assert "Fetch your PlayStation library" not in body
    assert "Capture your PlayStation sign-in" not in body
    assert "tester" in body, "identity block replaces the copy"


def test_theme_css_has_no_stray_comment_markers():
    """A script that rewrote theme.css split on a comment header and rejoined
    without it, leaving a dangling `*/`. CSS recovers from that by discarding
    the *next whole rule* — which silently deleted `.btn-primary`, so every
    primary button fell back to Bootstrap's blue. No error anywhere: not in the
    build, not in the console, not in the tests. Only the pixels."""
    css = open("frontend/static/css/theme.css").read()
    i = 0
    in_comment = False
    while i < len(css) - 1:
        two = css[i : i + 2]
        if not in_comment and two == "/*":
            in_comment, i = True, i + 2
            continue
        if not in_comment and two == "*/":
            line = css[:i].count("\n") + 1
            raise AssertionError(f"stray `*/` at line {line} — the opening `/*` was lost")
        if in_comment and two == "*/":
            in_comment, i = False, i + 2
            continue
        i += 1
    assert not in_comment, "unterminated comment — everything after it is dead"


def test_theme_css_selectors_are_parseable():
    """The same failure with the opener intact but the closer lost would leave
    comment prose sitting where a selector belongs. Any top-level selector
    containing box-drawing characters is comment text the parser is about to
    eat a rule over."""
    import re

    css = open("frontend/static/css/theme.css").read()
    stripped = re.sub(r"/\*.*?\*/", "", css, flags=re.S)
    depth = 0
    chunk = ""
    for ch in stripped:
        if ch == "{":
            if depth == 0:
                sel = chunk.strip()
                assert not re.search(r"[─━—│]", sel), f"comment text leaked into a selector: {sel[:70]!r}"
                assert sel, "empty selector"
            depth += 1
            chunk = ""
        elif ch == "}":
            depth -= 1
            chunk = ""
        elif depth == 0:
            chunk += ch


def test_key_rules_survive_comment_stripping():
    """The regression this exists for: `.btn-primary` vanished from the cascade
    while still being present in the file, so a plain text search found it and
    proved nothing. These read the CSS with comments removed — the way a parser
    sees it — so a rule swallowed by an unclosed comment reads as missing.

    A lost closing `*/` is invisible to marker balance (the next comment's
    closer picks it up) and invisible to selector checks (the swallowed region
    just becomes comment). Only "is the rule still there afterwards" catches
    it."""
    import re

    css = re.sub(r"/\*.*?\*/", "", open("frontend/static/css/theme.css").read(), flags=re.S)
    for selector, needle in (
        (".btn-primary {", "var(--cgt-btn-primary-fill)"),
        (".btn-danger {", "var(--cgt-btn-danger-fill)"),
        ("\nhtml {", "var(--ctp-mauve)"),
        (".cgt-tool-card {", "var(--ctp-mantle)"),
        (".cgt-tool-card__body {", "font-size:"),
    ):
        assert selector in css, f"{selector} is not in the parsed stylesheet"
        i = css.index(selector)
        assert needle in css[i : css.index("}", i)], f"{selector} lost {needle}"


def test_sync_cards_report_last_synced_the_same_way(client, db_session):
    """Steam's identity block showed when it last synced; PSN's said
    "PlayStation Network", which restated the card title. Two cards meant to be
    the same component, telling you different amounts."""
    import datetime

    from backend import models

    token = _signup_and_login(client)
    user = db_session.query(models.User).filter_by(api_token=token).first()
    user.psn_npsso, user.psn_online_id = "npsso-token", "tester"
    user.steam_id64, user.steam_persona_name = "76561198000000000", "tester"
    db_session.commit()

    body = client.get("/tools").text
    assert "PlayStation Network</div>" not in body
    assert body.count("Never synced") == 2, "both cards say it the same way when never synced"

    synced = datetime.datetime(2026, 8, 2, 16, 49, tzinfo=datetime.UTC)
    user.psn_last_synced_at = synced
    user.steam_last_synced_at = synced
    db_session.commit()

    body = client.get("/tools").text
    assert body.count("Last synced") == 2
    # Both carry the local-time hook the JS converts, not a bare UTC string.
    # SQLite drops the tzinfo, so match the timestamp rather than the offset.
    assert body.count('class="local-time" data-utc="2026-08-02T16:49:00') == 2
    assert body.count("2026-08-02 16:49 UTC") == 2


def test_borderless_state_lives_outside_the_swapped_region():
    """The borderless class used to sit on .cgt-library-grid, which is inside
    the HTMX-swapped content region. Every search, filter, sort and page wiped
    it while the checkbox — outside that region — stayed checked, so the toggle
    read as on while being off and only took effect on a second click.

    Gap and size never had this because they were always documentElement CSS
    vars. Borderless now matches. Both grid pages, both orientations."""
    css = open("frontend/static/css/theme.css").read()
    assert "html.cgt-grid-borderless .cgt-library-card" in css
    assert ".cgt-library-grid--borderless" not in css, "container-scoped rule is the bug"

    for name in ("library.html", "completions.html"):
        js = open(f"frontend/templates/{name}").read()
        assert "documentElement.classList.toggle('cgt-grid-borderless'" in js, name
        assert "cgt-library-grid--borderless" not in js, f"{name} still targets the grid"
        # Applied unconditionally, so an off state actually clears.
        assert "applyBorderless(savedBorderless);" in js, f"{name} only applies the on state"


def test_borderless_needs_no_reapply_after_a_swap():
    """The afterSwap re-apply existed only to undo the wipe. Leaving it behind
    would hide a regression if the class ever moved back onto the grid."""
    js = open("frontend/templates/library.html").read()
    i = js.index("htmx:afterSwap")
    block = js[i : js.index("});", i)]
    assert "applyBorderless" not in block, "nothing wipes it now; the re-apply is dead code"


def _make_synced_entry(db, user_id, title, platform="Steam", source="steam", collection=None):
    g = models.Game(title=title, display_name=title)
    db.add(g)
    db.flush()
    rel = models.GameRelease(game_id=g.id, source=source, platform=platform, external_id=f"ext-{g.id}")
    db.add(rel)
    db.flush()
    e = models.UserLibraryEntry(
        user_id=user_id, release_id=rel.id, import_source=f"{source}_import", collections=[collection] if collection else []
    )
    db.add(e)
    db.flush()
    return e


def test_collection_member_does_not_match_the_standalone_release(client, db_session):
    """Real case: a manual entry for "Devil May Cry 3: Dante's Awakening -
    Special Edition" was created as a member of "Devil May Cry HD Collection".
    The owner also has the standalone Steam "Devil May Cry 3: Special Edition".
    The scanner offered to merge them — but they are different copies, and
    merging destroys the distinction the manual entry exists to record.

    The veto is one-directional: collection-member manual vs a synced game outside it.
    A synced game in the SAME collection still matches normally.
    """
    from backend import match_review, models

    token = _signup_and_login(client)
    user = db_session.query(models.User).filter_by(api_token=token).first()

    collection = _make_synced_entry(db_session, user.id, "Devil May Cry HD Collection")
    collection.release.game.is_collection = True
    db_session.flush()

    manual = _make_named_entry(db_session, user.id, "Devil May Cry 3: Special Edition")
    manual.collections = [collection]
    _make_synced_entry(db_session, user.id, "Devil May Cry 3: Special Edition")
    db_session.commit()

    match_review.scan_for_matches(db_session, user)
    db_session.commit()
    pending = db_session.query(models.SyncMatchCandidate).filter_by(manual_entry_id=manual.id).all()
    assert pending == [], f"collection member matched a standalone release: {[(c.external_id) for c in pending]}"


def test_collection_member_still_matches_within_its_own_collection(client, db_session):
    """The veto must not blind the scanner entirely — a synced game under the
    same collection parent is a legitimate match and has to survive."""
    from backend import match_review, models

    token = _signup_and_login(client)
    user = db_session.query(models.User).filter_by(api_token=token).first()

    collection = _make_synced_entry(db_session, user.id, "Some HD Collection")
    collection.release.game.is_collection = True
    db_session.flush()

    manual = _make_named_entry(db_session, user.id, "Bundled Game Special Edition")
    manual.collections = [collection]
    _make_synced_entry(db_session, user.id, "Bundled Game Special Edition", collection=collection)
    db_session.commit()

    match_review.scan_for_matches(db_session, user)
    db_session.commit()
    pending = db_session.query(models.SyncMatchCandidate).filter_by(manual_entry_id=manual.id).all()
    assert len(pending) == 1, "same-parent match should still be offered"


def test_remembered_filters_need_the_opt_in_cookie(client, db_session):
    """Nothing is remembered unless the box is ticked. Without the opt-in
    cookie the value cookies must be ignored entirely, or every user gets
    sticky filters they never asked for."""
    token = _signup_and_login(client)
    user = db_session.query(models.User).filter_by(api_token=token).first()
    # The platform <select> only lists platforms the user owns, so the filter
    # has to actually exist in the library for the option to render at all.
    _make_named_entry(db_session, user.id, "A PS3 Game", platform="PS3")
    db_session.commit()

    client.cookies.set("cgt-library-platform", "PS3")
    body = client.get("/library").text
    assert 'value="PS3" selected' not in body

    client.cookies.set("cgt-library-remember", "1")
    body = client.get("/library").text
    assert 'value="PS3" selected' in body, "opt-in cookie should bind the stored platform"


def test_an_explicit_filter_always_beats_the_remembered_one(client, db_session):
    """A query param is the user changing a filter right now. A stored value
    must never override it."""
    token = _signup_and_login(client)
    user = db_session.query(models.User).filter_by(api_token=token).first()
    _make_named_entry(db_session, user.id, "A PS3 Game", platform="PS3")
    _make_named_entry(db_session, user.id, "A Steam Game", platform="Steam")
    db_session.commit()

    client.cookies.set("cgt-library-remember", "1")
    client.cookies.set("cgt-library-platform", "PS3")
    body = client.get("/library?platform=Steam").text
    assert 'value="Steam" selected' in body
    assert 'value="PS3" selected' not in body


def test_remembered_booleans_round_trip(client, db_session):
    """show_hidden / missing_art are bools, stored as 1/absent — a naive
    string read would make "" truthy and pin the filter on forever."""
    _signup_and_login(client)
    client.cookies.set("cgt-library-remember", "1")
    # "0" is the trap: as a raw string it is TRUTHY, so a naive read pins the
    # filter on and there is no way to turn it back off. "" happens to be falsy
    # either way, which is why it proves nothing on its own.
    client.cookies.set("cgt-library-show_hidden", "0")
    body = client.get("/library").text
    seg = body[body.index('id="lib-show-hidden"') : body.index('id="lib-show-hidden"') + 200]
    assert "checked" not in seg, 'a stored "0" must read as False, not as a truthy string'

    client.cookies.set("cgt-library-show_hidden", "1")
    body = client.get("/library").text
    assert "checked" in body[body.index('id="lib-show-hidden"') : body.index('id="lib-show-hidden"') + 200]


def test_filter_memory_uses_cookies_not_localstorage():
    """PR #123 settled this: the server can't read localStorage, so filters
    stored there render unfiltered and get re-applied by JS — a visible flash
    plus a wasted round-trip. Grid size/gap/borderless may use localStorage
    because they're pure CSS and never change what the server renders."""
    for name, prefix in (("library.html", "library"), ("completions.html", "completions")):
        js = open(f"frontend/templates/{name}").read()
        start = js.index("Remember filters (#189)")
        block = js[start : js.index("</script>", start)]
        # Look for real usage, not the comment that explains why it's absent.
        assert "localStorage." not in block, f"{name} filter memory must not use localStorage"
        assert "cgt-' + PREFIX + '-" in block and f"'{prefix}'" in block


def test_every_long_list_page_keeps_its_actions_reachable():
    """PSN review was the only long-list page whose bulk Confirm/Dismiss sat in
    a static div above the table. With 61 rows to decide you tick some, scroll
    down for more, and the buttons are off screen above you — and there was no
    back-to-top either, because that lives in the sticky bar on every other
    page. Same component, same behaviour, everywhere."""
    for name in ("library.html", "import_review.html", "completions.html", "psn_review.html"):
        html = open(f"frontend/templates/{name}").read()
        assert "cgt-sticky-actions" in html, f"{name} has no sticky action bar"

    psn = open("frontend/templates/psn_review.html").read()
    bar = psn.index('class="cgt-sticky-actions"')
    assert psn.index('id="psn-bulk-bar"') > bar, "bulk bar must live inside the sticky footer"
    assert 'id="psn-back-to-top"' in psn
    assert "window.scrollTo({top:0,behavior:'smooth'})" in psn


def test_filter_memory_is_opt_in_on_every_filtered_page():
    """Four filtered pages, one contract. Library and Completions had no memory,
    Import review remembered unconditionally with no way off, PSN review had
    none — three behaviours across four pages that all look the same."""
    pages = {
        "library.html": "lib-remember-filters",
        "completions.html": "comp-remember-filters",
        "import_review.html": "import-remember-filters",
        "psn_review.html": "psn-remember-filters",
    }
    for name, box_id in pages.items():
        html = open(f"frontend/templates/{name}").read()
        assert f'id="{box_id}"' in html, f"{name} has no Remember filters toggle"
        assert "Remember filters" in html, name


def test_import_review_no_longer_remembers_unconditionally(client, db_session):
    """It used to bind filter cookies into the render whether or not the user
    asked. Without the opt-in cookie the stored value must be ignored."""
    from backend import models

    token = _signup_and_login(client)
    user = db_session.query(models.User).filter_by(api_token=token).first()
    steam = models.Platform(name="Steam", display_name="Steam")
    switch = models.Platform(name="Switch", display_name="Nintendo Switch")
    db_session.add_all([steam, switch])
    db_session.flush()
    _make_import_candidate(db_session, user.id, "Steam Game", steam)
    _make_import_candidate(db_session, user.id, "Switch Game", switch)
    db_session.commit()

    client.cookies.set("cgt-import-create_new-platform", f"pid%3A{steam.id}")
    body = client.get("/tools/import/review?tab=create_new").text
    assert "Switch Game" in body, "stored filter applied without the opt-in"

    client.cookies.set("cgt-import-create_new-platform", f"pid%3A{steam.id}")
    client.cookies.set("cgt-import-remember", "1")
    body = client.get("/tools/import/review?tab=create_new").text
    assert "Switch Game" not in body, "opt-in should bind the stored filter"


def test_each_import_tab_holds_its_own_filters_while_on_the_page(client, db_session):
    """Going to another tab and back keeps a tab's sort and platform with the box
    unticked. The box decides whether they outlive the page: unticked, a fresh
    load shows the defaults and the next tab switch doesn't revive them."""
    from backend import models

    token = _signup_and_login(client)
    user = db_session.query(models.User).filter_by(api_token=token).first()
    steam = models.Platform(name="Steam", display_name="Steam")
    switch = models.Platform(name="Switch", display_name="Nintendo Switch")
    db_session.add_all([steam, switch])
    db_session.flush()
    _make_import_candidate(db_session, user.id, "Steam Game", steam)
    _make_import_candidate(db_session, user.id, "Switch Game", switch)
    db_session.commit()

    newest = 'value="date_desc" selected'
    switch_url = "/tools/import/review?tab={}&refresh_filters=1"
    for name, value in (("sort", "date_desc"), ("platform", f"pid%3A{steam.id}")):
        client.cookies.set(f"cgt-import-create_new-{name}", value)

    back = client.get(switch_url.format("create_new"), headers=_HX).text
    assert newest in back, "the tab lost its sort"
    assert "Switch Game" not in back, "the tab lost its platform"

    other = client.get(switch_url.format("needs_review"), headers=_HX).text
    assert newest not in other, "one tab's sort leaked onto another"

    # The server's delete is read off the response: a cookie set by hand here has
    # no domain, so the test client's jar keeps it where a browser would not.
    page = client.get("/tools/import/review?tab=create_new")
    assert newest not in page.text, "a fresh load must not bind an unremembered sort"
    deletes = [c for c in page.headers.get_list("set-cookie") if "max-age=0" in c.lower()]
    for name in ("sort", "platform"):
        assert any(c.startswith(f"cgt-import-create_new-{name}=") for c in deletes), f"{name} outlived the page"
        client.cookies.delete(f"cgt-import-create_new-{name}")

    fresh = client.get(switch_url.format("create_new"), headers=_HX).text
    assert newest not in fresh
    assert "Switch Game" in fresh

    client.cookies.set("cgt-import-create_new-sort", "date_desc")
    client.cookies.set("cgt-import-remember", "1")
    page = client.get("/tools/import/review?tab=create_new")
    assert newest in page.text
    kept = [c for c in page.headers.get_list("set-cookie") if c.startswith("cgt-import-create_new-")]
    assert not kept, "a remembered sort must survive a fresh load"


def test_psn_review_filters_are_remembered_when_opted_in(client, db_session):
    """PSN review had no filter memory at all — the fourth page, and the one
    the #189 issue text missed."""
    token = _signup_and_login(client)
    user = db_session.query(models.User).filter_by(api_token=token).first()
    user.psn_npsso, user.psn_online_id = "npsso", "tester"
    db_session.commit()

    body = client.get("/tools/psn-review").text
    assert 'id="psn-remember-filters"' in body

    client.cookies.set("cgt-psn-review-cross_play-sort", "progress")
    client.cookies.set("cgt-psn-review-remember", "1")
    r = client.get("/tools/psn-review")
    assert r.status_code == 200
    assert 'value="progress" selected' in r.text


def test_each_psn_review_tab_holds_its_own_filters_while_on_the_page(client, db_session):
    """Switching tabs used to reset platform and sort, and with one stored value
    for every tab even Remember filters couldn't give a tab its own back. Now
    each tab holds its own while on the page; the box decides whether they
    outlive it. Platform shows only on cross-play, the one queue it filters."""
    import re

    token = _signup_and_login(client)
    user = db_session.query(models.User).filter_by(api_token=token).first()
    user.psn_npsso, user.psn_online_id = "npsso", "tester"
    db_session.commit()

    hx = {"HX-Request": "true"}
    progress = 'value="progress" selected'

    def platform_select(html):
        return re.search(r'<select[^>]*id="psn-platform"[^>]*>', html).group(0)

    client.cookies.set("cgt-psn-review-cross_play-sort", "progress")

    played = client.get("/tools/psn-review?kind=played_only", headers=hx).text
    assert 'value="name" selected' in played, "cross-play's sort leaked onto played-only"
    assert "hidden" not in platform_select(played), "every tab filters by platform (#227)"
    assert "hx-swap-oob" in platform_select(played), "platform select not repainted on a tab switch"

    back = client.get("/tools/psn-review?kind=cross_play", headers=hx).text
    assert progress in back, "the tab lost its sort"
    assert "hidden" not in platform_select(back)

    # The server's delete is read off the response: a cookie set by hand here
    # has no domain, so the test client's jar keeps it where a browser would not.
    page = client.get("/tools/psn-review?kind=cross_play")
    assert progress not in page.text, "a fresh load must not bind an unremembered sort"
    deletes = [c for c in page.headers.get_list("set-cookie") if "max-age=0" in c.lower()]
    assert any(c.startswith("cgt-psn-review-cross_play-sort=") for c in deletes), "sort outlived the page"
    client.cookies.delete("cgt-psn-review-cross_play-sort")
    assert progress not in client.get("/tools/psn-review?kind=cross_play", headers=hx).text

    client.cookies.set("cgt-psn-review-cross_play-sort", "progress")
    client.cookies.set("cgt-psn-review-remember", "1")
    page = client.get("/tools/psn-review?kind=cross_play")
    assert progress in page.text
    kept = [c for c in page.headers.get_list("set-cookie") if c.startswith("cgt-psn-review-cross_play-")]
    assert not kept, "a remembered sort must survive a fresh load"


def test_external_link_interceptor_binds_unconditionally():
    """It used to bail at parse time if window.__TAURI__ was missing. app.js is
    deferred and the app loads from a REMOTE origin (127.0.0.1:8000), so Tauri
    injects its API asynchronously — lose that race and the listener never
    binds, killing every external link for the life of the page. Silently, since
    target="_blank" does nothing in WKWebView either.

    The check has to happen at CLICK time, not at load."""
    js = open("frontend/static/js/app.js").read()
    start = js.index("WKWebView has no popup handler")
    block = js[start : js.index("})();", start)]
    assert "if (!window.__TAURI__) return;" not in block, "early return at parse time kills the listener"
    assert "addEventListener('click'" in block
    # The guard lives inside the handler.
    handler = block[block.index("addEventListener('click'") :]
    assert "__TAURI__" in handler, "the Tauri check must be inside the click handler"


# ── Import mapping wizard (#197) ────────────────────────────────────────────
_WIZARD_CSV = (
    ",Game,Platform,Notes,Date,Playthroughs,Collection\n"
    "1,Disc Room,Steam,,1/1/2026,1,\n"
    "2,Terminator 2D: NO FATE,Steam,100%,1/1/2026,2+,\n"
    "3,Contra: Hard Corps,Steam,,1/3/2026,4,Contra Anniversary Collection\n"
    "4,,,,,,\n"
)


def _upload_wizard_csv(client, name="Completed Games - 2026.csv", body=None):
    return client.post(
        "/tools/import/upload",
        files={"file": (name, (body or _WIZARD_CSV).encode(), "text/csv")},
    )


def test_uploading_shows_what_was_found_and_imports_nothing(client, db_session):
    """Upload used to import straight away, guessing in silence: a sheet whose
    header it did not recognise was skipped whole, and a column named
    "Completed" rather than "Date" dropped every date without a word.

    It shows its work now and waits for confirmation (#197)."""
    _signup_and_login(client)
    db_session.add(models.Platform(name="Steam", display_name="Steam"))
    db_session.commit()

    html = _upload_wizard_csv(client).text

    # The header it found, and every column with the field it will be read as.
    assert "Completed Games - 2026" in html
    for label in ("Game", "Platform", "Notes", "Date", "Playthroughs", "Collection"):
        assert label in html, f"column {label} not shown"

    # Sample rows, rendered the way they would actually land -- this is the
    # whole point: "2+" silently becoming 2 is visible before it happens.
    assert "Disc Room" in html
    assert "Terminator 2D: NO FATE" in html
    # "2+" is stored as 2. That is flagged on the value and explained once
    # under the table, rather than repeated on every row it happens to hit.
    assert "whole number" in html, "the coercion must be explained"

    # The empty pre-numbered row is counted separately rather than vanishing.
    assert "3 rows to import" in html
    assert "1 empty" in html

    # And the table says it is a sample, not the import.
    assert "First 3 of 3 rows" in html

    # And nothing has been written.
    assert db_session.query(models.ImportCandidate).count() == 0


def test_the_mapping_chosen_in_the_wizard_is_what_gets_imported(client, db_session, monkeypatch):
    """The wizard's answers have to reach the parser, or it is decoration."""
    _signup_and_login(client)
    db_session.add(models.Platform(name="Steam", display_name="Steam"))
    db_session.commit()

    import re as _re

    from . import jobs, pages_import

    jobs.clear_all()

    # Captured when the job is built rather than when its task runs, so reading
    # it back afterwards is not a race.
    queued: list[tuple] = []

    def _fake_run(job_id, user_id, file_bytes, filename="", specs=None):
        queued.append((filename, specs))

        async def _finish():
            jobs.mark_done(job_id, "done")

        return _finish()

    monkeypatch.setattr(pages_import, "_run_import_job", _fake_run)

    html = _upload_wizard_csv(client).text
    token = _re.search(r'name="token" value="([^"]+)"', html)[1]

    # Map Title and Date only -- Notes deliberately left on Ignore.
    resp = client.post(
        "/tools/import/process",
        data={
            "token": token,
            "sheet.0.name": "Completed Games - 2026",
            "sheet.0.header": "0",
            "sheet.0.year": "2026",
            "sheet.0.col.1": "game",
            "sheet.0.col.2": "platform",
            "sheet.0.col.4": "date",
            "sheet.0.col.3": "",
        },
    )
    assert resp.status_code == 200
    assert 'id="import-progress"' in resp.text, "the wizard gives way to the progress bar"
    assert 'id="import-wizard"' not in resp.text

    assert queued, "the import was never started"
    filename, specs = queued[0]
    assert filename == "Completed Games - 2026.csv"
    assert specs["Completed Games - 2026"]["cols"] == {"game": 1, "platform": 2, "date": 4}, "Notes must not be mapped"
    assert specs["Completed Games - 2026"]["year"] == 2026


def test_an_import_runs_alone_and_finishes_on_the_review_page(client, db_session):
    """Pressing Import used to land back on the upload form. The progress bar
    takes its place and carries on to the review page when the import is done;
    a failure brings the form back. There is no queue: a second file is refused
    while one runs, and a page not watching the import is never moved."""
    from . import jobs

    jobs.clear_all()
    _signup_and_login(client)
    user = db_session.query(models.User).first()
    db_session.add(models.Platform(name="Steam", display_name="Steam"))
    db_session.commit()

    assert 'name="file"' in client.get("/tools/import").text, "nothing running: the form"
    assert 'id="import-progress"' not in client.get("/tools/import").text

    job = jobs.create(user.id, "import_xlsx", label="Import: sheet.csv")
    jobs.update(job.id, status=jobs.JobStatus.RUNNING)

    page = client.get("/tools/import").text
    assert f"/tools/import/progress?job={job.id}" in page, "back on the page: the running import, not the form"
    assert 'name="file"' not in page
    assert "/tools/import/cancel" in page

    refused = _upload_wizard_csv(client)
    assert "already running" in refused.text and refused.headers["HX-Reswap"] == "none"

    poll = client.get(f"/tools/import/progress?job={job.id}", follow_redirects=False)
    assert "HX-Redirect" not in poll.headers and f"progress?job={job.id}" in poll.text, "still going: keep polling"

    jobs.mark_done(job.id, "Import complete — 0 candidates ready to review.")
    jobs.update(job.id, notified=True)
    done = client.get(f"/tools/import/progress?job={job.id}", follow_redirects=False)
    assert done.headers["HX-Redirect"] == "/tools/import/review"
    assert [j.id for j in jobs.pending_notifications_for(user.id)] == [job.id], "the review page gets the toast"

    failed = jobs.create(user.id, "import_xlsx", label="Import: bad.csv")
    jobs.mark_failed(failed.id, "Import failed: nope")
    back = client.get(f"/tools/import/progress?job={failed.id}", follow_redirects=False)
    assert "HX-Redirect" not in back.headers and 'name="file"' in back.text

    # Lost to a server restart, or someone else's: the form, not a redirect.
    gone = client.get("/tools/import/progress?job=nope", follow_redirects=False)
    assert "HX-Redirect" not in gone.headers and 'name="file"' in gone.text
    theirs = jobs.create(user.id + 1, "import_xlsx", label="Import: theirs.csv")
    jobs.mark_done(theirs.id, "done")
    assert "HX-Redirect" not in client.get(f"/tools/import/progress?job={theirs.id}", follow_redirects=False).headers
    jobs.clear_all()


def test_the_year_is_only_asked_for_when_nothing_can_answer(client, db_session):
    """Full dates know their year, and a year in the sheet or file name is
    simply used -- one blank row (Tokon, 40 rows down) put a whole card on the
    page asking what the filename already said, without saying which row. It is
    asked only when a date needs a year and the name has none; the rows affected
    are named either way, across every row, not just the ones shown."""
    _signup_and_login(client)
    db_session.add(models.Platform(name="Steam", display_name="Steam"))
    db_session.commit()

    full = _upload_wizard_csv(client).text
    assert 'name="sheet.0.year"' not in full, "every date here carries its own year"
    assert "no date" not in full

    rows = "".join(f"{i},Game {i},Steam,1/{i}/2026\n" for i in range(1, 6))
    named = _upload_wizard_csv(client, body=f",Game,Platform,Date\n{rows}6,Marvel Tokon,Steam,\n").text
    assert 'name="sheet.0.year"' not in named, "the file name already answers it"
    assert "1 row has no date, recorded as 2026: Marvel Tokon." in named, "the note finds a row past the preview"

    vague = _upload_wizard_csv(
        client,
        name="Backlog.csv",
        body=",Game,Platform,Date\n1,Some Game,Steam,January\n2,Other Game,Steam,\n3,Odd Game,Steam,Q3 2026\n",
    ).text
    assert 'name="sheet.0.year"' in vague
    assert "1 row has no date, enter a year above or they import undated: Other Game." in vague
    assert "1 row has a month but no year, enter a year above or they import undated: Some Game." in vague
    assert "1 row has a date that can&#39;t be read, so they import undated: Odd Game." in vague

    # A date no year can help never asks for one.
    unreadable = _upload_wizard_csv(client, name="Backlog.csv", body=",Game,Platform,Date\n1,Odd Game,Steam,Q3 2026\n").text
    assert 'name="sheet.0.year"' not in unreadable


def test_the_year_is_answered_sheet_by_sheet_in_a_workbook(client, db_session):
    """A workbook's tabs each have their own answer: the 2006 tab's blank rows
    take 2006 without asking, and only the tab with no year in its name gets a
    field, whose answer reaches that tab's rows alone."""
    from io import BytesIO

    import openpyxl

    from backend import importer

    _signup_and_login(client)
    user = db_session.query(models.User).first()
    db_session.add(models.Platform(name="Steam", display_name="Steam"))
    db_session.commit()

    wb = openpyxl.Workbook()
    old = wb.active
    old.title = "2006"
    for row in (("Game", "Platform", "Date"), *((f"Old Game {i}", "Steam", None) for i in range(5))):
        old.append(row)
    backlog = wb.create_sheet("Backlog")
    for row in (("Game", "Platform", "Date"), ("Later Game", "Steam", "March")):
        backlog.append(row)
    buf = BytesIO()
    wb.save(buf)
    body = buf.getvalue()

    html = client.post(
        "/tools/import/upload",
        files={"file": ("Completed Games.xlsx", body, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
    ).text
    assert 'name="sheet.0.year"' not in html and 'name="sheet.1.year"' in html
    assert "5 rows have no date, recorded as 2006: Old Game 0, Old Game 1, Old Game 2 and 2 more." in html

    cols = {"game": 0, "platform": 1, "date": 2}
    specs = {"2006": {"header_row": 0, "cols": cols, "year": None}, "Backlog": {"header_row": 0, "cols": cols, "year": 2019}}
    result = importer.parse_upload(body, "Completed Games.xlsx", db_session, user.id, specs)
    dates = {g["raw_title"]: g["rows"][0]["completed_at"] for g in result.candidates}
    assert dates["Old Game 3"] == datetime.date(2006, 1, 1)
    assert dates["Later Game"] == datetime.date(2019, 3, 1)


def test_row_order_comes_from_position_not_from_a_numbering_column(db_session):
    """row_number exists only to become Completion.sort_order, which keeps two
    completions in the same month in the order the sheet had them -- the
    fabricated month dates all land on the 1st, so nothing else can order them.

    Reading it out of a "#" column asked the user to map a column whose only job
    was to restate the order the rows were already in, and it did nothing at all
    for a sheet without one. Position answers it for every sheet (#197)."""
    from . import importer

    db_session.add(models.Platform(name="Steam", display_name="Steam"))
    user = models.User(name="Pos", username="pos", api_token="q" * 20)
    db_session.add(user)
    db_session.commit()

    # Numbering that is present, out of order, and full of gaps.
    csv = b",Game,Platform,Date\n7,Gamma,Steam,1/3/2026\n2,Alpha,Steam,1/1/2026\n99,Beta,Steam,1/2/2026\n"
    result = importer.parse_upload(csv, "Odd - 2026.csv", db_session, user.id)
    order = {c["raw_title"]: c["rows"][0]["row_number"] for c in result.candidates}
    assert order == {"Gamma": 1, "Alpha": 2, "Beta": 3}, "position wins over the column's own numbers"

    # A sheet with no numbering column at all still orders.
    plain = b"Game,Platform,Date\nOne,Steam,1/1/2026\nTwo,Steam,1/1/2026\n"
    result = importer.parse_upload(plain, "Plain - 2026.csv", db_session, user.id)
    assert {c["raw_title"]: c["rows"][0]["row_number"] for c in result.candidates} == {"One": 1, "Two": 2}

    # And it is no longer something the wizard asks about.
    assert "#" not in dict(importer.IMPORT_FIELDS)
    assert "Row number" not in [label for _, label in importer.IMPORT_FIELDS]


def test_a_file_the_parser_cannot_read_says_so_instead_of_queueing(client, db_session):
    """A sheet with no title column can produce nothing, and saying that up
    front is the entire point of the step."""
    _signup_and_login(client)
    html = _upload_wizard_csv(client, body="Alpha,Beta\n1,2\n").text
    assert "no header found" in html
    assert "no column is mapped to Title" in html.replace("&mdash;", "-")
    assert db_session.query(models.ImportCandidate).count() == 0


def test_pale_nord_badges_get_their_own_ink_in_every_palette():
    """Nord's teal, sky, yellow and green are pale by design — DESIGN.md says so
    and forbids darkening the accents themselves, because that turns yellow into
    mustard. As small uppercase text on a white card they were mush; the Steam
    chip in a table row is the case that prompted this.

    Each gets a --cgt-*-ink darkened along its own hue, the same move
    --cgt-igdb-ink already makes (nord14 #a3be8c -> #6f8c58). The accents are
    untouched, so nothing else that uses them changes.
    """
    css = open("frontend/static/css/theme.css").read()

    for accent in ("teal", "sky", "yellow", "green"):
        rule = css[css.index(f".tag-platform-{accent}") :][:200]
        assert f"var(--cgt-{accent}-ink" in rule, f"{accent} badge must use its ink"
        # The wash still comes from the accent — only the text changed.
        assert f"var(--ctp-{accent}) " in rule or f"var(--ctp-{accent})\n" in rule, f"{accent} wash must stay the accent"

    # Defined in all three palettes, or one silently inherits the wrong colour.
    dark = css[css.index('html[data-bs-theme="dark"] {') :][:2600]
    nord = css[css.index('html[data-bs-theme="light"] {') :][:2600]
    latte = css[css.index('html[data-palette="latte"] {') :][:2600]
    for accent in ("teal", "sky", "yellow", "green"):
        for name, block in (("mocha", dark), ("nord", nord), ("latte", latte)):
            assert f"--cgt-{accent}-ink" in block, f"{accent} ink missing from {name}"

    # And Nord's are actually darker than the accents they come from, which is
    # the entire point.
    assert "--cgt-teal-ink:   #56908e" in nord
    assert "--ctp-teal:     #8fbcbb" in nord

    # The chip carries an edge so it reads as an object, taken from currentColor
    # so it follows whatever ink each palette resolved to.
    badge = css[css.index(".tag-badge {") :][:600]
    assert "border: 1px solid color-mix(in srgb, currentColor 45%, transparent)" in badge


def test_the_suite_cannot_reach_the_network(client, db_session):
    """The guard has to actually guard, or it rots (#201).

    Every PSN review action spawns an enrichment task that fetches PSN store
    metadata and SteamGridDB artwork for real, and TestClient drains the loop on
    exit — so those tests sat in teardown waiting on the internet. Measured
    2026-08-19: 28s to 197s, with 25s of CPU. Worse than slow: a test run could
    reach live services with whatever credentials were around, and results
    depended on the network rather than on the code.
    """
    import httpx
    import pytest as _pytest

    with _pytest.raises(RuntimeError, match="over the network"):
        httpx.get("https://store.playstation.com/en-us/product/UP0000-TEST_00-X")

    # And TestClient still works, because it drives the app over its own ASGI
    # transport rather than the real one.
    assert client.get("/login").status_code == 200


def test_every_pale_nord_accent_has_an_ink_and_sega_is_blue():
    """Nord's accents are pale by design — DESIGN.md says so and forbids
    darkening the accents themselves. Badge text therefore reads from a
    --cgt-*-ink darkened along each accent's own hue; four had one, and the PC
    chip (sapphire) showed that the other nine needed the same.

    Sega moves to blue in the same pass. The palette is brand-derived —
    Nintendo red, Xbox green — and Sega is the logo and Sonic. It also frees
    yellow to mean one thing: "this platform string matched nothing".
    """
    css = open("frontend/static/css/theme.css").read()
    pale = ["teal", "sky", "yellow", "green", "sapphire", "lavender", "mauve", "pink", "red", "maroon", "flamingo", "rosewater", "peach"]

    blocks = {
        "mocha": 'html[data-bs-theme="dark"] {',
        "nord": 'html[data-bs-theme="light"] {',
        "latte": 'html[data-palette="latte"] {',
    }
    for name, sel in blocks.items():
        block = css[css.index(sel) :][:4000]
        for accent in pale:
            assert f"--cgt-{accent}-ink" in block, f"{accent} ink missing from {name}"
        assert "--cgt-chip-wash" in block, f"{name} defines no chip wash"

    # The light palettes take a heavier wash: Nord because its accents are
    # muted, Latte since #207 because at 15% the PS4 chip blurred into its new
    # page colour. Mocha's accents already separate from near-black.
    for light in ("nord", "latte"):
        assert "--cgt-chip-wash: 26%" in css[css.index(blocks[light]) :][:4000], light
    assert "--cgt-chip-wash: 15%" in css[css.index(blocks["mocha"]) :][:4000]

    # Every chip takes its ink and the palette's wash — no hardcoded 15%.
    for accent in pale:
        rule = css[css.index(f".tag-platform-{accent}") :][:220]
        assert f"var(--cgt-{accent}-ink" in rule, f"{accent} chip ignores its ink"
        assert "var(--cgt-chip-wash" in rule, f"{accent} chip hardcodes its wash"

    # The state chip the import templates use was defined nowhere at all, and
    # coloured by an inline style that bypassed the ink.
    assert ".tag-platform-unknown" in css, "the unmatched-platform chip needs a rule"
    for tpl in ("_import_rows.html", "_import_wizard.html"):
        html = open(f"frontend/templates/partials/{tpl}").read()
        assert 'style="color:var(--ctp-yellow)"' not in html, f"{tpl} still overrides the ink inline"

    # Sega is blue in the heuristic too, or an unlinked "Dreamcast" string would
    # render yellow while a linked one renders blue.
    models_src = open("backend/models.py").read()
    sega = models_src[models_src.index('"dreamcast"') :][:200]
    assert "tag-platform-blue" in sega, "the heuristic still paints Sega yellow"


def test_igdb_fetch_keeps_the_whole_record(db_session):
    """The fetch used to ask IGDB for four fields and then keep the year out of
    the date. Compared against a store's full record that made IGDB look thin
    -- "2018" against "Oct 26, 2018", no publisher -- when the full date, the
    companies, the facets and the bundle flag were all there for the asking.
    Display is a separate question; this is only that the data lands."""
    from unittest.mock import MagicMock, patch

    from backend import igdb

    game = models.Game(title="Castlevania Requiem")
    db_session.add(game)
    db_session.flush()
    release = models.GameRelease(game_id=game.id, platform="PS4", source="psn", external_id="CUSA13434_00")
    db_session.add(release)
    db_session.commit()

    fake = MagicMock()
    fake.raise_for_status.return_value = None
    fake.json.return_value = [
        {
            "summary": "Two of the greatest.",
            "genres": [{"name": "Platform"}],
            "themes": [{"name": "Action"}, {"name": "Fantasy"}],
            "game_modes": [{"name": "Single player"}],
            "player_perspectives": [{"name": "Side view"}],
            "first_release_date": 1540512000,  # 2018-10-26
            "involved_companies": [{"company": {"name": "Konami"}, "developer": True, "publisher": True}],
            "game_type": 3,
            "franchises": [{"name": "Castlevania"}],
            "websites": [{"url": "https://store.playstation.com/en-us/concept/232977"}],
        }
    ]
    with (
        patch("backend.igdb.get_token", return_value="tok"),
        patch("backend.igdb.httpx.post", return_value=fake),
    ):
        igdb.save_igdb_metadata(db_session, release, 109594, "cid", "sec")

    db_session.refresh(release)
    block = release.raw_data["igdb"]
    assert block["released"] == "2018-10-26", "the full date, not just the year"
    assert block["year"] == 2018, "year still there for the readers that only want that"
    assert block["developers"] == ["Konami"] and block["publishers"] == ["Konami"]
    assert block["themes"] == ["Action", "Fantasy"], "a store's 'Action' is an IGDB theme, not a genre"
    assert block["game_type"] == 3 and igdb.GAME_TYPES[3] == "bundle", "the collection signal"
    assert block["franchises"] == ["Castlevania"]
    assert block["websites"] == ["https://store.playstation.com/en-us/concept/232977"]
    assert release.description == "Two of the greatest."


def test_tools_badge_means_something_new_since_you_looked(client, db_session):
    """Not a count. The nav used to show match review's pending number, which
    read "1" while import review held 580 and PSN review 589. A sum would sit
    at four digits for months. What the nav can say is "something new is
    waiting": looking at a review page stamps a last-seen time, and the badge
    shows only for rows created after it. Processing rows never affects it --
    a count-based dismiss would have missed the next arrivals after you worked
    a queue down from its own page. Only arrivals bring it back.
    """
    token = _signup_and_login(client)
    user = db_session.query(models.User).filter_by(api_token=token).first()

    def badge(body: str) -> bool:
        return "cgt-pending-badge" in body and ">!<" in body

    # Nothing pending, nothing to say.
    assert not badge(client.get("/library").text)

    # A pending import candidate is something new.
    db_session.add(
        models.ImportCandidate(user_id=user.id, raw_title="Astro Bot", raw_platform="PS5", status="pending", proposed_action="create_new")
    )
    db_session.commit()
    body = client.get("/library").text
    assert badge(body), "a new pending row lights the badge"
    assert "Import review: 1 new, 1 pending" in body, "hover says where"

    # Looking at the Tools page clears it -- and the Tools page itself renders
    # without it, so the badge never shows on the page that dismisses it.
    r = client.get("/tools")
    assert r.status_code == 200
    assert "cgt-tools-seen" in r.headers.get("set-cookie", ""), "the look is recorded"
    assert not badge(r.text)
    assert not badge(client.get("/library").text), "still clear on the next page"

    # Working the queue does not bring it back. A newer arrival does.
    import datetime as _dt
    import time as _time

    _time.sleep(0.01)
    db_session.add(
        models.ImportCandidate(
            user_id=user.id,
            raw_title="Alan Wake II",
            raw_platform="PS5",
            status="pending",
            proposed_action="create_new",
            created_at=_dt.datetime.now(_dt.UTC),
        )
    )
    db_session.commit()
    body = client.get("/library").text
    assert badge(body), "an arrival after the look brings it back"
    assert "Import review: 1 new, 2 pending" in body, "one new, two pending -- the old one is not new again"


# --- import dedupe (#226) ---


def _import_setup(client, db_session):
    """A signed-in user, a Steam platform, and helpers to add library entries
    with completions and to hand write_candidates a parsed sheet."""
    import datetime as dt

    from backend import importer

    _signup_and_login(client)
    user = db_session.query(models.User).first()
    steam = models.Platform(name="Steam", display_name="Steam", is_custom=True)
    db_session.add(steam)
    db_session.commit()

    def entry(title, *completions):
        game = models.Game(title=title)
        db_session.add(game)
        db_session.flush()
        rel = models.GameRelease(game_id=game.id, source="steam", platform="Steam", platform_id=steam.id)
        db_session.add(rel)
        db_session.flush()
        e = models.UserLibraryEntry(user_id=user.id, release_id=rel.id, import_source="steam_import")
        db_session.add(e)
        db_session.flush()
        for day, clears, notes in completions:
            db_session.add(models.Completion(user_id=user.id, library_entry_id=e.id, completed_at=day, playthroughs=clears, notes=notes))
        db_session.commit()
        return e

    def row(title, day, clears=None, notes=None):
        return {
            "raw_title": title,
            "raw_platform": "Steam",
            "raw_date": day.strftime("%-m/%-d/%Y") if day else None,
            "raw_playthroughs": clears,
            "raw_notes": notes,
            "raw_collection": None,
            "source_tab": "Completed Games - 2026",
            "row_number": None,
            "completed_at": day,
            "completed_at_precision": "day" if day else None,
            "playthroughs": clears,
        }

    def upload(title, *rows):
        result = importer.ParseResult()
        result.candidates = [{"raw_title": title, "raw_platform": "Steam", "platform_id": steam.id, "rows": list(rows)}]
        return importer.write_candidates(result, db_session, user.id)

    def candidates(title):
        db_session.expire_all()
        return db_session.query(models.ImportCandidate).filter_by(user_id=user.id, raw_title=title).all()

    return dt, importer, user, steam, entry, row, upload, candidates


def test_import_skips_rows_already_logged_within_a_day(client, db_session):
    """A sheet row is the completion the library already has when that game has
    one within a day of it, whatever the clears and notes say: Frank Stone was
    logged in the app with 3 clears, the sheet says 2; Little Hope is the 18th
    in the app and the 19th in the sheet. Neither may come back as a candidate
    -- only a genuinely new playthrough does."""
    dt, importer, user, steam, entry, row, upload, candidates = _import_setup(client, db_session)
    entry("The Casting of Frank Stone", (dt.date(2026, 7, 3), "3", "100%"))
    entry("Little Hope", (dt.date(2026, 7, 18), "4", "100%"))

    assert upload("The Casting of Frank Stone", row("The Casting of Frank Stone", dt.date(2026, 7, 3), "2", "100%")) == 0
    assert upload("Little Hope", row("Little Hope", dt.date(2026, 7, 19), "4", "100%")) == 0
    assert candidates("The Casting of Frank Stone") == [] and candidates("Little Hope") == []

    # Two days out is a different playthrough.
    upload(
        "The Casting of Frank Stone",
        row("The Casting of Frank Stone", dt.date(2026, 7, 3)),
        row("The Casting of Frank Stone", dt.date(2026, 7, 6), "1"),
    )
    (cand,) = candidates("The Casting of Frank Stone")
    assert [r.completed_at for r in cand.rows] == [dt.date(2026, 7, 6)]
    assert db_session.query(models.Completion).count() == 2, "nothing written to the library"


def test_dismissed_row_stays_dismissed_until_it_changes(client, db_session):
    """Tokon: a placeholder row with no date, dismissed. Re-uploads leave it
    dismissed; once the sheet gives it a date it is a different row and comes
    back. Notes and clears changing bring it back the same way."""
    dt, importer, user, steam, entry, row, upload, candidates = _import_setup(client, db_session)
    placeholder = row("Marvel Tokon: Fighting Souls", None, "1", "1 of 4 campaigns")
    upload("Marvel Tokon: Fighting Souls", placeholder)
    (cand,) = candidates("Marvel Tokon: Fighting Souls")
    cand.status = "dismissed"
    db_session.commit()

    assert upload("Marvel Tokon: Fighting Souls", placeholder) == 0
    assert [c.status for c in candidates("Marvel Tokon: Fighting Souls")] == ["dismissed"]

    assert upload("Marvel Tokon: Fighting Souls", row("Marvel Tokon: Fighting Souls", None, "1", "2 of 4 campaigns")) == 1
    pending = [c for c in candidates("Marvel Tokon: Fighting Souls") if c.status == "pending"]
    assert len(pending) == 1 and pending[0].rows[0].raw_notes == "2 of 4 campaigns"


def test_reupload_refreshes_a_pending_candidate_and_drops_one_now_logged(client, db_session):
    """A title still pending is refreshed from the sheet, not skipped, so a
    fix made in the sheet reaches the queue -- one candidate, new rows. And
    Terminator's case: pending since a CSV run that read no clears or notes,
    for a completion the library already has. It goes, on the next upload or
    on Recheck matches."""
    dt, importer, user, steam, entry, row, upload, candidates = _import_setup(client, db_session)
    entry("Islets")
    upload("Islets", row("Islets", dt.date(2026, 1, 14)))
    (cand,) = candidates("Islets")
    upload("Islets", row("Islets", dt.date(2026, 1, 14), "1", "100%"))
    (again,) = candidates("Islets")
    assert again.id == cand.id and [(r.playthroughs, r.raw_notes) for r in again.rows] == [("1", "100%")]

    t2 = entry("Terminator 2D: NO FATE")
    upload("Terminator 2D: NO FATE", row("Terminator 2D: NO FATE", dt.date(2026, 1, 1)))
    assert len(candidates("Terminator 2D: NO FATE")) == 1
    db_session.add(
        models.Completion(user_id=user.id, library_entry_id=t2.id, completed_at=dt.date(2026, 1, 1), playthroughs="2", notes="100%")
    )
    db_session.commit()
    upload("Terminator 2D: NO FATE", row("Terminator 2D: NO FATE", dt.date(2026, 1, 1)))
    assert candidates("Terminator 2D: NO FATE") == []

    upload("Islets", row("Islets", dt.date(2026, 1, 14), "1", "100%"))
    db_session.add(models.Completion(user_id=user.id, library_entry_id=again.library_entry_id, completed_at=dt.date(2026, 1, 14)))
    db_session.commit()
    assert importer.rematch_pending_candidates(db_session, user.id) == 1
    assert candidates("Islets") == []


def test_a_series_title_in_the_library_matches_the_bare_name_in_the_sheet(client, db_session):
    """ "Little Hope" in the sheet is "The Dark Pictures Anthology: Little Hope"
    in the library -- it used to land in Create new and would have made a
    duplicate game. Two series sharing a subtitle are a tie and match nothing."""
    dt, importer, user, steam, entry, row, upload, candidates = _import_setup(client, db_session)
    hope = entry("The Dark Pictures Anthology: Little Hope")
    hit = importer._best_matching_entry(db_session, user.id, "Little Hope", steam.id)
    assert hit is not None and hit.id == hope.id

    entry("Assassin's Creed: Origins")
    entry("Mortal Shell: Origins")
    assert importer._best_matching_entry(db_session, user.id, "Origins", steam.id) is None


def test_delete_removes_a_candidate_so_the_next_upload_offers_it_again(client, db_session):
    """Delete forgets the row entirely, unlike Dismiss. Confirmed candidates are
    history and cannot be deleted."""
    dt, importer, user, steam, entry, row, upload, candidates = _import_setup(client, db_session)
    hx = {"HX-Request": "true"}
    upload("Pragmata", row("Pragmata", dt.date(2026, 5, 24), "1", "100%"))
    (cand,) = candidates("Pragmata")
    cid = cand.id

    assert client.post(f"/tools/import/{cid}/delete", headers=hx).status_code == 200
    assert candidates("Pragmata") == []
    assert db_session.query(models.ImportRow).filter_by(candidate_id=cid).count() == 0
    assert upload("Pragmata", row("Pragmata", dt.date(2026, 5, 24), "1", "100%")) == 1

    (cand,) = candidates("Pragmata")
    cand.status = "confirmed"
    db_session.commit()
    assert client.post(f"/tools/import/{cand.id}/delete", headers=hx).status_code == 404

    upload("Hell is Us", row("Hell is Us", dt.date(2026, 6, 20)))
    upload("The Exit 8", row("The Exit 8", dt.date(2026, 6, 25)))
    ids = [c.id for c in candidates("Hell is Us") + candidates("The Exit 8")]
    r = client.post("/tools/import/delete-bulk", data={"ids": ",".join(map(str, ids))}, headers=hx)
    assert "Deleted 2 candidates" in r.text
    assert candidates("Hell is Us") == [] and candidates("The Exit 8") == []
    assert [c.status for c in candidates("Pragmata")] == ["confirmed"]


def test_a_sync_rechecks_the_import_queue(client, db_session):
    """Castlevania: Belmont's Curse was imported a minute before the Steam sync
    that added it and sat in Create new. The re-check a sync chains points it
    at the new entry -- and a row the library has since logged drops out."""
    dt, importer, user, steam, entry, row, upload, candidates = _import_setup(client, db_session)
    upload("Castlevania: Belmont's Curse", row("Castlevania: Belmont's Curse", dt.date(2026, 10, 18), "1", "Bad Ending"))
    upload("Clive Barker's Hellraiser: Revivial", row("Clive Barker's Hellraiser: Revivial", dt.date(2026, 10, 13), "1"))
    (cv,) = candidates("Castlevania: Belmont's Curse")
    assert cv.proposed_action == "create_new"

    belmont = entry("Castlevania: Belmont's Curse")
    entry("Clive Barker's Hellraiser: Revivial", (dt.date(2026, 10, 13), "1", None))
    assert importer.recheck_after_sync(db_session, user) == {"updated": 2}
    (cv,) = candidates("Castlevania: Belmont's Curse")
    assert cv.library_entry_id == belmont.id and cv.proposed_action == "add_to_existing"
    assert candidates("Clive Barker's Hellraiser: Revivial") == []

    from backend.integrations import _STEAM_KINDS, _format_sync_result

    assert _STEAM_KINDS["import_recheck"]["fn"] == "recheck_after_sync"
    assert "1 pending row matched" in _format_sync_result(db_session, user, "import_recheck", {"updated": 1})


def test_import_review_has_a_dismissed_tab_with_clear(client, db_session):
    """Dismissed import rows were invisible -- no tab, no way to clear one. Now
    a Dismissed tab lists them like match review's: Clear on each row, Clear
    selected in bulk mode, and its badge follows dismiss and clear."""
    dt, importer, user, steam, entry, row, upload, candidates = _import_setup(client, db_session)
    hx = {"HX-Request": "true"}
    for title in ("Marvel Tokon: Fighting Souls", "Silent Hill: Townfall", "Control Resonant"):
        upload(title, row(title, dt.date(2026, 9, 26)))
    tokon, townfall, control = (candidates(t)[0].id for t in ("Marvel Tokon: Fighting Souls", "Silent Hill: Townfall", "Control Resonant"))

    r = client.post(f"/tools/import/{tokon}/dismiss", headers=hx)
    assert 'id="import-tab-count-dismissed" hx-swap-oob="true">1<' in r.text
    client.post("/tools/import/dismiss-bulk", data={"ids": f"{townfall},{control}"}, headers=hx)

    page = client.get("/tools/import/review?tab=dismissed").text
    assert 'id="import-tab-count-dismissed">3<' in page
    assert "Marvel Tokon: Fighting Souls" in page and "Control Resonant" in page
    assert f'hx-post="/tools/import/{tokon}/delete"' in page and ">Clear</button>" in page
    assert ">Clear selected</button>" in page and f'class="form-check-input import-bulk-check" type="checkbox" value="{tokon}"' in page
    assert "Marvel Tokon" not in client.get("/tools/import/review?tab=create_new").text, "dismissed rows stay off the pending tabs"

    r = client.post(f"/tools/import/{tokon}/delete", headers=hx)
    assert 'id="import-tab-count-dismissed" hx-swap-oob="true">2<' in r.text
    r = client.post("/tools/import/delete-bulk", data={"ids": f"{townfall},{control}"}, headers=hx)
    assert "Cleared 2 candidates" in r.text and 'id="import-tab-count-dismissed" hx-swap-oob="true">0<' in r.text


def test_confirmed_and_dismissed_import_rows_open_the_same_pane(client, db_session):
    """A Confirmed row's "!" said "click to see details" and clicking did
    nothing. Rows on Confirmed and Dismissed open the same pane as pending
    ones now -- the sheet's differences on top -- with the footer their tab
    offers: Reopen, or Clear. Nothing in it claims to be importing."""
    dt, importer, user, steam, entry, row, upload, candidates = _import_setup(client, db_session)
    hx = {"HX-Request": "true"}
    entry("Castlevania: Portrait of Ruin")
    entry("Gunstar Super Heroes")
    upload("Castlevania: Portrait of Ruin", row("Castlevania: Portrait of Ruin", dt.date(2007, 3, 1), "1"))
    upload("Gunstar Super Heroes", row("Gunstar Super Heroes", dt.date(2007, 8, 1), "1"))
    ruin, gunstar = candidates("Castlevania: Portrait of Ruin")[0].id, candidates("Gunstar Super Heroes")[0].id
    assert client.post(f"/tools/import/{ruin}/confirm", headers=hx).status_code == 200
    client.post(f"/tools/import/{gunstar}/dismiss", headers=hx)

    confirmed = client.get("/tools/import/review?tab=confirmed", headers=hx).text
    assert f'id="import-row-{ruin}"\n    class="import-row-clickable"' in confirmed

    pane = client.get(f"/tools/import/{ruin}/preview").text
    assert f"/tools/import/{ruin}/reopen" in pane and f"/tools/import/{ruin}/confirm" not in pane
    assert "importing" not in pane and "cgt-completion-record" in pane, "the confirmed completion, listed once"

    pane = client.get(f"/tools/import/{gunstar}/preview").text
    assert f"/tools/import/{gunstar}/delete" in pane and ">\n    Clear\n" in pane
    assert f"/tools/import/{gunstar}/confirm" not in pane and "importing" not in pane

    upload("Gunstar Super Heroes", row("Gunstar Super Heroes", dt.date(2008, 8, 1), "1"))
    pending = next(c for c in candidates("Gunstar Super Heroes") if c.status == "pending")
    pane = client.get(f"/tools/import/{pending.id}/preview").text
    assert f"/tools/import/{pending.id}/confirm" in pane and "1 importing" in pane


def _view_group_holding(html, toggle_id):
    """The view toggle group that contains toggle_id, or None."""
    for m in re.finditer(r'<div class="btn-group btn-group-sm cgt-view-group"', html):
        group = html[m.start() : html.index("</div>", m.start())]
        if f'id="{toggle_id}"' in group:
            return group
    return None


def test_bulk_mode_is_the_view_groups_icon_on_every_page(client, db_session):
    """#234: one Bulk mode control everywhere -- the "Select rows" icon at the
    end of the view toggle group. It used to be a text button that sat in a
    different place on each page, and was called "Select" on Library."""
    from backend.pages_common import TEMPLATES_DIR

    _signup_and_login(client)
    pages = {
        "/library": "lib-select-toggle",
        "/tools/import/review": "import-select-toggle",
        "/tools/match-review": "match-bulk-toggle",
    }
    for url, toggle_id in pages.items():
        html = client.get(url).text
        group = _view_group_holding(html, toggle_id)
        assert group is not None, url
        assert 'title="Select rows" aria-label="Select rows" aria-pressed="false"' in group, url
        assert ">Bulk mode<" not in html and ">Select</button>" not in html, url
    # PSN review needs a PSN account to render; its toggle is the same macro.
    psn = open(TEMPLATES_DIR + "/psn_review.html").read()
    assert 'select_toggle("psn-select-toggle"' in psn and ">Bulk mode<" not in psn


def test_import_review_dismissed_keeps_bulk_mode_without_a_view_toggle(client, db_session):
    """Dismissed has no card view but does have Bulk mode, so the view buttons
    hide on their own rather than taking the whole group with them."""
    _signup_and_login(client)
    group = _view_group_holding(client.get("/tools/import/review?tab=dismissed").text, "import-select-toggle")
    assert group is not None
    assert 'title="List view" hidden>' in group and 'title="Card view" hidden>' in group
    assert 'onclick="importToggleSelect()">' in group  # the toggle itself shows
    assert '<div class="btn-group btn-group-sm cgt-view-group" role="group" id="import-view-toggle">' in group  # group not hidden


def test_bulk_actions_leave_bulk_mode_on(client, db_session):
    """Confirming or dismissing a batch used to switch bulk mode off, dropping
    you back to the plain list after every batch. The actions no longer exit
    it; the pages re-enter it after the list refreshes."""
    from backend.pages_common import TEMPLATES_DIR

    src = TEMPLATES_DIR
    psn = open(src + "/psn_review.html").read()
    imp = open(src + "/import_review.html").read()
    lib = open(src + "/library.html").read()
    assert "psnExitSelect(); if(event.detail.successful)" not in psn
    assert "if (psnBulkOn && toggle && !toggle.hidden) psnEnterSelect();" in psn
    assert "importExitSelect(); if(event.detail.successful)" not in imp
    assert "if (!importBulkOn) return;" in imp and "if (!psnBulkOn) return;" in psn
    assert "sessionStorage.setItem('cgt-lib-bulk', '1')" in lib


def test_review_actions_hide_their_rows_on_the_click(client, db_session):
    """A row used to wait for the server, then turn into a "done" line that
    retired itself two seconds later -- the table moved twice per click. Every
    action that takes rows out of a review list now names them, and app.js
    hides them as the request goes out."""
    from backend.pages_common import TEMPLATES_DIR

    src = TEMPLATES_DIR

    def read(name):
        return open(src + "/" + name).read()

    psn_rows = read("partials/_psn_review_rows.html")
    assert psn_rows.count('data-cgt-hides="#psn-row-{{ r.key }}"') == 2  # confirm, dismiss
    played = read("partials/_psn_played_only_rows.html")
    assert played.count('data-cgt-hides="#psn-row-{{ r.external_id }}, #psn-attach-{{ r.external_id }}"') == 2
    assert 'data-cgt-hides="#psn-row-{{ external_id }}' in read("partials/psn_attach_results.html")
    # confirm, dismiss, delete, clear, reopen
    assert read("partials/_import_rows.html").count('data-cgt-hides="#import-row-{{ c.id }}"') == 5
    assert read("match_review.html").count('data-cgt-hides="#list-row-{{ c.id }}"') == 3
    # Bulk: every selected row goes at once.
    assert read("psn_review.html").count('data-cgt-hides="#psn-review-table tbody tr:has(.psn-bulk-check:checked)"') == 2
    assert read("import_review.html").count('data-cgt-hides="#import-table tbody tr:has(.import-bulk-check:checked)"') == 4  # + Clear
    assert "ids.forEach(id => { const row = document.getElementById('list-row-' + id); if (row) row.hidden = true; });" in read(
        "match_review.html"
    )
    # The self-retiring done line is gone.
    assert "data-retire" not in read("psn_review.html")

    js = open("frontend/static/js/app.js").read()
    assert "elt.getAttribute('data-cgt-hides')" in js
    assert "rows.forEach(function(r) { r.hidden = false; });" in js  # a failure brings them back


def test_toasts_animate_with_our_css_not_bootstraps(client, db_session):
    """Bootstrap's show() either faded an already-visible toast out and back
    in (a flicker) or, started hidden, held it invisible ~0.15s before a 0.15s
    fade (slow). Its animation is off; theme.css plays a quick entrance the
    moment the toast lands and a short fade when it leaves."""
    js = open("frontend/static/js/app.js").read()
    init = js[js.index("function _initToast(el)") :]
    init = init[: init.index("\n}\n")]
    assert "new bootstrap.Toast(el, { delay: brief ? 3000 : 6000, animation: false });" in init
    assert "el.classList.add('cgt-toast-out');" in init
    assert "classList.remove('show')" not in init
    css = open("frontend/static/css/theme.css").read()
    assert "animation: cgt-toast-in 0.12s ease-out;" in css
    assert "animation: cgt-toast-out 0.2s ease-in forwards;" in css


def test_toasts_are_brief_single_and_compact():
    """Success/info toasts last 3s (warnings/errors 6s), a new success toast
    replaces the one showing instead of stacking over the buttons being
    clicked, and the spacing is tighter than Bootstrap's defaults."""
    from backend.pages_common import TEMPLATES_DIR

    js = open("frontend/static/js/app.js").read()
    init = js[js.index("function _initToast(el)") :]
    init = init[: init.index("\n}\n")]
    assert "querySelectorAll('.toast.toast-success')" in init and "old.remove()" in init
    toast = open(TEMPLATES_DIR + "/partials/_toast.html").read()
    assert "data-bs-delay=\"{{ 3000 if kind in ('success', 'info') else 6000 }}\"" in toast
    css = open("frontend/static/css/theme.css").read()
    assert "#toast-container .toast { --bs-toast-spacing: 0.5rem; }" in css
    assert "#toast-container .toast-body { flex: 1 1 auto; padding: 0.5rem 0.75rem; }" in css


def test_import_row_actions_say_what_they_did_in_a_toast(client, db_session):
    """The row is gone the moment you click, so the response carries a toast
    and no row markup -- its empty main content removes the hidden row."""
    _signup_and_login(client)
    user = db_session.query(models.User).first()
    entry = _make_plain_entry(db_session, user.id)
    cand, _ = _make_confirmed_candidate(db_session, user.id, entry.id, link=True)
    cid = cand.id
    hx = {"HX-Request": "true"}

    r = client.post(f"/tools/import/{cid}/reopen", headers=hx)
    assert "toast toast-success" in r.text and "Old Game — reopened." in r.text
    assert "<tr" not in r.text

    r = client.post(f"/tools/import/{cid}/confirm", headers=hx)
    assert "Confirmed against Old Game — completions logged." in r.text

    # A stale duplicate of a confirmed row changes nothing, so it says nothing.
    r = client.post(f"/tools/import/{cid}/dismiss", headers=hx)
    assert r.status_code == 200 and "toast" not in r.text

    client.post(f"/tools/import/{cid}/reopen", headers=hx)
    r = client.post(f"/tools/import/{cid}/dismiss", headers=hx)
    assert "Old Game — dismissed." in r.text
    r = client.post(f"/tools/import/{cid}/delete", headers=hx)
    assert "Old Game — cleared. The next upload offers it again." in r.text


# --- title search: accents, punctuation, numerals ---


def test_search_fold_matches_what_people_type():
    """Search folds the query and every title the same way: the shared first
    half of the matcher's fold (accents, case, punctuation), apostrophes
    dropped, and -- in its numbers form -- numerals made canonical."""
    from backend import titles

    assert titles.search_fold("ABZÛ") == "abzu"
    assert titles.search_fold("Assassin’s Creed") == titles.search_fold("assassin's creed") == "assassins creed"
    assert titles.search_fold("Marvel's Spider-Man") == "marvels spider man"
    assert titles.search_fold("Stellar Blade™ 2") == "stellar blade 2"
    assert titles.search_fold("Resident Evil VI", numbers=True) == "resident evil 6"
    assert titles.search_fold("resident evil six", numbers=True) == "resident evil 6"
    # Lone numeral letters convert in the numbers form only; the plain form
    # keeps them, so a title like Soldner-X is still found by its X.
    assert titles.search_fold("Street Fighter V", numbers=True) == "street fighter 5"
    assert titles.search_fold("Soldner-X") == "soldner x"


def test_normalize_for_match_unchanged_by_the_split():
    """normalize_for_match now calls the two shared halves; its output must be
    exactly what it was."""
    from backend import titles

    assert titles.normalize_for_match("FINAL FANTASY® VII REMAKE Trophies") == "final fantasy 7 remake"
    assert titles.normalize_for_match("Hitman (2016)") == "hitman"
    assert titles.normalize_for_match("ABZÛ") == "abzu"
    assert titles.normalize_for_match("Soldner-X") == "soldner x"
    assert titles.normalize_for_match("NINJA GAIDEN Σ2") == "ninja gaiden sigma 2"


_SEARCH_TITLES = (
    "ABZÛ",
    "Resident Evil 6",
    "FINAL FANTASY VII",
    "Marvel's Spider-Man",
    "Assassin’s Creed",
    "Street Fighter V",
    "Soldner-X",
)

_SEARCH_CASES = (
    ("abzu", "ABZÛ"),
    ("resident evil vi", "Resident Evil 6"),
    ("final fantasy 7", "FINAL FANTASY VII"),
    ("final fantasy seven", "FINAL FANTASY VII"),
    # Half-way to "vii": the plain comparison keeps VII listed while typing.
    ("final fantasy vi", "FINAL FANTASY VII"),
    ("spiderman", "Marvel's Spider-Man"),
    ("assassin's creed", "Assassin’s Creed"),
    ("street fighter 5", "Street Fighter V"),
    ("soldner x", "Soldner-X"),
)


def _hits(r, titles_):
    import html

    text = html.unescape(r.text)
    return {t for t in titles_ if t in text}


def test_library_and_completions_search_fold_titles(client, db_session):
    _signup_and_login(client)
    user = db_session.query(models.User).filter_by(username="testuser").first()
    for i, t in enumerate(_SEARCH_TITLES):
        entry = _add_game(db_session, user, title=t)
        db_session.add(models.Completion(user_id=user.id, library_entry_id=entry.id, completed_at=datetime.date(2026, 1, 1 + i)))
    db_session.commit()
    hx = {"HX-Request": "true"}

    for q, want in _SEARCH_CASES:
        for url in (f"/library?q={q}", f"/completions?q={q}", f"/library/games/search?q={q}"):
            r = client.get(url, headers=hx)
            assert r.status_code == 200, url
            hits = _hits(r, _SEARCH_TITLES)
            assert want in hits, f"{url} missed {want}"
    # And it still narrows: a numeral search doesn't drag in everything.
    assert _hits(client.get("/library?q=resident evil vi", headers=hx), _SEARCH_TITLES) == {"Resident Evil 6"}


def test_completion_quick_find_folds_but_still_starts_at_a_word(client, db_session):
    _signup_and_login(client)
    user = db_session.query(models.User).filter_by(username="testuser").first()
    for t in _SEARCH_TITLES:
        _add_game(db_session, user, title=t)
    hx = {"HX-Request": "true"}

    def find(q):
        return _hits(client.get(f"/completions/games/search?q={q}", headers=hx), _SEARCH_TITLES)

    assert find("abzu") == {"ABZÛ"}
    assert find("assassins") == {"Assassin’s Creed"}
    assert find("resident evil vi") == {"Resident Evil 6"}
    assert find("street fighter 5") == {"Street Fighter V"}
    assert find("evil") == {"Resident Evil 6"}
    assert find("vil") == set(), "quick-find matches from the start of a word, not mid-word"


def test_psn_attach_and_import_filter_fold_titles(client, db_session):
    _signup_and_login(client)
    user = db_session.query(models.User).filter_by(username="testuser").first()
    for t in _SEARCH_TITLES:
        entry = _add_game(db_session, user, title=t)
        entry.release.source = "psn"
        cand = models.ImportCandidate(user_id=user.id, raw_title=t, raw_platform="PS4", status="pending", proposed_action="create_new")
        db_session.add(cand)
    db_session.commit()
    hx = {"HX-Request": "true"}

    for q, want in _SEARCH_CASES:
        r = client.get(f"/integrations/psn/attach-search?external_id=X&q={q}", headers=hx)
        assert want in _hits(r, _SEARCH_TITLES), f"attach search missed {want} for {q!r}"
        r = client.get(f"/tools/import/review?tab=create_new&q={q}", headers=hx)
        assert want in _hits(r, _SEARCH_TITLES), f"import filter missed {want} for {q!r}"


def test_editing_from_the_detail_pane_keeps_it_open():
    """Edit in the pane used to close the pane, and the library's save then
    reloaded the page, so the pane never came back. Now the modal opens over
    the pane and a save refreshes the pane (and the tile) in place; only an
    edit from a row's menu still reloads."""
    from backend.pages_common import TEMPLATES_DIR

    src = TEMPLATES_DIR

    def read(name):
        return open(src + "/" + name).read()

    lib, lib_pane = read("partials/_edit_entry_modal.html"), read("partials/library_detail.html")
    assert "closeDetailAndEdit" not in lib + lib_pane
    assert 'onclick="editFromDetail(this)' in lib_pane
    edit = lib[lib.index("function editFromDetail(") :]
    assert ".hide()" not in edit[: edit.index("}")], "the pane must not be closed for the edit"
    save = lib[lib.index("fetch('/library/entries/' + _editEntryId") :]
    save = save[: save.index("location.reload();")]
    assert "'/library/entries/' + id + '/detail'" in save and "return;" in save

    comp, comp_pane = read("completions.html"), read("partials/completion_detail.html")
    assert "closeCompletionDetailAndEdit" not in comp + comp_pane
    assert comp_pane.count('onclick="editCompletionFromDetail(this.dataset)') == 2
    form = read("partials/_log_completion_modal.html")
    assert "completionFormSaved();" in form and "'/completions/' + ds.completionId + '/detail'" in form
    saved = form[form.index("function completionFormSaved(") :]
    assert "htmx.ajax('GET', pane.url" in saved[: saved.index("\n}\n")]

    js = open("frontend/static/js/app.js").read()
    assert "addEventListener('show.bs.modal'" in js and "t.deactivate()" in js
    assert "addEventListener('hidden.bs.modal'" in js and "t.activate()" in js


def test_import_preview_fetches_missing_art_on_a_fresh_open(client, db_session):
    """The import pane is the library pane with a candidate, but its route
    hard-coded fresh_open=False, so an imported game with no art opened bare
    and stayed that way. A user-initiated open now fetches like the library's
    -- reloading as the import preview and refreshing the import row."""
    token = _signup_and_login(client)
    user = db_session.query(models.User).filter_by(api_token=token).first()
    user.steamgriddb_api_key = "sgdb-key"
    entry = _add_game(db_session, user, title="Bare Game")
    cand = models.ImportCandidate(user_id=user.id, raw_title="Bare Game", raw_platform="Steam", library_entry_id=entry.id)
    cand.status, cand.proposed_action = "pending", "add_to_existing"
    db_session.add(cand)
    db_session.commit()
    hx = {"HX-Request": "true"}

    r = client.get(f"/tools/import/{cand.id}/preview?fresh_open=1", headers=hx)
    assert r.status_code == 200
    body = r.text
    assert f"/library/entries/{entry.id}/auto-fetch-grid?orientation=h" in body
    assert f"/library/entries/{entry.id}/auto-fetch-hero" in body
    assert f"'/tools/import/{cand.id}/preview?fresh_open=true', {{target: '#import-preview-content'" in body
    assert f"cgtImportRowThumb({cand.id}," in body
    assert f"#library-entry-{entry.id}" not in body, "no library tile on the import page"

    # The pane's own reloads (no fresh_open) never fetch, as in the library.
    r = client.get(f"/tools/import/{cand.id}/preview", headers=hx)
    assert "auto-fetch-grid" not in r.text and "auto-fetch-hero" not in r.text

    # The library pane is unchanged.
    r = client.get(f"/library/entries/{entry.id}/detail?fresh_open=1", headers=hx)
    assert f"'/library/entries/{entry.id}/detail?fresh_open=true', {{target: '#library-detail-content'" in r.text
    assert f"#library-entry-{entry.id}" in r.text and "cgtImportRowThumb" not in r.text

    from backend.pages_common import TEMPLATES_DIR

    page = open(TEMPLATES_DIR + "/import_review.html").read()
    assert "'/tools/import/' + candidateId + '/preview?fresh_open=1'" in page
    assert "window.cgtImportRowThumb = function(candidateId, url)" in page


@pytest.mark.parametrize("page", ["library", "completions"])
def test_grid_script_knows_the_remembered_view(client, page):
    """A plain visit takes its view from the cookie, with nothing in the URL.
    The size slider has to follow what was rendered, or horizontal covers get
    the vertical ones' size and range."""
    _signup_and_login(client)
    client.cookies.set(f"cgt-{page}-view-mode", "grid_h")
    assert 'var viewMode = "grid_h";' in client.get(f"/{page}").text


def test_artwork_actions_have_their_own_menu(client, db_session):
    """Both panes: Find and Reset are under Artwork, which is left out when it would be empty."""
    _signup_and_login(client)
    user = db_session.query(models.User).first()
    entry = _add_game(db_session, user)
    done = models.Completion(user_id=user.id, library_entry_id=entry.id, completed_at=datetime.date(2024, 1, 1))
    db_session.add(done)
    db_session.commit()
    panes = (f"/library/entries/{entry.id}/detail", f"/completions/{done.id}/detail")

    def artwork_menu(url):
        found = re.search(r"</span>Artwork</a>\s*<ul[^>]*>(.*?)</ul>", client.get(url, headers={"HX-Request": "true"}).text, re.S)
        return re.findall(r"(?:Find|Reset) [a-z ]+[a-z]", found[1]) if found else None

    assert [artwork_menu(url) for url in panes] == [None, None]

    db_session.add(
        models.UserArtwork(user_id=user.id, entry_id=entry.id, artwork_type="logo", source="sgdb", url="https://example.com/l.png")
    )
    db_session.commit()
    assert [artwork_menu(url) for url in panes] == [["Reset logo"]] * 2, "still there without a SteamGridDB key"

    user.steamgriddb_api_key = "key"
    db_session.commit()
    find = ["Find vertical cover", "Find horizontal cover", "Find hero image", "Find logo"]
    assert [artwork_menu(url) for url in panes] == [[*find, "Reset logo"]] * 2


def test_library_rows_hold_a_place_for_a_missing_picture(client, db_session):
    token = _signup_and_login(client)
    user = db_session.query(models.User).filter_by(api_token=token).first()
    _add_game(db_session, user, title="No Picture Here")
    db_session.commit()
    rows = client.get("/library?view_mode=list", headers={"HX-Request": "true"}).text
    assert '<div class="cgt-list-row-thumb cgt-list-row-thumb--empty"></div>' in rows


def test_completion_logged_from_a_games_pane(client, db_session):
    token = _signup_and_login(client)
    user = db_session.query(models.User).filter_by(api_token=token).first()
    game, box = _add_game(db_session, user, title="Contra"), _add_game(db_session, user, title="Contra Anniversary Collection")
    box.release.game.is_collection = True
    db_session.commit()
    pane = client.get(f"/library/entries/{game.id}/detail").text
    assert 'data-label="Contra (Steam)">Log Completion</a>' in pane
    assert "Log Completion" not in client.get(f"/library/entries/{box.id}/detail").text
    for page in ("/library", "/tools/match-review", "/completions"):
        html = client.get(page).text
        for popup in ("logCompletionModal", "editEntryModal", "addGameModal", "platform-suggestions"):
            assert html.count(f'id="{popup}"') == 1, f"{popup} on {page}"
    form = {"library_entry_id": game.id, "completed_at": "2026-12-29", "playthroughs": "2", "view_mode": "none"}
    assert client.post("/completions/log", data=form).status_code == 204
    done = db_session.query(models.Completion).one()
    assert (done.library_entry_id, done.playthroughs) == (game.id, "2")
    changed = client.post("/completions/log", data={**form, "playthroughs": "3", "completion_id": done.id})
    assert changed.status_code == 204 and "HX-Retarget" not in changed.headers
    assert "December 29, 2026" in client.get(f"/library/entries/{game.id}/detail").text
