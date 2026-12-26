# pyright: reportOptionalSubscript=false, reportOptionalMemberAccess=false
"""PSN crawl + snapshot tests (PR 1 of #135 — no library writes yet)."""

import json
import re
from unittest.mock import MagicMock, patch

import httpx
import pytest

from backend import models, psn


def _purchased(name, title_id, platform="PS5", membership="NONE", product_id=None):
    return {
        "name": name,
        "titleId": title_id,
        "productId": product_id or f"UP0000-{title_id}-{name[:10].upper().replace(' ', '')}",
        "platform": platform,
        "isActive": True,
        "membership": membership,
    }


# ─── merge_library ─────────────────────────────────────────────────────────


def test_merge_joins_by_title_id_and_by_normalized_name():
    purchased = [_purchased("Stellar Blade", "PPSA01234_00")]
    titles = [
        # id-joins via titleId
        {
            "npCommunicationId": "NPWR001_00",
            "titleId": "PPSA01234_00",
            "trophyTitleName": "Stellar Blade",
            "trophyTitlePlatform": "PS5",
            "progress": 100,
        },
        # no shared id — name+platform join (Roman numeral normalization)
        {"npCommunicationId": "NPWR002_00", "trophyTitleName": "Final Fantasy VII", "trophyTitlePlatform": "PS4", "progress": 10},
    ]
    purchased.append(_purchased("FINAL FANTASY 7", "CUSA00552_00", platform="PS4"))
    played = [
        {"titleId": "PPSA01234_00", "name": "Stellar Blade", "category": "ps5_native_game", "playCount": 3, "playDuration": "PT30H"},
    ]
    result = psn.merge_library(purchased, titles, played)
    merged = {m["normalizedName"]: m for m in result["merged"]}
    assert len(result["merged"]) == 2
    sb = merged["stellarblade"]
    assert sb["npCommunicationId"] == "NPWR001_00"
    assert sb["playCount"] == 3
    assert set(sb["sources"]) == {"purchased", "titles", "played"}
    ff = merged["finalfantasy7"]
    assert ff["titleId"] == "CUSA00552_00"
    assert ff["npCommunicationId"] == "NPWR002_00"


def test_a_bonus_product_does_not_swallow_the_game_it_came_with():
    """Real shapes from the 2026-08-11 crawl (#180).

    concept.titleIds lists every SKU Sony shipped for a concept — 37 of them for
    ELDEN RING, including CUSA30022_00, which belongs to the "ELDEN RING
    Adventure Guide" pre-order bonus. That guide founded a purchased record, and
    the 140-hour PS5 play record merged into it: the library showed the bonus
    item's name and the real game survived only as an orphaned trophy row.

    The play record is PS5 and the guide is PS4, so platform overlap refuses the
    match and the game keeps its own identity."""
    purchased = [
        _purchased("ELDEN RING Adventure Guide", "CUSA30022_00", platform="PS4", product_id="UP0700-PPSA04610_00-EREPBONUSSET0000")
    ]
    titles = [
        {
            "npCommunicationId": "NPWR25067_00",
            "trophyTitleName": "ELDEN RING™",
            "trophyTitlePlatform": "PS5",
            "progress": 100,
        }
    ]
    played = [
        {
            "titleId": "PPSA04610_00",
            "name": "ELDEN RING",
            "category": "ps5_native_game",
            "playDuration": "PT140H52M31S",
            "concept": {"titleIds": ["CUSA30022_00", "PPSA04610_00", "CUSA18746_00"]},
        }
    ]
    merged = {m["normalizedName"]: m for m in psn.merge_library(purchased, titles, played)["merged"]}

    # The guide is now dropped outright by the BONUSSET marker, so it is not
    # even a record to absorb anything. Belt and braces: the platform guard
    # below is what protects the case where a non-game slips the filter, which
    # is how this one got through for weeks.
    assert "eldenringadventureguide" not in merged, "a pre-order bonus is not a game"

    game = merged["eldenring"]
    assert game["playDuration"] == "PT140H52M31S"
    assert game["npCommunicationId"] == "NPWR25067_00", "the trophy set belongs to the game, not the guide"


def test_merge_name_join_respects_platform_guard():
    purchased = [_purchased("Resident Evil 4", "PPSA100_00", platform="PS5")]
    titles = [{"npCommunicationId": "NPWR900_00", "trophyTitleName": "Resident Evil 4", "trophyTitlePlatform": "PS4", "progress": 50}]
    result = psn.merge_library(purchased, titles, [])
    # PS4 trophy set must NOT merge onto the PS5 purchase — separate items.
    assert len(result["merged"]) == 2


def test_merge_filters_demos_and_media_apps():
    purchased = [
        _purchased("Real Game", "PPSA200_00"),
        _purchased("Cool Game Demo", "PPSA201_00"),
        _purchased("Sneaky", "PPSA202_00", product_id="UP0000-PPSA202_00-COOLDEMO3"),
    ]
    played = [
        {"titleId": "PPSA300_00", "name": "SONY PICTURES CORE", "category": "ps5_web_based_media_app", "playCount": 2},
        {"titleId": "PPSA200_00", "name": "Real Game", "category": "ps5_native_game", "playCount": 1},
    ]
    result = psn.merge_library(purchased, [], played)
    names = [m["name"] for m in result["merged"]]
    assert names == ["Real Game"]
    assert result["filtered"]["non_game_purchased"] == 2
    assert result["filtered"]["media_apps_played"] == 1


def test_merge_trophy_only_history_survives():
    """PS3/Vita-era games exist only in the trophy list — they must come
    through as their own items (the match-review overlap set)."""
    titles = [{"npCommunicationId": "NPWR555_00", "trophyTitleName": "Demon's Souls", "trophyTitlePlatform": "PS3", "progress": 40}]
    result = psn.merge_library([], titles, [])
    assert len(result["merged"]) == 1
    item = result["merged"][0]
    assert item["npCommunicationId"] == "NPWR555_00"
    assert psn.external_id_for(item) == "NPWR555_00"


def test_merge_accumulates_all_play_categories():
    """A game played both natively and on PC keeps BOTH categories, so it isn't
    mistaken for a PC copy (Spider-Man 2: 28h PS5 + a 37min PC touch)."""
    titles = [{"npCommunicationId": "NPWR700_00", "trophyTitleName": "Cross Play Game", "trophyTitlePlatform": "PS5,PSPC", "progress": 50}]
    played = [
        {"npCommunicationId": "NPWR700_00", "name": "Cross Play Game", "category": "ps5_native_game", "playDuration": "PT28H"},
        {"npCommunicationId": "NPWR700_00", "name": "Cross Play Game", "category": "pspc_game", "playDuration": "PT37M"},
    ]
    item = psn.merge_library([], titles, played)["merged"][0]
    assert item["playCategories"] == ["ps5_native_game", "pspc_game"]
    assert psn.is_pc_copy(item) is False


def test_is_pc_copy_uses_evidence_not_sonys_platform_string():
    """Sony is not consistent here: Stellar Blade came back PSPC-only while the
    Until Dawn remake came back "PS5,PSPC" for the identical situation — a game
    owned on Steam, played on PC, never owned on a PlayStation. Requiring the
    set to be PC-ONLY missed the second one and minted a phantom PS5 entry.

    The test is: mentions PSPC and there is no PlayStation-side evidence — no
    purchase, no native play time. The Steam library is NOT required. Requiring
    it made the answer depend on whether Steam happened to be synced yet, which
    minted a phantom PS5 entry for MARVEL Tokon."""
    titles = [{"npCommunicationId": "NPWR701_00", "trophyTitleName": "PC Only Game", "trophyTitlePlatform": "PS5,PSPC", "progress": 100}]
    played = [{"npCommunicationId": "NPWR701_00", "name": "PC Only Game", "category": "pspc_game", "playDuration": "PT80H"}]
    item = psn.merge_library([], titles, played)["merged"][0]
    assert item["playCategories"] == ["pspc_game"]
    assert psn.is_pc_copy(item) is True

    # The Until Dawn shape: trophy-only, no play record at all, PS5,PSPC.
    # 100% trophies prove it was PLAYED, never on which platform — so trophies
    # alone must not save it from the skip.
    remake = psn.merge_library(
        [],
        [{"npCommunicationId": "NPWR37139_00", "trophyTitleName": "PC Only Game", "trophyTitlePlatform": "PS5,PSPC", "progress": 100}],
        [],
    )["merged"][0]
    assert psn.is_pc_copy(remake) is True

    # A real purchase is PlayStation-side evidence; keep it.
    assert psn.is_pc_copy({**remake, "sources": ["purchased", "titles"]}) is False
    # No PSPC anywhere → never in scope.
    assert psn.is_pc_copy({"platform": "PS5", "sources": ["purchased"]}) is False
    # Conflicting evidence — played on PC AND natively — means a PlayStation
    # copy exists, so this is not merely the PC one.
    both = psn.merge_library(
        [],
        [{"npCommunicationId": "NPWR702_00", "trophyTitleName": "Both Ways", "trophyTitlePlatform": "PS5,PSPC"}],
        [
            {"npCommunicationId": "NPWR702_00", "name": "Both Ways", "category": "pspc_game", "playDuration": "PT10H"},
            {"npCommunicationId": "NPWR702_00", "name": "Both Ways", "category": "ps5_native_game", "playDuration": "PT5H"},
        ],
    )["merged"][0]
    assert psn.is_pc_copy(both) is False


def test_exchange_npsso_expired_raises_typed_error():
    resp = MagicMock()
    resp.headers = {"location": "https://ca.account.sony.com/error"}
    with patch("backend.psn.httpx.get", return_value=resp):
        try:
            psn._exchange_npsso("dead-token")
            raise AssertionError("expected PsnNpssoExpiredError")
        except psn.PsnNpssoExpiredError:
            pass


def test_fetch_played_follows_next_offset():
    pages = [
        {"titles": [{"titleId": f"T{i}"} for i in range(10)], "totalItemCount": 12, "nextOffset": 10},
        {"titles": [{"titleId": "T10"}, {"titleId": "T11"}], "totalItemCount": 12, "nextOffset": None},
    ]
    with patch("backend.psn._bearer_get", side_effect=pages):
        titles, total = psn._fetch_played("tok", "acct")
    assert len(titles) == 12
    assert total == 12


def test_exchange_npsso_posts_the_extracted_code():
    """Regression: Sony's redirect is '…redirect/?code=…' — JS URLSearchParams
    strips the leading '?', Python's parsers don't. The original port looked
    up 'code' but had parsed '?code', POSTed an empty code, and Sony 400'd."""
    authorize = MagicMock()
    authorize.headers = {"location": "com.scee.psxandroid.scecompcall://redirect/?code=v3.SECRETCODE&cid=abc123"}
    token = MagicMock()
    token.json.return_value = {"access_token": "jwt-token-here"}
    token.raise_for_status.return_value = None
    with patch("backend.psn.httpx.get", return_value=authorize), patch("backend.psn.httpx.post", return_value=token) as mocked_post:
        result = psn._exchange_npsso("valid-npsso")
    assert result == "jwt-token-here"
    assert mocked_post.call_args.kwargs["data"]["code"] == "v3.SECRETCODE"


def test_fetch_trophy_titles_pages_until_reported_total():
    pages = [
        {"trophyTitles": [{"npCommunicationId": f"N{i}"} for i in range(100)], "totalItemCount": 150},
        {"trophyTitles": [{"npCommunicationId": f"N{i}"} for i in range(100, 150)], "totalItemCount": 150},
    ]
    with patch("backend.psn._bearer_get", side_effect=pages):
        titles, total = psn._fetch_trophy_titles("tok", "acct")
    assert len(titles) == 150
    assert total == 150


# ─── endpoints ─────────────────────────────────────────────────────────────


def _signup_and_login(client, username="testuser", password="testpass"):
    client.post("/signup", data={"username": username, "password": password, "password_confirm": password})
    r = client.post("/login", data={"username": username, "password": password}, follow_redirects=False)
    client.cookies.set("session", r.cookies["session"])
    return r.cookies["session"]


def test_sync_requires_credentials(client, db_session):
    token = _signup_and_login(client)
    r = client.post("/integrations/psn/sync")
    assert r.status_code == 422
    assert b"NPSSO" in r.content

    # A token alone is enough: the Online ID is resolved from it, not typed.
    user = db_session.query(models.User).filter_by(api_token=token).first()
    user.psn_npsso = "x" * 64
    db_session.commit()
    r = client.post("/integrations/psn/sync")
    assert r.status_code == 200


def test_snapshot_report_empty_state(client):
    _signup_and_login(client)
    r = client.get("/integrations/psn/snapshot-report")
    assert r.status_code == 200
    assert b"No sync yet" in r.content


def test_snapshot_report_renders_counts(client, db_session):
    """Crawl telemetry is stored on the user, not read back out of the dump
    file — a restored database and the page can no longer disagree (#157)."""
    token = _signup_and_login(client)
    user = db_session.query(models.User).filter_by(api_token=token).first()
    user.psn_last_sync_report = {
        "totals": {
            "purchased_fetched": 713,
            "trophy_fetched": 150,
            "trophy_reported": 150,
            "played_fetched": 147,
            "played_reported": 147,
        },
        "merged_total": 731,
        "filtered": {"non_game_purchased": 5, "non_game_titles": 1, "media_apps_played": 3, "non_game_played": 0},
        "membership": {"NONE": 650, "PS_PLUS": 63},
        "platforms": {"PS5": 400, "PS4": 300, "PS3": 31},
        "unresolvable_platforms": [],
        "no_external_id": 0,
        "already_imported": 0,
        "new": 731,
        "sample": [{"name": "Stellar Blade", "platform": "PS5", "sources": ["purchased", "titles"]}],
    }
    db_session.commit()

    r = client.get("/integrations/psn/snapshot-report")
    assert r.status_code == 200
    # WKWebView (the desktop shell) heuristically caches header-less GETs —
    # a stale cached report is invisible-bug territory in a no-reload WebView.
    assert r.headers["cache-control"] == "no-store"
    assert b"731" in r.content
    assert b"PS_PLUS" in r.content
    assert b"Stellar Blade" in r.content
    assert b"147" in r.content
    # The Unresolvable line is gone: it named a bucket ("unknown") rather than
    # saying what happened, and read as games being thrown away when they
    # were played-only rows waiting in their own review tab.
    user.psn_last_sync_report = {**user.psn_last_sync_report, "unresolvable_platforms": ["unknown"]}
    db_session.commit()
    body = client.get("/integrations/psn/snapshot-report").text
    assert "Unresolvable" not in body and "skipped at import unless resolved" not in body


def test_psn_page_shows_fetch_button_when_token_saved(client, db_session):
    token = _signup_and_login(client)
    user = db_session.query(models.User).filter_by(api_token=token).first()
    user.psn_npsso = "x" * 64
    user.psn_online_id = "tester"
    db_session.commit()
    r = client.get("/integrations/psn")
    assert b"Sync library" in r.content
    assert b"/integrations/psn/sync" in r.content


def test_psn_page_has_one_sync_button_and_no_follow_up_buttons(client, db_session):
    """Store metadata and trophies are chained after every sync and self-gate,
    so a button for either is a development control. Sync is what "go get my
    data" means; the page offers that and the token test, nothing else."""
    token = _signup_and_login(client)
    user = db_session.query(models.User).filter_by(api_token=token).first()
    user.psn_npsso, user.psn_online_id = "x" * 64, "tester"
    db_session.commit()
    page = client.get("/integrations/psn").content
    assert page.count(b'hx-post="/integrations/psn/sync"') == 1
    assert b"/integrations/psn/test-token" in page
    assert b"refresh-store-metadata" not in page and b"/psn/trophies" not in page
    # No manual token paste: the desktop sign-in is the only way in, and the
    # token field is hidden plumbing for it.
    assert b'type="hidden" name="psn_npsso"' in page and b'type="password"' not in page
    # Signed in: say who, and offer no sign-in -- an expired token is
    # re-captured by the shell when a sync trips on it. No ID field either;
    # the token says who it belongs to.
    assert b'<div class="cgt-tool-card__body fw-semibold">tester</div>' in page
    # The three cards are the Tools page's tiles, in its grid.
    assert page.count(b'<div class="cgt-tool-card"') + page.count(b'<div class="cgt-tool-card ') == 3
    assert b'class="cgt-tool-grid' in page
    assert b"cgtCapturePsnNpsso" not in page and b'name="psn_online_id"' not in page
    assert page.count(b"psn_avatar_url") == 0 and page.count(b"<img") <= 1
    assert client.post("/integrations/psn/refresh-store-metadata").status_code == 404
    assert client.post("/integrations/psn/trophies").status_code == 404


def test_snapshot_report_leads_with_decisions_and_folds_the_telemetry(client, db_session):
    token = _signup_and_login(client)
    user = db_session.query(models.User).filter_by(api_token=token).first()
    user.psn_npsso, user.psn_online_id = "n" * 64, "dude"
    user.psn_last_sync_report = _report_fixture()
    db_session.commit()
    _seed_review(
        db_session,
        user,
        [{"npCommunicationId": "NPWR_F_00", "name": "Cross", "displayName": "Cross", "platform": "PS3,PSVITA", "sources": ["titles"]}],
    )
    body = client.get("/integrations/psn/snapshot-report").content
    assert b"Last sync report" in body and b"Merged games" in body
    assert body.index(b"<details") < body.index(b"Merged games"), "the crawl telemetry is collapsed"
    # Review is its own block with the same shape as Sync -- stat row, a
    # line, one button -- swapped out-of-band beside Sync rather than nested
    # inside the report.
    assert b'id="psn-review-card" hx-swap-oob="true"' in body
    assert b'class="btn btn-primary btn-sm">Open review' in body
    assert b"cgt-tool-stat--yellow" in body and b'<div class="cgt-tool-stat__value">1</div>' in body


# ─── avatar (#171) ─────────────────────────────────────────────────────────


def test_largest_avatar_url_picks_biggest():
    urls = {"avatars": [{"size": "m", "url": "m.png"}, {"size": "xl", "url": "xl.png"}, {"size": "s", "url": "s.png"}]}
    assert psn._largest_avatar_url(urls) == "xl.png"
    assert psn._largest_avatar_url({}) is None
    assert psn._largest_avatar_url({"avatars": []}) is None


def _jwt(claims: dict) -> str:
    import base64
    import json

    seg = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
    return f"eyJhbGciOiJub25lIn0.{seg}.sig"


def test_whoami_reads_the_account_off_the_token_and_asks_for_the_name():
    """The access token is a JWT carrying account_id (verified live
    2026-09-14); the profile endpoint by that id returns onlineId and
    avatars. "me" is not accepted on that path -- it 400s."""
    tok = _jwt({"account_id": "2102440000000000000", "iss": "https://auth.account.sony.com/"})
    prof = {"onlineId": "corrosivefrost", "isMe": True, "avatars": [{"size": "l", "url": "l.png"}, {"size": "xl", "url": "xl.png"}]}
    with patch("backend.psn._bearer_get", return_value=prof) as m:
        assert psn._whoami(tok) == ("2102440000000000000", "corrosivefrost", "xl.png")
    assert m.call_args.args[1].endswith("/users/2102440000000000000/profiles")
    with pytest.raises(ValueError):
        psn._account_id_from_token("not-a-jwt")


def test_refresh_avatar_stores_url_on_user(db_session):
    user = models.User(name="a", username="a", password_hash="x", api_token="t", psn_npsso="n" * 64, psn_online_id="dude")
    db_session.add(user)
    db_session.commit()
    prof = {"onlineId": "dude", "avatars": [{"size": "xl", "url": "doom.png"}]}
    tok = _jwt({"account_id": "123"})
    with patch("backend.psn._exchange_npsso", return_value=tok), patch("backend.psn._bearer_get", return_value=prof):
        assert psn.refresh_avatar(db_session, user) == "doom.png"
    assert user.psn_avatar_url == "doom.png"


def test_test_token_refreshes_avatar(client, db_session):
    token = _signup_and_login(client)
    user = db_session.query(models.User).filter_by(api_token=token).first()
    user.psn_npsso = "n" * 64
    user.psn_online_id = "dude"
    db_session.commit()
    prof = {"onlineId": "dude", "avatars": [{"size": "xl", "url": "doom.png"}]}
    tok = _jwt({"account_id": "123"})
    with patch("backend.psn._exchange_npsso", return_value=tok), patch("backend.psn._bearer_get", return_value=prof):
        r = client.post("/integrations/psn/test-token")
    assert r.status_code == 200
    assert r.headers.get("HX-Refresh") == "true"
    db_session.refresh(user)
    assert user.psn_avatar_url == "doom.png"


def test_online_id_is_resolved_from_the_token_when_missing(client, db_session, monkeypatch):
    """The sign-in yields a token and nothing else. Who it belongs to used to
    come from a text field the user filled by hand; now Sony is asked."""
    token = _signup_and_login(client)
    user = db_session.query(models.User).filter_by(api_token=token).first()
    user.psn_npsso = "n" * 64  # no online id
    db_session.commit()
    monkeypatch.setattr(psn, "_exchange_npsso", lambda npsso: "tok")
    monkeypatch.setattr(psn, "_whoami", lambda tok: ("acct-1", "corrosivefrost", "https://a/corrosivefrost.png"))

    r = client.post("/integrations/psn/test-token")
    assert r.status_code == 200 and b"valid" in r.content
    db_session.refresh(user)
    assert user.psn_online_id == "corrosivefrost"
    assert user.psn_avatar_url == "https://a/corrosivefrost.png"


def test_sign_in_resolves_who_the_token_belongs_to(client, db_session, monkeypatch):
    """The capture posts the token with no Online ID. The save resolves it
    and says so; a new token forgets the old name rather than assuming the
    same person signed in."""
    token = _signup_and_login(client)
    user = db_session.query(models.User).filter_by(api_token=token).first()
    user.psn_online_id = "someone_else"
    db_session.commit()
    monkeypatch.setattr(psn, "_exchange_npsso", lambda npsso: "tok")
    monkeypatch.setattr(psn, "_whoami", lambda tok: ("acct-1", "corrosivefrost", None))

    r = client.post("/integrations/psn/credentials", data={"psn_online_id": "", "psn_npsso": "n" * 64})
    assert b"Signed in to PlayStation as corrosivefrost" in r.content
    db_session.refresh(user)
    assert user.psn_online_id == "corrosivefrost"

    # Sony not answering does not lose the sign-in: the token is kept, the
    # name is blank, and the sync resolves it on its next run.
    def boom(tok):
        raise ValueError("nope")

    monkeypatch.setattr(psn, "_whoami", boom)
    r = client.post("/integrations/psn/credentials", data={"psn_online_id": "", "psn_npsso": "m" * 64})
    assert b"did not say who it belongs to" in r.content
    db_session.refresh(user)
    assert user.psn_npsso == "m" * 64 and user.psn_online_id is None


def test_clearing_npsso_clears_avatar(client, db_session):
    token = _signup_and_login(client)
    user = db_session.query(models.User).filter_by(api_token=token).first()
    user.psn_npsso = "n" * 64
    user.psn_online_id = "dude"
    user.psn_avatar_url = "doom.png"
    db_session.commit()
    client.post("/integrations/psn/credentials", data={"psn_online_id": "dude", "psn_npsso": ""})
    db_session.refresh(user)
    assert user.psn_avatar_url is None


def test_psn_avatar_shows_on_card_and_page(client, db_session):
    token = _signup_and_login(client)
    user = db_session.query(models.User).filter_by(api_token=token).first()
    user.psn_npsso = "n" * 64
    user.psn_online_id = "corrosivefrost"
    user.psn_avatar_url = "https://cdn.example/doom.png"
    db_session.commit()
    assert b"https://cdn.example/doom.png" in client.get("/tools").content
    assert b"https://cdn.example/doom.png" in client.get("/integrations/psn").content


# ─── import (PR 2) ─────────────────────────────────────────────────────────


def _seed_platforms(db):
    rows = [
        models.Platform(name="PS5", display_name="PlayStation 5"),
        models.Platform(name="PS4", display_name="PlayStation 4"),
        models.Platform(name="PS3", display_name="PlayStation 3"),
    ]
    db.add_all(rows)
    db.commit()
    return {r.name: r for r in rows}


def _user(db, name="u"):
    u = models.User(name=name, username=name, password_hash="x", api_token=f"{name}-tok", psn_npsso="n" * 64, psn_online_id="dude")
    db.add(u)
    db.commit()
    return u


def _report_fixture(merged_total=1):
    return {
        "totals": {
            "purchased_fetched": 0,
            "trophy_fetched": merged_total,
            "trophy_reported": merged_total,
            "played_fetched": 0,
            "played_reported": 0,
        },
        "merged_total": merged_total,
        "filtered": {"non_game_purchased": 0, "non_game_titles": 0, "media_apps_played": 0, "non_game_played": 0},
        "membership": {},
        "platforms": {},
        "unresolvable_platforms": [],
        "no_external_id": 0,
        "already_imported": 0,
        "new": merged_total,
        "sample": [],
    }


def _seed_review(db, user, merged, kind="cross_play"):
    """Create review rows the way a sync would, without crawling.

    Review state lives in psn_review_candidates now, not in the crawl dump —
    seeding the file would test nothing the app reads (#157).
    """
    for item in merged:
        psn._upsert_review_candidate(db, user, item, kind)
    db.commit()


def test_duration_to_minutes():
    assert psn.duration_to_minutes("PT30H23M7S") == 1823
    assert psn.duration_to_minutes("PT2M16S") == 2
    assert psn.duration_to_minutes("PT7S") == 0
    assert psn.duration_to_minutes(None) is None
    assert psn.duration_to_minutes("garbage") is None


def test_import_snapshot_creates_rows_and_chains_scan(db_session, monkeypatch, tmp_path):
    _seed_platforms(db_session)
    user = models.User(name="t", username="t", password_hash="x", api_token="tok")
    db_session.add(user)
    db_session.commit()

    # A manual entry that overlaps a PSN title — must surface via the chained scan.
    manual_game = models.Game(title="Stellar Blade")
    db_session.add(manual_game)
    db_session.flush()
    ps5_id = models.resolve_platform_id(db_session, "PS5")
    manual_release = models.GameRelease(game_id=manual_game.id, platform="PS5", platform_id=ps5_id, source="manual")
    db_session.add(manual_release)
    db_session.flush()
    db_session.add(models.UserLibraryEntry(user_id=user.id, release_id=manual_release.id, import_source="manual"))
    db_session.commit()

    merged = [
        {  # purchased + trophy + played, PS_PLUS
            "titleId": "PPSA01234_00",
            "npCommunicationId": "NPWR001_00",
            "name": "Stellar Blade",
            "displayName": "Stellar Blade",
            "normalizedName": "stellarblade",
            "platform": "PS5",
            "membership": "PS_PLUS",
            "playDuration": "PT10H30M",
            "lastPlayed": "2026-07-01T12:00:00.000000Z",
            "sources": ["purchased", "titles", "played"],
            "trophies": {"bronze": 1},
        },
        {  # trophy-only PS3 history
            "npCommunicationId": "NPWR555_00",
            "name": "Demon's Souls",
            "displayName": "Demon's Souls",
            "normalizedName": "demonssouls",
            "platform": "PS3",
            "sources": ["titles"],
        },
        {  # played-only — must NOT import
            "titleId": "CUSA14394_00",
            "name": "RESIDENT EVIL 2",
            "displayName": "RESIDENT EVIL 2",
            "category": "ps4_game",
            "service": "none_purchased",
            "playDuration": "PT1M9S",
            "sources": ["played"],
        },
        {  # unresolvable platform — skipped + counted
            "titleId": "WEIRD01_00",
            "name": "Mystery Thing",
            "displayName": "Mystery Thing",
            "platform": "WEIRDPLAT",
            "sources": ["purchased"],
        },
    ]
    _seed_review(db_session, user, merged)

    result = psn.import_merged(db_session, user, merged)
    # Stellar Blade imports (it has a titleId). Demon's Souls is trophy-only,
    # so its name came from a trophy set and it waits for review instead (#180).
    assert result["added"] == 1
    assert result["played_only_pending"] == 1
    assert result["skipped_no_platform"] == 1
    assert result["match_candidates"] >= 1  # Stellar Blade overlap queued

    sb = db_session.query(models.GameRelease).filter_by(source="psn", external_id="PPSA01234_00").one()
    assert sb.platform_id == ps5_id
    assert sb.raw_data["membership"] == "PS_PLUS"
    entry = db_session.query(models.UserLibraryEntry).filter_by(release_id=sb.id).one()
    assert entry.import_source == "psn_import"
    assert entry.playtime_minutes == 630
    assert entry.last_played_at is not None
    # No artwork rows by design — SGDB is the art source.
    assert db_session.query(models.GameArtwork).filter_by(release_id=sb.id).count() == 0

    assert db_session.query(models.GameRelease).filter_by(source="psn", external_id="NPWR555_00").count() == 0
    held = db_session.query(models.PsnReviewCandidate).filter_by(external_id="NPWR555_00").one()
    assert held.kind == "title_fix" and held.status == "pending"

    # Played-only stayed out.
    assert db_session.query(models.GameRelease).filter_by(source="psn", external_id="CUSA14394_00").count() == 0

    # Idempotent re-run: no new rows.
    result2 = psn.import_merged(db_session, user, merged)
    assert result2["added"] == 0
    assert result2["updated"] == 1
    assert db_session.query(models.GameRelease).filter_by(source="psn").count() == 1


def test_import_skips_pc_copies_whether_or_not_steam_is_synced(db_session, monkeypatch, tmp_path):
    """A pspc (PC) game that's already a Steam entry is the same copy surfacing
    through PSN's PC integration — skip it instead of minting a phantom PS entry.
    A pspc game NOT in Steam still imports; a natively-played game always does."""
    _seed_platforms(db_session)
    user = models.User(name="t", username="t", password_hash="x", api_token="tok")
    db_session.add(user)
    db_session.commit()

    # Existing Steam entry — note the trademark glyph, which normalizes away.
    steam_game = models.Game(title="Stellar Blade™")
    db_session.add(steam_game)
    db_session.flush()
    steam_release = models.GameRelease(game_id=steam_game.id, platform="Steam", source="steam", external_id="3489700")
    db_session.add(steam_release)
    db_session.flush()
    db_session.add(models.UserLibraryEntry(user_id=user.id, release_id=steam_release.id, import_source="steam_import"))
    db_session.commit()

    merged = [
        {  # pspc-only + has a Steam entry → skipped
            "npCommunicationId": "NPWR37356_00",
            "name": "Stellar Blade",
            "displayName": "Stellar Blade",
            "normalizedName": "stellarblade",
            "platform": "PS5,PSPC",
            "playCategories": ["pspc_game"],
            "category": "pspc_game",
            "sources": ["titles", "played"],
        },
        {  # pspc-only but NOT in Steam → still imports (as its resolved platform)
            "npCommunicationId": "NPWR90001_00",
            "name": "Some PC Game",
            "displayName": "Some PC Game",
            "normalizedName": "somepcgame",
            "platform": "PS5,PSPC",
            "playCategories": ["pspc_game"],
            "category": "pspc_game",
            "sources": ["titles", "played"],
        },
        {  # native PS5 play → imports even though a Steam entry exists
            "titleId": "PPSA03016_00",
            "name": "Stellar Blade",
            "displayName": "Stellar Blade",
            "normalizedName": "stellarblade",
            "platform": "PS5",
            "playCategories": ["ps5_native_game"],
            "category": "ps5_native_game",
            "sources": ["purchased", "titles", "played"],
        },
    ]
    _seed_review(db_session, user, merged)

    result = psn.import_merged(db_session, user, merged)
    # BOTH pspc-only rows are skipped now. Requiring the game to be in the Steam
    # library made the answer depend on whether Steam happened to be synced yet
    # — which minted a phantom PS5 entry for MARVEL Tokon. With no purchase and
    # no native play there is no PlayStation copy to have an opinion about.
    assert result["skipped_pc_dupe"] == 2
    # Skipped as an ENTRY, not as a trophy set: the Stellar Blade set is
    # recorded against the Steam copy it was earned on, the one with no Steam
    # copy is left for a later sync.
    assert (result["pc_set_attached"], result["pc_set_unmatched"]) == (1, 1)
    assert (steam_release.raw_data or {})[psn.PC_SET_KEY]["npCommunicationId"] == "NPWR37356_00"
    assert db_session.query(models.GameRelease).filter_by(source="psn", external_id="NPWR37356_00").count() == 0
    # ...the native PS5 copy imported (it has a titleId)...
    assert db_session.query(models.GameRelease).filter_by(source="psn", external_id="PPSA03016_00").count() == 1
    # The non-Steam PC game is skipped as a PC copy too — no library entry.
    assert db_session.query(models.GameRelease).filter_by(source="psn", external_id="NPWR90001_00").count() == 0


def test_a_pc_copys_trophies_attach_to_the_steam_game_and_the_wrong_set_never_does(db_session, monkeypatch, tmp_path):
    """You earn PSN trophies -- platinum included -- playing the Steam copy of
    a game with PSN's PC integration, so the set has to be recorded even though
    no PlayStation entry should exist for it.

    EXACT titles only, and only for PC copies. Both halves matter: Until Dawn
    ships as a 2015 PS4 game AND a Steam remake with its own set, and a loose
    match would hang the PS4 trophies on the remake."""
    _seed_platforms(db_session)
    user = _user(db_session, "pcset")

    def _steam(title, appid):
        game = models.Game(title=title)
        db_session.add(game)
        db_session.flush()
        rel = models.GameRelease(game_id=game.id, platform="Steam", source="steam", external_id=appid)
        db_session.add(rel)
        db_session.flush()
        db_session.add(models.UserLibraryEntry(user_id=user.id, release_id=rel.id, import_source="steam_import"))
        db_session.commit()
        return rel

    tokon = _steam("MARVEL Tōkon: Fighting Souls", "3787240")
    until_dawn = _steam("Until Dawn™", "2172010")

    merged = [
        {  # the PC copy: PSPC, no purchase, no console play
            "npCommunicationId": "NPWR30000_00",
            "name": "MARVEL Tōkon: Fighting Souls",
            "displayName": "MARVEL Tōkon: Fighting Souls",
            "platform": "PS5,PSPC",
            "playCategories": ["pspc_game"],
            "category": "pspc_game",
            "sources": ["titles", "played"],
            "npServiceName": "trophy2",
            "trophies": {"platinum": 1, "gold": 2, "silver": 0, "bronze": 3},
            "earnedTrophies": {"platinum": 1, "gold": 2, "silver": 0, "bronze": 1},
            "trophyProgress": 70,
        },
        {  # the 2015 PS4 game — same name as the Steam REMAKE, not a PC copy
            "npCommunicationId": "NPWR07290_00",
            "titleId": "CUSA00001_00",
            "name": "Until Dawn",
            "displayName": "Until Dawn",
            "platform": "PS4",
            "playCategories": ["ps4_game"],
            "category": "ps4_game",
            "sources": ["purchased", "titles", "played"],
            "trophies": {"platinum": 1, "gold": 1, "silver": 0, "bronze": 0},
            "earnedTrophies": {"platinum": 1, "gold": 1, "silver": 0, "bronze": 0},
            "trophyProgress": 100,
        },
    ]
    _seed_review(db_session, user, merged)
    result = psn.import_merged(db_session, user, merged)

    assert result["pc_set_attached"] == 1
    db_session.refresh(tokon)
    assert tokon.raw_data[psn.PC_SET_KEY]["npCommunicationId"] == "NPWR30000_00"
    assert psn.trophy_item_of(tokon)["earnedTrophies"]["platinum"] == 1
    # No PlayStation entry was minted for it.
    assert db_session.query(models.GameRelease).filter_by(source="psn", external_id="NPWR30000_00").count() == 0
    # The PS4 game is not a PC copy, so it never reached the matcher -- the
    # Steam remake is untouched and the PS4 game imported as itself.
    db_session.refresh(until_dawn)
    assert psn.trophy_item_of(until_dawn) is None
    assert db_session.query(models.GameRelease).filter_by(source="psn").count() == 1


def test_an_unmatched_pc_set_attaches_on_the_next_sync(db_session, monkeypatch, tmp_path):
    """No Steam copy yet means nothing is written and nothing is queued: the
    pass is idempotent, so a Steam library synced later fixes itself."""
    _seed_platforms(db_session)
    user = _user(db_session, "later")
    merged = [
        {
            "npCommunicationId": "NPWR37356_00",
            "name": "Stellar Blade",
            "displayName": "Stellar Blade",
            "platform": "PSPC",
            "playCategories": ["pspc_game"],
            "category": "pspc_game",
            "sources": ["titles", "played"],
            "trophies": {"platinum": 1, "gold": 0, "silver": 0, "bronze": 0},
            "earnedTrophies": {"platinum": 1, "gold": 0, "silver": 0, "bronze": 0},
            "trophyProgress": 100,
        }
    ]
    _seed_review(db_session, user, merged)
    first = psn.import_merged(db_session, user, merged)
    assert (first["pc_set_attached"], first["pc_set_unmatched"]) == (0, 1)
    assert db_session.query(models.GameRelease).count() == 0

    game = models.Game(title="Stellar Blade™")
    db_session.add(game)
    db_session.flush()
    rel = models.GameRelease(game_id=game.id, platform="Steam", source="steam", external_id="3489700")
    db_session.add(rel)
    db_session.flush()
    db_session.add(models.UserLibraryEntry(user_id=user.id, release_id=rel.id, import_source="steam_import"))
    db_session.commit()

    second = psn.import_merged(db_session, user, merged)
    assert (second["pc_set_attached"], second["pc_set_unmatched"]) == (1, 0)
    db_session.refresh(rel)
    assert psn.trophy_item_of(rel)["npCommunicationId"] == "NPWR37356_00"


def test_a_pc_set_is_fetched_for_the_account_and_shown_on_its_steam_game(db_session, monkeypatch):
    """A game played on Steam earns PSN trophies. They are fetched and kept
    per account like any set; the PC-copy link on the Steam release is what
    makes that Steam entry an owner of the set, so its page can show them."""
    from backend import achievements

    user = _trophy_user(db_session)
    _account_set(db_session, user, "NPWR00950_00", "PS5,PSPC", title="MARVEL Tōkon: Fighting Souls")
    game = models.Game(title="MARVEL Tōkon: Fighting Souls")
    db_session.add(game)
    db_session.flush()
    rel = models.GameRelease(
        game_id=game.id,
        platform="Steam",
        source="steam",
        external_id="3787240",
        raw_data={
            "appid": 3787240,
            psn.PC_SET_KEY: {
                "npCommunicationId": "NPWR00950_00",
                "npServiceName": "trophy2",
                "platform": "PS5,PSPC",
                "trophyLastUpdated": "2026-09-21T00:00:00Z",
            },
        },
    )
    db_session.add(rel)
    db_session.flush()
    entry = models.UserLibraryEntry(user_id=user.id, release_id=rel.id, import_source="steam_import")
    db_session.add(entry)
    db_session.commit()
    calls = _trophy_api(monkeypatch, {"NPWR00950_00": _GOW_SET}, {"NPWR00950_00": _GOW_EARNED})

    out = psn.sync_trophies(db_session, user)

    assert out["fetched"] == 1 and out["earned"] == 1
    assert all(c.endswith("npServiceName=trophy2") for c in calls), "a PC set is a PS5-era set"
    assert _unlocks(db_session, user)["0"].earned is True, "the platinum is on the account"
    assert db_session.query(models.AchievementDefinition).filter_by(source="psn", set_id="NPWR00950_00").count() == 2
    owners = achievements.owners(db_session, user.id, {("psn", "NPWR00950_00")})
    assert [e.id for e in owners[("psn", "NPWR00950_00")]] == [entry.id], "shown on the Steam game"


def test_a_ps5_set_also_played_on_steam_is_shown_on_both_copies(db_session, monkeypatch, tmp_path):
    """Spider-Man 2 has native PS5 play AND PC play: a PlayStation entry is
    imported as usual, and the set is linked to the Steam copy as well. One
    set on the account, two games showing it -- and the totals count it once,
    because the set is recorded once."""
    from backend import achievements

    _seed_platforms(db_session)
    user = _user(db_session, "both")
    game = models.Game(title="Marvel's Spider-Man 2")
    db_session.add(game)
    db_session.flush()
    steam_rel = models.GameRelease(game_id=game.id, platform="Steam", source="steam", external_id="2651280")
    db_session.add(steam_rel)
    db_session.flush()
    steam_entry = models.UserLibraryEntry(user_id=user.id, release_id=steam_rel.id, import_source="steam_import")
    db_session.add(steam_entry)
    db_session.commit()

    item = {
        "npCommunicationId": "NPWR23378_00",
        "titleId": "PPSA01234_00",
        "name": "Marvel's Spider-Man 2",
        "displayName": "Marvel's Spider-Man 2",
        "platform": "PS5,PSPC",
        "playCategories": ["ps5_native_game", "pspc_game"],
        "category": "ps5_native_game",
        "sources": ["played", "titles", "purchased"],
        "trophies": {"platinum": 1, "gold": 2, "silver": 0, "bronze": 0},
        "earnedTrophies": {"platinum": 1, "gold": 2, "silver": 0, "bronze": 0},
        "trophyProgress": 100,
    }
    assert not psn.is_pc_copy(item), "there is PlayStation evidence"
    _seed_review(db_session, user, [item])
    result = psn.import_merged(db_session, user, [item])

    assert result["pc_set_attached"] == 1 and result["skipped_pc_dupe"] == 0
    db_session.refresh(steam_rel)
    assert achievements.trophy_item_of(steam_rel)["npCommunicationId"] == "NPWR23378_00"
    owners = achievements.owners(db_session, user.id, {("psn", "NPWR23378_00")})[("psn", "NPWR23378_00")]
    sources = sorted(e.release.source for e in owners)
    assert "steam" in sources, "the Steam copy shows the set"
    assert sources.count("steam") == 1


def test_recording_sets_takes_the_whole_trophy_profile(db_session):
    """Every set Sony lists is recorded, with its own summary -- a demo, a
    game in review, a PC copy with nothing in the library -- so the totals are
    the profile's. Re-recording updates in place."""
    user = _user(db_session, "profile")
    titles = [
        {
            "npCommunicationId": "NPWR1_00",
            "trophyTitleName": "Stellar Blade",
            "trophyTitlePlatform": "PS5,PSPC",
            "npServiceName": "trophy2",
            "trophySetVersion": "01.00",
            "lastUpdatedDateTime": "2025-06-01T00:00:00Z",
            "definedTrophies": {"platinum": 1, "gold": 2, "silver": 3, "bronze": 4},
            "earnedTrophies": {"platinum": 1, "gold": 2, "silver": 3, "bronze": 4},
            "progress": 100,
        },
        {
            "npCommunicationId": "NPWR2_00",
            "trophyTitleName": "Some Demo",
            "trophyTitlePlatform": "PS4",
            "definedTrophies": {"bronze": 5},
            "earnedTrophies": {"bronze": 1},
            "progress": 20,
        },
        {"trophyTitleName": "no id -- skipped"},
    ]
    assert psn.record_trophy_sets(db_session, user, titles) == 2
    db_session.commit()
    sets = {s.set_id: s for s in db_session.query(models.UserAchievementSet).filter_by(user_id=user.id)}
    blade = sets["NPWR1_00"]
    assert (blade.earned, blade.total, blade.progress, blade.platform) == (10, 10, 100, "PS5,PSPC")
    assert blade.tiers["platinum"] == {"earned": 1, "total": 1}
    assert blade.raw_data["npServiceName"] == "trophy2" and blade.raw_data["trophyLastUpdated"] == "2025-06-01T00:00:00Z"
    assert (sets["NPWR2_00"].earned, sets["NPWR2_00"].total) == (1, 5)

    titles[1]["earnedTrophies"] = {"bronze": 5}
    psn.record_trophy_sets(db_session, user, titles)
    db_session.commit()
    assert db_session.query(models.UserAchievementSet).filter_by(user_id=user.id).count() == 2
    assert db_session.query(models.UserAchievementSet).filter_by(set_id="NPWR2_00").one().earned == 5


def test_platforms_of_reads_pspc_as_its_own_platform_not_psp():
    """A substring test read PSPC as PSP: "PS5,PSPC" was {ps5, psp} and a PC
    play was {psp}. PSPC is its own platform, and what can merge follows."""
    assert psn._platforms_of({"platform": "PS5,PSPC"}) == {"ps5", "pspc"}
    assert psn._platforms_of({"category": "pspc_game"}) == {"pspc"}
    assert psn._platforms_of({"platform": "PSP"}) == {"psp"}
    assert psn._platforms_of({"platform": "PS3,PSVITA,PS4"}) == {"ps3", "psvita", "ps4"}
    assert psn._platforms_of({"category": "ps5_native_game"}) == {"ps5"}
    assert psn._platforms_of({"platform": "PS Vita"}) == {"psvita"}

    assert not psn._platforms_compatible({"platform": "PSP"}, {"platform": "PS5,PSPC"}), "a PSP row is not a PC set"
    assert psn._platforms_compatible({"category": "pspc_game"}, {"platform": "PS5,PSPC"}), "a PC play still joins its PC set"
    assert not psn._platforms_compatible({"category": "pspc_game"}, {"platform": "PS4"}), "the 2015 PS4 Until Dawn is not the remake"
    # PSN's PC integration is PS5-era: a PSPC-only set is on the trophy2 API.
    assert psn._trophy_service({"platform": "PSPC"}) == "trophy2"


def _steam_game(db, user, title, appid, playtime):
    game = models.Game(title=title)
    db.add(game)
    db.flush()
    rel = models.GameRelease(game_id=game.id, platform="Steam", source="steam", external_id=appid)
    db.add(rel)
    db.flush()
    db.add(models.UserLibraryEntry(user_id=user.id, release_id=rel.id, import_source="steam_import", playtime_minutes=playtime))
    db.commit()
    return rel


def test_ghost_of_tsushima_links_to_its_directors_cut_steam_copy(db_session, monkeypatch, tmp_path):
    """Sony names the set "Ghost of Tsushima"; Steam sells "Ghost of Tsushima
    DIRECTOR'S CUT". Exact titles miss it, so a PC set falls back to the one
    played Steam game whose title contains the set's. The unplayed "Legends
    (Unlock)" listing beside it contains the name too, and is not a copy the
    trophies were earned on."""
    from backend import achievements

    _seed_platforms(db_session)
    user = _user(db_session, "tsushima")
    dc = _steam_game(db_session, user, "Ghost of Tsushima DIRECTOR'S CUT", "2215430", 478)
    legends = _steam_game(db_session, user, "Ghost of Tsushima: Legends (Unlock)", "3929730", None)
    item = {
        "npCommunicationId": "NPWR22859_00",
        "titleId": "PPSA01784_00",
        "name": "Ghost of Tsushima",
        "displayName": "Ghost of Tsushima",
        "platform": "PS5,PSPC",
        "playCategories": ["ps5_native_game"],
        "category": "ps5_native_game",
        "sources": ["played", "purchased", "titles"],
    }
    _seed_review(db_session, user, [item])

    result = psn.import_merged(db_session, user, [item])

    assert result["pc_set_attached"] == 1
    db_session.refresh(dc)
    db_session.refresh(legends)
    assert achievements.trophy_item_of(dc)["npCommunicationId"] == "NPWR22859_00"
    assert achievements.trophy_item_of(legends) is None


def test_the_containment_fallback_never_reaches_a_sequel_or_guesses(db_session):
    user = _user(db_session, "guards")
    _steam_game(db_session, user, "Marvel's Spider-Man 2", "2651280", 298)
    steam = psn._steam_entries_by_title(db_session, user.id)
    assert psn._contained_steam_match("Marvel's Spider-Man", steam) is None, "a sequel is not a subtitle"

    _steam_game(db_session, user, "Ghost of Tsushima DIRECTOR'S CUT", "2215430", 478)
    _steam_game(db_session, user, "Ghost of Tsushima Legends", "9999999", 30)
    steam = psn._steam_entries_by_title(db_session, user.id)
    assert psn._contained_steam_match("Ghost of Tsushima", steam) is None, "two played candidates is a guess"


def test_a_demos_play_time_is_not_a_played_only_game():
    """The played feed names a demo's play by its franchise -- "Devil May Cry
    5 Series" -- so the name filter misses it, and it queued as a played-only
    game. Its store id is the demo purchase's. A trial that shares its id with
    a kept full-game purchase is not a demo."""
    purchased = [{"titleId": "CUSA13451_00", "name": "Devil May Cry 5 Demo", "platform": "PS4"}]
    played = [
        {"titleId": "CUSA13451_00", "name": "Devil May Cry 5 Series", "category": "ps4_game", "playDuration": "PT1H35M37S"},
        {"titleId": "PPSA01442_00", "name": "Devil May Cry 5 Series", "category": "ps5_native_game", "playDuration": "PT30H23M7S"},
    ]
    result = psn.merge_library(purchased, [], played)
    assert [m.get("titleId") for m in result["merged"]] == ["PPSA01442_00"], "the PS5 play is real; the PS4 one was the demo"
    assert result["filtered"]["non_game_played"] == 1

    assert psn.demo_title_ids(purchased) == {"CUSA13451_00"}
    trial_unlocked = purchased + [{"titleId": "CUSA13451_00", "name": "Devil May Cry 5", "platform": "PS4"}]
    assert psn.demo_title_ids(trial_unlocked) == set(), "a kept purchase carries the id too"


def test_a_demo_play_row_already_queued_is_retired(db_session):
    user = _user(db_session, "demo")
    for ext, cat in (("CUSA13451_00", "ps4_game"), ("PPSA01442_00", "ps5_native_game")):
        db_session.add(
            models.PsnReviewCandidate(
                user_id=user.id,
                external_id=ext,
                kind="played_only",
                title="Devil May Cry 5 Series",
                status="pending",
                raw_data={"titleId": ext, "name": "Devil May Cry 5 Series", "category": cat, "sources": ["played"]},
            )
        )
    db_session.commit()

    assert psn.retire_non_game_candidates(db_session, user, {"CUSA13451_00"}) == 1
    status = {c.external_id: c.status for c in db_session.query(models.PsnReviewCandidate).filter_by(user_id=user.id)}
    assert status == {"CUSA13451_00": "dismissed", "PPSA01442_00": "pending"}


def test_played_only_actions(client, db_session):
    """The played-only queue is a tab of the PSN review page, with the same
    per-row-action contract as the cross-play tab (#157)."""
    _seed_platforms(db_session)
    token = _signup_and_login(client)
    user = db_session.query(models.User).filter_by(api_token=token).first()

    merged = [
        {
            "titleId": "PPSA01442_00",
            "name": "Devil May Cry 5 Series",
            "displayName": "Devil May Cry 5 Series",
            "category": "ps5_native_game",
            "service": "other",
            "playDuration": "PT30H23M7S",
            "playCount": 40,
            "firstPlayed": "2021-12-12T08:29:58.930000Z",
            "lastPlayed": "2024-04-04T04:05:51.680000Z",
            "sources": ["played"],
        },
        {
            "titleId": "CUSA17670_00",
            "name": "Moving Out",
            "displayName": "Moving Out",
            "category": "ps4_game",
            "service": "ps_plus",
            "playDuration": "PT2M16S",
            "playCount": 0,
            "sources": ["played"],
        },
    ]
    _seed_review(db_session, user, merged, kind="played_only")

    # Suggestions: disc signature -> import; ps_plus + tiny -> skip.
    by_id = {r["external_id"]: r for r in psn.played_only_rows(db_session, user.id)}
    assert by_id["PPSA01442_00"]["suggested"] == "import"
    assert "disc" in by_id["PPSA01442_00"]["reason"]
    assert by_id["CUSA17670_00"]["suggested"] == "skip"

    # The tab renders them, and the cross-play tab does not.
    body = client.get("/tools/psn-review?kind=played_only").content
    assert b"Devil May Cry 5 Series" in body
    assert b"psn-tabs" in body
    assert b"Devil May Cry 5 Series" not in client.get("/tools/psn-review").content

    # Import one — the row retires in place.
    r = client.post("/tools/psn-review/PPSA01442_00/played-only/import")
    assert r.status_code == 200
    assert b"added to your library" in r.content
    assert r.headers["HX-Retarget"] == "#psn-row-PPSA01442_00"
    rel = db_session.query(models.GameRelease).filter_by(source="psn", external_id="PPSA01442_00").one()
    entry = db_session.query(models.UserLibraryEntry).filter_by(release_id=rel.id).one()
    assert entry.playtime_minutes == 1823

    # Skip the other.
    r = client.post("/tools/psn-review/CUSA17670_00/played-only/skip")
    assert r.status_code == 200
    assert b"skipped" in r.content
    assert db_session.query(models.GameRelease).filter_by(source="psn", external_id="CUSA17670_00").count() == 0

    # Both decided — the queue is empty and stays that way.
    assert [r_["external_id"] for r_ in psn.played_only_rows(db_session, user.id) if not r_["decision"]] == []


def test_attach_played_only_to_existing_entry(client, db_session):
    """The DMC5-SE-on-disc case: 30h of playtime that exists nowhere else, on a
    row whose Sony name doesn't match the game you own. Attach moves the stats
    onto the entry you already have instead of minting a second one."""
    _seed_platforms(db_session)
    token = _signup_and_login(client)
    user = db_session.query(models.User).filter_by(api_token=token).first()

    game = models.Game(title="Devil May Cry 5 Special Edition")
    db_session.add(game)
    db_session.flush()
    rel = models.GameRelease(
        game_id=game.id, platform="PS5", platform_id=models.resolve_platform_id(db_session, "PS5"), source="psn", external_id="NPWR21064_00"
    )
    db_session.add(rel)
    db_session.flush()
    target = models.UserLibraryEntry(user_id=user.id, release_id=rel.id, import_source="psn_import")
    db_session.add(target)
    db_session.commit()

    merged = [
        {
            "titleId": "PPSA01442_00",
            "name": "Devil May Cry 5 Series",
            "displayName": "Devil May Cry 5 Series",
            "category": "ps5_native_game",
            "service": "other",
            "playDuration": "PT30H23M7S",
            "playCount": 40,
            "lastPlayed": "2024-04-04T04:05:51.680000Z",
            "sources": ["played"],
        }
    ]
    _seed_review(db_session, user, merged, kind="played_only")

    # The attach-search picker finds the SE entry.
    r = client.get("/integrations/psn/attach-search", params={"external_id": "PPSA01442_00", "q": "devil"})
    assert b"Devil May Cry 5 Special Edition" in r.content

    r = client.post("/tools/psn-review/PPSA01442_00/played-only/attach", data={"entry_id": target.id})
    assert b"play stats attached" in r.content
    db_session.refresh(target)
    assert target.playtime_minutes == 1823
    assert target.last_played_at is not None
    db_session.refresh(rel)
    assert rel.raw_data["psn_played"]["titleId"] == "PPSA01442_00"
    # No new release was created for the played row.
    assert db_session.query(models.GameRelease).filter_by(external_id="PPSA01442_00").count() == 0


def test_psn_token_endpoint_preserves_online_id(client, db_session):
    token = _signup_and_login(client)
    user = db_session.query(models.User).filter_by(api_token=token).first()
    user.psn_online_id = "corrosivefrost"
    user.psn_npsso = "old" * 21 + "x"
    db_session.commit()

    r = client.post("/integrations/psn/token", data={"psn_npsso": "n" * 64})
    assert r.status_code == 200
    db_session.refresh(user)
    assert user.psn_npsso == "n" * 64
    assert user.psn_online_id == "corrosivefrost"
    assert user.psn_npsso_captured_at is not None

    r = client.post("/integrations/psn/token", data={"psn_npsso": "  "})
    assert r.status_code == 422


# ─── beta filter + import resilience (fix/psn-beta-filter) ─────────────────


def test_is_non_game_catches_beta_mid_string_id():
    """Sony buries BETA mid-id (Diablo IV beta entitlementId ends 'PS4000').
    Regression: an earlier port anchored BETA to end-of-string and let it in."""
    diablo_beta = {
        "name": "Diablo IV",
        "titleId": "CUSA30374_00",
        "entitlementId": "UP0002-CUSA30374_00-RENEGDBETAPS4000",
        "platform": "PS4",
    }
    assert psn.is_non_game(diablo_beta) is True
    # DEMO stays end-anchored; a real game with DEMO mid-id is NOT filtered.
    assert psn.is_non_game({"name": "Demolition Derby", "productId": "UP0000-X-DEMOLITION"}) is False
    # DEMO / DEMO<n> at the end still caught.
    assert psn.is_non_game({"name": "X", "productId": "UP0000-X-COOLDEMO"}) is True
    assert psn.is_non_game({"name": "X", "productId": "UP0000-X-COOLDEMO3"}) is True


def test_import_skips_non_game_in_snapshot(db_session, monkeypatch, tmp_path):
    """A snapshot built before the filter fix can still hold a beta; the import
    must skip it rather than create a row."""
    _seed_platforms(db_session)
    user = models.User(name="t", username="t", password_hash="x", api_token="tok")
    db_session.add(user)
    db_session.commit()
    merged = [
        {
            "titleId": "CUSA1_00",
            "name": "Real Game",
            "displayName": "Real Game",
            "platform": "PS4",
            "sources": ["purchased"],
            "normalizedName": "tonyhawksproskater12",
        },
        {
            "titleId": "CUSA30374_00",
            "name": "Diablo IV",
            "displayName": "Diablo IV",
            "entitlementId": "UP0002-CUSA30374_00-RENEGDBETAPS4000",
            "platform": "PS4",
            "sources": ["purchased"],
        },
    ]
    _seed_review(db_session, user, merged)
    result = psn.import_merged(db_session, user, merged)
    assert result["added"] == 1
    assert result["skipped_non_game"] == 1
    assert db_session.query(models.GameRelease).filter_by(external_id="CUSA30374_00").count() == 0


def test_import_survives_game_platform_collision(db_session, monkeypatch, tmp_path):
    """A second item sharing display title + platform with an ALREADY-IMPORTED
    game (the real crash: the Diablo IV beta reused the committed Diablo IV
    game, which already held a PS4 release) must be skipped, not abort the
    whole import via UNIQUE(game_id, platform)."""
    _seed_platforms(db_session)
    user = models.User(name="t", username="t", password_hash="x", api_token="tok")
    db_session.add(user)
    db_session.commit()

    # First import commits the real Twin Title PS4 entry.
    psn.import_merged(
        db_session,
        user,
        [{"titleId": "CUSA_A", "name": "Twin Title", "displayName": "Twin Title", "platform": "PS4", "sources": ["purchased"]}],
    )

    # Second import: a different external_id, same display title + platform
    # (a beta, a cross-region edition, …). It reuses the committed game, whose
    # PS4 slot is taken — must skip, not crash. Other Game still imports.
    merged = [
        {"titleId": "CUSA_B", "name": "Twin Title", "displayName": "Twin Title", "platform": "PS4", "sources": ["purchased"]},
        {"titleId": "CUSA_C", "name": "Other Game", "displayName": "Other Game", "platform": "PS4", "sources": ["purchased"]},
    ]
    result = psn.import_merged(db_session, user, merged)
    assert result["skipped_conflict"] == 1
    assert result["added"] == 1  # Other Game landed; the run didn't roll back
    assert db_session.query(models.GameRelease).filter_by(external_id="CUSA_B").count() == 0
    assert db_session.query(models.GameRelease).filter_by(external_id="CUSA_C").count() == 1


# ─── trophy-set suffix stripping (display title) ───────────────────────────


def test_strip_trophy_suffix():
    assert psn._strip_trophy_suffix("God of War II Trophies") == "God of War II"
    assert psn._strip_trophy_suffix("TEKKEN 6 Trophy Set") == "TEKKEN 6"
    assert psn._strip_trophy_suffix("Novastrike Trophies") == "Novastrike"
    # Bare ' Trophy' and a trailing period ('Trophy pack.') are stripped too.
    assert psn._strip_trophy_suffix("BlazBlue Continuum Shift Trophy") == "BlazBlue Continuum Shift"
    assert psn._strip_trophy_suffix("STREET FIGHTER IV Trophy pack.") == "STREET FIGHTER IV"
    # Don't over-strip a title where 'trophy' isn't the trailing tag.
    assert psn._strip_trophy_suffix("Trophy Hunter") == "Trophy Hunter"
    assert psn._strip_trophy_suffix("Resident Evil 4") == "Resident Evil 4"
    assert psn._display_name("God of War II Trophies\u2122") == "God of War II"
    # Whitespace is trimmed by the caller, not matched in the pattern, so runs
    # of it still strip correctly.
    assert psn._strip_trophy_suffix("Name   Trophies") == "Name"
    assert psn._strip_trophy_suffix("  Padded Trophies  ") == "Padded"
    assert psn._strip_trophy_suffix("Spaced Out Trophy Collection!") == "Spaced Out"
    # Trailing punctuation is part of the NAME unless a trophy tag follows it.
    # Trimming it first took the "!" off "Destroy All Humans!", and every
    # search and art lookup downstream ran on a name that is not the game's.
    assert psn._strip_trophy_suffix("Destroy All Humans!") == "Destroy All Humans!"
    assert psn._strip_trophy_suffix("Okami HD.") == "Okami HD."


def test_stripping_a_trophy_suffix_does_not_blow_up_on_whitespace():
    """py/polynomial-redos, high. The pattern was
    `\\s+(?:trophies|…)[.!]?\\s*$`: every space in a long run is another
    position the engine can start `\\s+` from, and each attempt rescans to the
    end before failing, so the cost is quadratic in the length of the run.

    These names come off Sony's feeds -- 20,000 spaces took 2.3 seconds, and a
    name is parsed once per trophy set per sync. The whitespace is trimmed in
    Python now and the pattern matches a single separator, which the caller's
    strip() makes sufficient."""
    import time

    evil = "a" + " " * 60000 + "b"
    started = time.perf_counter()
    assert psn._strip_trophy_suffix(evil) == evil
    elapsed = time.perf_counter() - started
    # Generously loose -- the old pattern needed seconds for a third of this.
    assert elapsed < 0.5, f"took {elapsed:.2f}s, which means the backtracking is back"


def test_import_strips_trophy_suffix_from_existing_snapshot(db_session, monkeypatch, tmp_path):
    """A snapshot whose displayName still carries 'Trophies' (pre-fix) imports
    the clean title without a re-fetch."""
    _seed_platforms(db_session)
    user = models.User(name="t", username="t", password_hash="x", api_token="tok")
    db_session.add(user)
    db_session.commit()
    merged = [
        {
            "npCommunicationId": "NPWR555_00",
            "name": "God of War II Trophies",
            "displayName": "God of War II Trophies",
            "platform": "PS3",
            "sources": ["titles"],
        }
    ]
    _seed_review(db_session, user, merged)
    psn.import_merged(db_session, user, merged)
    # Trophy-only, so it waits for review instead of importing — but the
    # trophy-set suffix is still stripped, because the queue has to show the
    # name a human would recognise, not "God of War II Trophies" (#180).
    held = db_session.query(models.PsnReviewCandidate).filter_by(external_id="NPWR555_00").one()
    assert held.title == "God of War II"


def test_reimport_recleans_stale_title(db_session, monkeypatch, tmp_path):
    """An entry imported before the trophy-strip fix (Game.title still ends in
    'Trophies') gets its title cleaned on a plain re-import — library search
    matches Game.title, so this stops it surfacing by the trophy artifact."""
    _seed_platforms(db_session)
    user = models.User(name="t", username="t", password_hash="x", api_token="tok")
    db_session.add(user)
    db_session.commit()
    ps3 = models.resolve_platform_id(db_session, "PS3")
    game = models.Game(title="Killzone 2 Trophies")
    db_session.add(game)
    db_session.flush()
    rel = models.GameRelease(game_id=game.id, platform="PlayStation 3", platform_id=ps3, source="psn", external_id="NPWR12345_00")
    db_session.add(rel)
    db_session.flush()
    db_session.add(models.UserLibraryEntry(user_id=user.id, release_id=rel.id, import_source="psn_import"))
    db_session.commit()

    psn.import_merged(
        db_session,
        user,
        [
            {
                "npCommunicationId": "NPWR12345_00",
                "name": "Killzone 2 Trophies",
                "displayName": "Killzone 2 Trophies",
                "platform": "PS3",
                "sources": ["titles"],
            }
        ],
    )
    db_session.refresh(game)
    assert game.title == "Killzone 2"
    assert game.display_name is None


def _psn_import_result():
    return {
        "added": 1,
        "updated": 0,
        "skipped_no_platform": 0,
        "skipped_no_id": 0,
        "skipped_non_game": 0,
        "skipped_conflict": 0,
        "played_only_pending": 0,
        "match_candidates": 0,
    }


def test_psn_sync_followups_run_in_sequence_store_metadata_first(db_session, monkeypatch):
    """These were three concurrent tasks. SQLite in WAL mode allows one writer,
    each holds its transaction across an HTTP call, and busy_timeout is 10s — so
    a writer queued behind the other two died on "database is locked".

    Order matters too: store metadata retitles, and both artwork passes look
    SGDB up BY TITLE, so running it last fetched covers against whatever name
    PSN happened to return."""
    import asyncio

    from backend import integrations, jobs

    jobs.clear_all()
    user = _user(db_session, "chain2")
    user.steamgriddb_api_key = "sgdb-key"
    db_session.commit()

    ran = []

    async def _fake_sync_job(job_id, user_id, kind):
        ran.append(kind)

    async def _fake_fill(job_id, user_id, sources=None):
        ran.append("sgdb_fill_all")

    monkeypatch.setattr(integrations, "_run_sync_job", _fake_sync_job)
    monkeypatch.setattr(integrations, "_run_sgdb_fill_all_job", _fake_fill)

    asyncio.run(integrations._run_psn_followups(user.id, added=True, needs_review=True, has_sgdb_key=True))
    assert ran == [
        "psn_store_refresh",
        "psn_igdb_titles",
        "psn_igdb_link",
        "psn_trophies",
        "import_recheck",
        "sgdb_fill_all",
        "psn_review_art",
    ]
    jobs.clear_all()


def test_psn_followups_skip_what_does_not_apply(db_session, monkeypatch):
    """Nothing added means nothing to enrich; no SGDB key means no art passes."""
    import asyncio

    from backend import integrations, jobs

    jobs.clear_all()
    user = _user(db_session, "chain3")
    ran = []

    async def _fake_sync_job(job_id, user_id, kind):
        ran.append(kind)

    async def _fake_fill(job_id, user_id, sources=None):
        ran.append("sgdb_fill_all")

    monkeypatch.setattr(integrations, "_run_sync_job", _fake_sync_job)
    monkeypatch.setattr(integrations, "_run_sgdb_fill_all_job", _fake_fill)

    asyncio.run(integrations._run_psn_followups(user.id, added=False, needs_review=False, has_sgdb_key=False))
    assert ran == ["psn_store_refresh", "psn_trophies", "import_recheck"], (
        "all three self-gate, so all three run regardless of what the sync added"
    )

    ran.clear()
    asyncio.run(integrations._run_psn_followups(user.id, added=True, needs_review=True, has_sgdb_key=False))
    assert ran == ["psn_store_refresh", "psn_igdb_titles", "psn_igdb_link", "psn_trophies", "import_recheck"], (
        "no SGDB key kills the artwork passes, not the IGDB steps"
    )
    jobs.clear_all()


def test_one_failing_followup_does_not_strand_the_rest(db_session, monkeypatch):
    """A chain is only worth serialising if a broken link doesn't stop it."""
    import asyncio

    from backend import integrations, jobs

    jobs.clear_all()
    user = _user(db_session, "chain4")
    ran = []

    async def _fake_sync_job(job_id, user_id, kind):
        if kind == "psn_store_refresh":
            raise RuntimeError("store is down")
        ran.append(kind)

    async def _fake_fill(job_id, user_id, sources=None):
        ran.append("sgdb_fill_all")

    monkeypatch.setattr(integrations, "_run_sync_job", _fake_sync_job)
    monkeypatch.setattr(integrations, "_run_sgdb_fill_all_job", _fake_fill)

    asyncio.run(integrations._run_psn_followups(user.id, added=True, needs_review=True, has_sgdb_key=True))
    assert ran == ["psn_igdb_titles", "psn_igdb_link", "psn_trophies", "import_recheck", "sgdb_fill_all", "psn_review_art"]
    jobs.clear_all()


def test_psn_sync_skips_sgdb_fill_without_key(db_session, monkeypatch):
    import asyncio

    from backend import integrations, jobs
    from backend import psn as psn_mod

    jobs.clear_all()
    user = models.User(name="t", username="t", password_hash="x", api_token="tok")  # no sgdb key
    db_session.add(user)
    db_session.commit()

    monkeypatch.setattr(psn_mod, "sync_library", lambda db, u: _psn_import_result())
    db_session.close = lambda: None

    job = jobs.create(user_id=user.id, kind="psn_sync", label="Library sync")
    with patch("backend.integrations.SessionLocal", return_value=db_session):
        asyncio.run(integrations._run_sync_job(job.id, user.id, "psn_sync"))

    assert not any(j.kind == "sgdb_fill_all" for j in jobs.active_jobs_for(user.id))


# ─── cross-play platform resolution (#163) ─────────────────────────────────


def test_platform_candidates_ranks_and_drops_pspc():
    assert psn.platform_candidates({"platform": "PS3,PSVITA"}) == ["PS3", "PSVITA"]
    assert psn.platform_candidates({"platform": "PSVITA,PS4"}) == ["PS4", "PSVITA"]
    # PSPC is PSN's PC integration, never a PlayStation platform.
    assert psn.platform_candidates({"platform": "PS5,PSPC"}) == ["PS5"]
    assert psn.platform_candidates({"platform": ""}) == []


def test_the_other_tabs_do_not_build_the_cross_play_queue(client, db_session, monkeypatch):
    """Played-only and Decided show none of the cross-play rows.

    They were building all 561 of them anyway, to get a number for the tab
    badge and a list of platform names for the filter -- the same mistake
    count_pending_review_rows was written to fix for the header badge, missed
    on this path. Both now come off the light index (#196).
    """
    _seed_platforms(db_session)
    token = _signup_and_login(client)
    user = db_session.query(models.User).filter_by(api_token=token).first()
    user.psn_npsso, user.psn_online_id = "n" * 64, "dude"
    db_session.commit()
    _seed_review(
        db_session,
        user,
        [
            {
                "npCommunicationId": f"NPWR_T{i}_00",
                "name": f"Tabby {i}",
                "displayName": f"Tabby {i}",
                "platform": "PS4,PS5",
                "sources": ["titles"],
            }
            for i in range(3)
        ],
    )
    db_session.commit()

    calls = []
    real = psn.import_review_rows
    monkeypatch.setattr(psn, "import_review_rows", lambda *a, **k: calls.append(k.get("only_keys")) or real(*a, **k))

    for kind in ("played_only", "decided"):
        calls.clear()
        body = client.get(f"/tools/psn-review?kind={kind}", headers={"HX-Request": "true"}).text
        assert "3" in body, "the badge still shows the cross-play count"
        assert calls == [], f"{kind} built the cross-play queue: {calls}"

    # The cross-play tab still builds -- it has rows to show. Windowed, so it
    # builds its page rather than the queue.
    calls.clear()
    client.get("/tools/psn-review?kind=cross_play", headers={"HX-Request": "true"})
    assert calls and all(k is not None for k in calls), "cross_play builds only the keys it needs"


def test_building_the_queue_does_not_scale_its_queries_with_its_rows(db_session):
    """The query count must not grow with the number of rows (#196).

    resolve_platform_id read the platforms table from the database on every
    call -- up to five queries each, two of them full-table scans -- and the
    queue calls it once per platform per row. 561 rows cost 3,369 queries and
    534ms, nearly all of it re-reading the same twelve platform rows. It is
    read once per session now and answered from memory: the same build is 5
    queries and 32ms.

    Asserted as a shape rather than a number: whatever the queue costs, ten
    times the rows must not cost ten times the queries.
    """
    from sqlalchemy import event

    _seed_platforms(db_session)
    user = models.User(name="Perf", username="perf", api_token="p" * 20)
    db_session.add(user)
    db_session.commit()

    def build(n, start):
        for i in range(start, start + n):
            db_session.add(
                models.PsnReviewCandidate(
                    user_id=user.id,
                    external_id=f"NPWR_P{i:04d}_00",
                    title=f"Perf {i}",
                    kind="cross_play",
                    status="pending",
                    raw_data={
                        "platform": "PS3,PS4,PS5",
                        "trophyTitlePlatform": "PS3,PS4,PS5",
                        "normalizedName": f"perf{i}",
                        "sources": ["titles"],
                    },
                    proposed_platforms=[48],
                    proposal_status="pending",
                    proposed_igdb_id=9000 + i,
                    proposed_title=f"Perf {i}",
                )
            )
        db_session.commit()

        seen = []
        bind = db_session.get_bind()
        listener = lambda *a, **k: seen.append(1)  # noqa: E731
        event.listen(bind, "before_cursor_execute", listener)
        try:
            rows = psn.import_review_rows(db_session, user.id)
        finally:
            event.remove(bind, "before_cursor_execute", listener)
        return len(rows), len(seen)

    small_rows, small_q = build(5, 0)
    big_rows, big_q = build(50, 100)
    assert small_rows == 5 and big_rows == 55, "both builds produced their rows"
    assert big_q <= small_q + 2, f"queries scaled with rows: {small_q} -> {big_q} for 5 -> 55 rows"


def test_a_new_platform_is_visible_in_the_session_that_added_it(db_session):
    """The platform index is cached per session, so it has to be dropped when
    a platform or alias changes -- otherwise a caller that adds one and then
    resolves against it in the same session is answered from a stale copy,
    which is exactly what the tests do (#196)."""
    _seed_platforms(db_session)
    assert models.resolve_platform_id(db_session, "Dreamcast") is None, "not there yet"

    db_session.add(models.Platform(name="Dreamcast", display_name="Sega Dreamcast"))
    db_session.commit()
    pid = models.resolve_platform_id(db_session, "Dreamcast")
    assert pid is not None, "the index must have been rebuilt"

    db_session.add(models.PlatformAlias(platform_id=pid, alias="DC"))
    db_session.commit()
    assert models.resolve_platform_id(db_session, "DC") == pid, "and again for aliases"


def test_resolve_platform_single_is_confident():
    p, _, confident = psn.resolve_platform_choice({"platform": "PS4"})
    assert (p, confident) == ("PS4", True)


def test_resolve_platform_uses_substantial_playtime():
    """73h on PS5 beats a 14min PS4 cross-gen touch, and it's confident."""
    item = {"platform": "PS4,PS5", "playByCategory": {"ps5_native_game": 4380, "ps4_game": 14}}
    p, reason, confident = psn.resolve_platform_choice(item)
    assert p == "PS5" and confident is True
    assert "PS5" in reason


def test_resolve_platform_two_substantial_is_a_suggestion():
    """Played both for real — pick the bigger, but make the user confirm."""
    item = {"platform": "PS4,PS5", "playByCategory": {"ps5_native_game": 1700, "ps4_game": 3400}}
    p, _, confident = psn.resolve_platform_choice(item)
    assert p == "PS4" and confident is False


def test_resolve_platform_trivial_playtime_is_not_confident():
    item = {"platform": "PSVITA,PS4", "playByCategory": {"ps4_game": 5}}
    p, reason, confident = psn.resolve_platform_choice(item)
    assert p == "PS4" and confident is False
    assert "5m" in reason


def test_resolve_platform_trophy_only_suggests_oldest():
    """Shinovi Versus: PS3,PSVITA with no play history. The modern purchased
    feed doesn't cover that era, so the handheld copy is the better guess — but
    it stays a suggestion, never applied silently."""
    item = {"platform": "PS3,PSVITA", "sources": ["titles"]}
    p, reason, confident = psn.resolve_platform_choice(item)
    assert p == "PSVITA" and confident is False
    assert "No play history" in reason


def test_platform_for_item_prefers_a_user_decision(db_session):
    _seed_platforms(db_session)
    vita = models.Platform(name="PSVITA", display_name="PlayStation Vita")
    db_session.add(vita)
    db_session.commit()
    item = {"platform": "PS3,PSVITA", "platformDecision": "PS3"}
    assert psn.platform_for_item(db_session, item) == models.resolve_platform_id(db_session, "PS3")


def test_platform_for_item_never_returns_pspc(db_session):
    _seed_platforms(db_session)
    # A PC-only trophy set has no PlayStation platform to resolve to.
    assert psn.platform_for_item(db_session, {"platform": "PSPC"}) is None


def test_merge_tracks_play_minutes_per_category():
    titles = [{"npCommunicationId": "NPWR1_00", "trophyTitleName": "X", "trophyTitlePlatform": "PS4,PS5"}]
    played = [
        {"npCommunicationId": "NPWR1_00", "name": "X", "category": "ps5_native_game", "playDuration": "PT10H"},
        {"npCommunicationId": "NPWR1_00", "name": "X", "category": "ps4_game", "playDuration": "PT30M"},
    ]
    item = psn.merge_library([], titles, played)["merged"][0]
    assert item["playByCategory"] == {"ps5_native_game": 600, "ps4_game": 30}
    assert psn.played_minutes_by_platform(item) == {"PS5": 600, "PS4": 30}


def test_import_review_rows_lists_rows_awaiting_any_decision(db_session):
    """Only an ambiguous PLATFORM reaches the review. Anything on a single
    platform is settled — the import creates it without asking."""
    _seed_platforms(db_session)
    user = _user(db_session, "rev")
    merged = [
        {  # cross-play: played on PS5, but the set also covers PS4
            "npCommunicationId": "NPWR_X_00",
            "name": "Cross",
            "displayName": "Cross",
            "platform": "PS4,PS5",
            "playByCategory": {"ps5_native_game": 600},
            "sources": ["titles", "played"],
        },
        {  # single platform, but trophy-only: its NAME came from a trophy set,
            # so it is held back for review even though its platform is settled.
            "npCommunicationId": "NPWR_ONE_00",
            "name": "TrophyOnly",
            "displayName": "TrophyOnly",
            "platform": "PS4",
            "sources": ["titles"],
        },
        {  # single platform and purchased — likewise settled
            "titleId": "CUSA9999_00",
            "name": "Settled",
            "displayName": "Settled",
            "platform": "PS4",
            "sources": ["purchased"],
        },
    ]
    psn.import_merged(db_session, user, merged)
    rows = psn.import_review_rows(db_session, user.id)

    # One queue: a cross-play row (platform question) and a trophy-only row
    # (name question) both wait here. "Settled" is store-backed and single
    # platform, so it imported without asking anything.
    assert sorted(r["name"] for r in rows) == ["Cross", "TrophyOnly"]
    cross = next(r for r in rows if r["name"] == "Cross")
    assert next(r for r in rows if r["name"] == "TrophyOnly")["kind"] == "title_fix"
    options = {o["platform"]: o for o in cross["options"]}
    assert set(options) == {"PS4", "PS5"}
    # Both pre-ticked: PS4 is proven by the two settled games the import just
    # created as PS4 entries, PS5 by the logged play time. Defaulting to
    # everything the account can actually run beats defaulting to one guess.
    assert options["PS5"]["selected"] is True
    assert options["PS4"]["selected"] is True

    # Shadow mode (#180). The row carries only whether it WOULD have imported
    # unattended — the wordier label lives on review_verdict, which is what the
    # eventual automation gates on, not something the row renders.
    assert cross["verdict_auto"] is False


def test_verdict_needs_both_halves_settled(db_session):
    """ "Would auto-import" means BOTH questions are answered. A row is routinely
    certain about one and not the other — a single-platform trophy set with no
    IGDB match (HITMAN 2 Expansion) is settled on platform and unknown on
    identity — so the badge names the holdout instead of a useless "not sure".

    A pending RENAME is not settled identity: proposing a different name is a
    judgement call by definition, and a wrong id attaches wrong metadata
    quietly."""
    single_platform = {"name": "Solo", "npCommunicationId": "NPWR_V_00", "platform": "PS4", "sources": ["titles"]}

    class _Cand:
        def __init__(self, igdb_id=None, title=None):
            self.proposed_igdb_id, self.proposed_title = igdb_id, title

    # settled platform + exact IGDB match (an id, nothing to rename)
    got = psn.review_verdict(_Cand(igdb_id=42), single_platform)
    assert got["auto"] is True
    assert got["label"] == "Would auto-import"

    # settled platform, no IGDB identity at all
    assert psn.review_verdict(_Cand(), single_platform)["label"] == "Needs you: identity"

    # an id, but a rename is being proposed — a judgement call, not a verdict.
    # NOT an identity question: IGDB knows the game, the name awaits approval.
    renaming = psn.review_verdict(_Cand(igdb_id=42, title="Something Else"), single_platform)
    assert renaming["auto"] is False
    assert renaming["label"] == "Needs you: name"

    # platform unsettled, identity fine
    two_platform = {**single_platform, "platform": "PS4,PS5"}
    assert psn.review_verdict(_Cand(igdb_id=42), two_platform)["label"] == "Needs you: platform"


def test_confirm_validates_platforms_against_the_trophy_set(db_session):
    """Cross-buy means several platforms are a legitimate answer — but only
    ones the set actually covers. A stale page posting anything else would
    otherwise mint an entry on a platform Sony never listed."""
    _seed_platforms(db_session)
    db_session.add(models.Platform(name="PSVITA", display_name="PlayStation Vita"))
    db_session.commit()
    user = _user(db_session, "val")
    merged = [{"npCommunicationId": "NPWR_A_00", "name": "A", "displayName": "A", "platform": "PS3,PSVITA,PS4", "sources": ["titles"]}]
    _seed_review(db_session, user, merged)

    result = psn.confirm_entry_decision(db_session, user, "NPWR_A_00", ["PS4", "PSVITA"])
    assert sorted(result["platforms"]) == ["PS4", "PSVITA"]
    assert result["created"] == 2

    # A platform the set doesn't cover is dropped rather than trusted.
    _seed_review(db_session, user, [{**merged[0], "npCommunicationId": "NPWR_B_00"}])
    result = psn.confirm_entry_decision(db_session, user, "NPWR_B_00", ["PS5"])
    assert result["platforms"] == []
    assert result["created"] == 0


def test_confirm_creates_one_entry_per_chosen_platform(db_session):
    """Cross-buy: one trophy set becomes a library entry on each platform the
    user picked, created on the click rather than staged for a later import."""
    _seed_platforms(db_session)
    db_session.add(models.Platform(name="PSVITA", display_name="PlayStation Vita"))
    db_session.commit()
    user = _user(db_session, "multi")
    merged = [
        {"npCommunicationId": "NPWR_D_00", "name": "Cross", "displayName": "Cross", "platform": "PS3,PSVITA,PS4", "sources": ["titles"]}
    ]
    _seed_review(db_session, user, merged)

    result = psn.confirm_entry_decision(db_session, user, "NPWR_D_00", ["PS4", "PSVITA"])
    assert result["created"] == 2
    releases = db_session.query(models.GameRelease).filter_by(source="psn", external_id="NPWR_D_00").all()
    assert {r.platform_id for r in releases} == {
        models.resolve_platform_id(db_session, "PS4"),
        models.resolve_platform_id(db_session, "PSVITA"),
    }


def test_dismissing_a_row_creates_nothing_and_survives_a_resync(db_session):
    """Unticking every platform is a real decision: don't import this one — and
    a later sync must not re-ask, which is what the row's status now carries."""
    _seed_platforms(db_session)
    user = _user(db_session, "skip")
    merged = [{"npCommunicationId": "NPWR_S_00", "name": "Skip", "displayName": "Skip", "platform": "PS3,PS4", "sources": ["titles"]}]
    _seed_review(db_session, user, merged)

    psn.dismiss_entry_decision(db_session, user, "NPWR_S_00")
    assert db_session.query(models.GameRelease).filter_by(source="psn", external_id="NPWR_S_00").count() == 0

    psn.import_merged(db_session, user, merged)
    assert db_session.query(models.GameRelease).filter_by(source="psn", external_id="NPWR_S_00").count() == 0
    assert psn.import_review_rows(db_session, user.id) == []


def test_psn_review_confirm_creates_the_entries(client, db_session, monkeypatch, tmp_path):
    """The review IS the action — confirming a row creates its library entries
    there and then, the way match review merges on click."""
    _seed_platforms(db_session)
    token = _signup_and_login(client)
    user = db_session.query(models.User).filter_by(api_token=token).first()
    user.psn_npsso, user.psn_online_id = "n" * 64, "dude"
    db_session.commit()
    merged = [
        {
            "npCommunicationId": "NPWR_E_00",
            "name": "Cross",
            "displayName": "Cross",
            "platform": "PS3,PS4",
            "sources": ["titles"],
        }
    ]
    _seed_review(db_session, user, merged)

    r = client.post("/tools/psn-review/NPWR_E_00/confirm", data={"platforms": ["PS3", "PS4"]})
    assert r.status_code == 200
    assert b"added 2" in r.content
    # The response swaps over that row, in either view, with nothing: the row
    # already hid on the click and what happened is a toast.
    assert b'id="psn-row-NPWR_E_00"' not in r.content and b"toast toast-success" in r.content
    assert r.headers["HX-Retarget"] == "#psn-row-NPWR_E_00"

    rels = db_session.query(models.GameRelease).filter_by(source="psn", external_id="NPWR_E_00").all()
    assert {r_.platform_id for r_ in rels} == {
        models.resolve_platform_id(db_session, "PS3"),
        models.resolve_platform_id(db_session, "PS4"),
    }
    # ...and the row drops off the review list, like a merged pair does.
    assert psn.import_review_rows(db_session, user.id) == []


def test_psn_review_dismiss_is_a_real_decision(client, db_session, monkeypatch, tmp_path):
    """Dismiss means don't import this one — recorded, so it stops being work."""
    _seed_platforms(db_session)
    token = _signup_and_login(client)
    user = db_session.query(models.User).filter_by(api_token=token).first()
    user.psn_npsso, user.psn_online_id = "n" * 64, "dude"
    db_session.commit()
    merged = [
        {
            "npCommunicationId": "NPWR_S2_00",
            "name": "Skip Me",
            "displayName": "Skip Me",
            "platform": "PS3,PS4",
            "sources": ["titles"],
        }
    ]
    _seed_review(db_session, user, merged)

    r = client.post("/tools/psn-review/NPWR_S2_00/dismiss")
    assert r.status_code == 200
    assert b"dismissed" in r.content
    assert db_session.query(models.GameRelease).filter_by(source="psn", external_id="NPWR_S2_00").count() == 0
    assert psn.import_review_rows(db_session, user.id) == []


def test_psn_review_confirm_rejects_an_unknown_row(client, db_session, monkeypatch, tmp_path):
    _seed_platforms(db_session)
    token = _signup_and_login(client)
    user = db_session.query(models.User).filter_by(api_token=token).first()
    user.psn_npsso, user.psn_online_id = "n" * 64, "dude"
    db_session.commit()
    pass  # nothing to seed
    r = client.post("/tools/psn-review/NOPE_00/confirm", data={"platforms": ["PS4"]})
    assert r.status_code == 404


def test_two_trophy_sets_for_one_name_stay_separate():
    """Two trophy sets are two records — a second platform's progress, or an
    outright different game sharing a name (Demon's Souls PS3 vs the PS5
    remake). Both used to match the same purchased row by name, resolve to the
    same key, and the second silently overwrote the first (#163)."""
    purchased = [_purchased("Demon's Souls", "CUSA00881_00", platform="PS4")]
    titles = [
        {"npCommunicationId": "NPWR00881_00", "trophyTitleName": "Demon's Souls", "trophyTitlePlatform": "PS3", "progress": 100},
        {"npCommunicationId": "NPWR20277_00", "trophyTitleName": "Demon's Souls", "trophyTitlePlatform": "PS5", "progress": 42},
    ]
    merged = psn.merge_library(purchased, titles, [])["merged"]
    by_npc = {m.get("npCommunicationId"): m for m in merged}
    assert "NPWR00881_00" in by_npc and "NPWR20277_00" in by_npc
    # Each keeps its own progress — neither is clobbered.
    assert by_npc["NPWR00881_00"]["trophyProgress"] == 100
    assert by_npc["NPWR20277_00"]["trophyProgress"] == 42
    assert by_npc["NPWR00881_00"]["platform"] == "PS3"
    assert by_npc["NPWR20277_00"]["platform"] == "PS5"


def test_played_feed_name_never_overwrites_the_real_title():
    """Sony's played feed reports activity under a concept/collection name:
    Uncharted 4 and The Lost Legacy both come back as 'UNCHARTED: Legacy of
    Thieves Collection' even though their trophy sets and store entries name
    them correctly. Letting that win merged two distinct games into one name
    and broke matching against the user's own records (#163)."""
    purchased = [
        _purchased("Uncharted 4: A Thief's End", "CUSA00341_00", platform="PS4"),
        _purchased("Uncharted: The Lost Legacy", "CUSA07737_00", platform="PS4"),
    ]
    titles = [
        {
            "npCommunicationId": "NPWR07028_00",
            "titleId": "CUSA00341_00",
            "trophyTitleName": "Uncharted 4: A Thief's End",
            "trophyTitlePlatform": "PS4",
            "progress": 84,
        },
        {
            "npCommunicationId": "NPWR13408_00",
            "titleId": "CUSA07737_00",
            "trophyTitleName": "Uncharted: The Lost Legacy",
            "trophyTitlePlatform": "PS4",
            "progress": 100,
        },
    ]
    played = [
        {"titleId": "CUSA00341_00", "name": "UNCHARTED: Legacy of Thieves Collection", "category": "ps4_game", "playDuration": "PT50H"},
        {"titleId": "CUSA07737_00", "name": "UNCHARTED: Legacy of Thieves Collection", "category": "ps4_game", "playDuration": "PT23H"},
    ]
    merged = psn.merge_library(purchased, titles, played)["merged"]
    names = sorted(m["name"] for m in merged)
    assert names == ["Uncharted 4: A Thief's End", "Uncharted: The Lost Legacy"]
    # ...and each keeps its own trophy progress.
    by_name = {m["name"]: m for m in merged}
    assert by_name["Uncharted 4: A Thief's End"]["trophyProgress"] == 84
    assert by_name["Uncharted: The Lost Legacy"]["trophyProgress"] == 100


def test_played_only_rows_still_use_the_played_name():
    """The played name is the fallback, not banned — a played-only row has
    nothing else to go on."""
    played = [{"titleId": "CUSA9_00", "name": "Some Game", "category": "ps4_game", "playDuration": "PT1H"}]
    merged = psn.merge_library([], [], played)["merged"]
    assert merged[0]["name"] == "Some Game"


# ─── shared match normalization (#180) ─────────────────────────────────────


def test_normalize_folds_instead_of_deleting():
    """The old PSN folding stripped non-alphanumerics, so accented and
    non-Latin characters were DELETED: ABZÛ -> 'abz', NINJA GAIDEN Σ2 ->
    'ninjagaiden2'. Every one of these was a real unmatched game."""
    from backend.titles import normalize_for_match as n

    def same(a, b):
        return n(a).replace(" ", "") == n(b).replace(" ", "")

    assert same("ABZÛ*#", "ABZU")  # accent + the sheet's own annotation chars
    assert same("Söldner-X 2", "Soldner-X 2")
    assert same("Ninja Gaiden Sigma 2", "NINJA GAIDEN Σ2")  # Greek, which NFKD leaves alone
    assert same("Soul Calibur V", "SOULCALIBUR Ⅴ")  # U+2164, plus a word break
    assert same("Super Street Fighter IV", "SUPER STREET FIGHTER Ⅳ")
    assert same("Ratchet and Clank", "Ratchet & Clank")
    assert same("Assassin's Creed", "Assassin’s Creed")  # curly apostrophe
    # Trophy-set suffixes Sony appends
    assert same("God of War II", "God of War® II Trophies")
    assert same("Tekken 6", "TEKKEN 6 Trophy Set")
    assert same("Slayaway Camp", "Slayaway Camp trophies")
    # Port/edition markers and disambiguators either side may carry
    assert same("Hitman (2016)", "HITMAN")
    assert same("Resident Evil 4 HD", "resident evil 4")
    assert same("PaRappa the Rapper", "PaRappa The Rapper Remastered")
    # Titles really do ship with embedded newlines — they collapse to spaces
    # rather than surviving into the key. (What's left here is a subtitle
    # difference, which is a matching-strategy problem, not a folding one.)
    assert n("The Legend of Dark Witch\n-Chronicle 2D ACT-") == "the legend of dark witch chronicle 2d act"


def test_normalize_keeps_numbers_distinct():
    """Numbers are identity, not noise — these must never collapse together."""
    from backend.titles import normalize_for_match as n

    assert n("Final Fantasy XII") != n("Final Fantasy XVI")
    assert n("Street Fighter IV") != n("Street Fighter V")
    assert n("Assassin's Creed") != n("Assassin's Creed II")
    assert n("Uncharted 2") != n("Uncharted 3")
    # Roman numerals fold to arabic so both spellings agree
    assert n("God of War II") == n("God of War 2")


def test_normalize_leaves_a_lone_letter_alone():
    """The X in Soldner-X is part of the name. Converting single letters turned
    it into 'soldner 10', which matched nothing."""
    from backend.titles import normalize_for_match as n

    assert "10" not in n("Soldner-X 2")
    assert n("Street Fighter V") == n("STREET FIGHTER V")


def test_normalize_survives_non_latin_titles():
    """A Japanese title must fold to something, not to nothing."""
    from backend.titles import normalize_for_match as n

    assert n("閃乱カグラ SHINOVI VERSUS")
    assert "shinovi versus" in n("閃乱カグラ SHINOVI VERSUS")


def test_trademark_stripped_before_nfkd():
    """Regression: NFKD expands ™ into the letters 'TM', so stripping after it
    left 'Stellar Blade™' as 'stellarbladetm' and broke the Steam-dupe check."""
    from backend.titles import normalize_for_match as n

    assert n("Stellar Blade™") == n("Stellar Blade")


def test_titles_match_tiers():
    """Exact is safe to act on; contained is a suggestion to confirm."""
    from backend.titles import titles_match as m

    # Exact — folding differences only.
    assert m("ABZÛ*#", "ABZU") == "exact"
    assert m("Tekken 6", "TEKKEN 6 Trophy Set") == "exact"
    assert m("Soul Calibur V", "SOULCALIBUR Ⅴ") == "exact"

    # Contained — one side drops a subtitle...
    assert m("Uncharted", "Uncharted: Drake's Fortune") == "contained"
    assert m("Enslaved", "ENSLAVED™: Odyssey to the West™") == "contained"
    # ...or a franchise prefix, in either direction (Sony's is the short one here)
    assert m("The Elder Scrolls V: Skyrim", "Skyrim") == "contained"
    assert m("Stranger's Wrath HD", "Oddworld: Stranger's Wrath HD") == "contained"
    # Sony appends the platform to some titles
    assert m("Grounded", "Grounded PS4 & PS5") == "exact"


def test_titles_match_never_crosses_a_sequel():
    """The whole risk of containment matching. A number in the dropped words
    means a different entry in the series — evidence for #160, where fuzzy
    matching confidently produced every one of these."""
    from backend.titles import titles_match as m

    assert m("Uncharted", "Uncharted 2: Among Thieves") is None
    assert m("Uncharted", "Uncharted 3: Drake's Deception") is None
    assert m("Assassin's Creed", "Assassin's Creed II") is None
    assert m("Final Fantasy XII", "FINAL FANTASY XVI") is None
    assert m("Street Fighter IV", "Street Fighter V") is None
    assert m("God of War II", "God of War") is None
    assert m("Call of Duty: Modern Warfare 2", "Modern Warfare 3") is None
    # A lone short extra word is a different game, not a dropped subtitle.
    assert m("Hitman GO", "HITMAN") is None


def test_titles_match_contained_is_only_a_suggestion():
    """Contained legitimately covers DLC-to-parent, which is NOT the same game.
    Auto-merging would fold separate DLC completions into their base game."""
    from backend.titles import titles_match as m

    assert m("Alan Wake II: Night Springs", "Alan Wake II") == "contained"
    assert m("Nioh 2 - The Tengu's Disciple", "Nioh 2") == "contained"
    assert m("Peggle Nights", "Peggle") == "contained"


def test_purchased_fetch_asks_for_every_platform():
    """The original port asked only for ps4/ps5, so every conclusion about
    'PSN doesn't return PS3/Vita purchases' was really about our own filter
    (#181)."""
    import json as _j

    page = {"data": {"purchasedTitlesRetrieve": {"games": []}}}
    with patch("backend.psn._bearer_get", return_value=page) as mocked:
        psn._fetch_purchased("tok", "acct")
    variables = _j.loads(mocked.call_args.kwargs["params"]["variables"])
    assert "ps3" in variables["platform"]
    assert "ps vita" in variables["platform"]
    assert "psp" in variables["platform"]


def test_purchased_fetch_falls_back_when_sony_rejects_the_wider_list():
    """A rejected platform token must not cost the user their whole crawl."""
    import json as _j

    good = {"data": {"purchasedTitlesRetrieve": {"games": [{"titleId": "CUSA1_00"}]}}}
    calls = []

    def fake(_token, _url, params=None):
        platforms = _j.loads(params["variables"])["platform"]
        calls.append(platforms)
        if "ps3" in platforms:
            return {"errors": [{"message": "unknown platform"}]}
        return good

    with patch("backend.psn._bearer_get", side_effect=fake):
        out = psn._fetch_purchased("tok", "acct")
    assert out == [{"titleId": "CUSA1_00"}]  # fallback result, not an exception
    assert calls[0] != calls[-1]
    assert calls[-1] == ["ps4", "ps5"]


def test_psn_review_page_renders_with_both_layouts(client, db_session, monkeypatch, tmp_path):
    """The cross-play decisions are their own page with a list/card toggle and
    a sticky Save — matching match review and import review, not buried in the
    fetch report."""
    _seed_platforms(db_session)
    token = _signup_and_login(client)
    user = db_session.query(models.User).filter_by(api_token=token).first()
    user.psn_npsso, user.psn_online_id = "n" * 64, "dude"
    db_session.commit()
    merged = [
        {
            "npCommunicationId": "NPWR_R_00",
            "name": "Cross Play Game",
            "displayName": "Cross Play Game",
            "platform": "PS3,PSVITA",
            "sources": ["titles"],
        }
    ]
    _seed_review(db_session, user, merged)

    r = client.get("/tools/psn-review")
    assert r.status_code == 200
    body = r.content
    assert b"Cross Play Game" in body
    # list is the baseline view, with the import-review layout toggle
    assert b"psn-view-toggle" in body
    assert b"psn-review-table" in body
    # a platform checkbox per candidate, in this row's own option group
    assert b'id="psn-opts-NPWR_R_00"' in body
    # Count the rendered checkboxes, not every occurrence of the string — the
    # bulk-select JS also contains an input[name="platforms"] selector.
    assert body.count(b"cgt-psn-plat-check") == 2
    # per-row actions that take effect on click, not a bulk-only save
    assert b"/tools/psn-review/NPWR_R_00/confirm" in body
    assert b"/tools/psn-review/NPWR_R_00/dismiss" in body


def test_psn_review_page_empty_states(client, db_session):
    """Empty state now reads the library and queue, not a file on disk — a
    restored database and the page can't disagree (#157)."""
    _seed_platforms(db_session)
    _signup_and_login(client)
    r = client.get("/tools/psn-review")
    assert b"No PSN sync yet" in r.content


def test_an_empty_review_list_says_whether_the_search_or_the_queue_is_why(client, db_session):
    """ "Every trophy set resolved to a single platform" under a search for
    "final fantasy" answered a question nobody asked."""
    _seed_platforms(db_session)
    token = _signup_and_login(client)
    user = db_session.query(models.User).filter_by(api_token=token).first()
    _seed_review(db_session, user, [{"npCommunicationId": "NPWR_EM_00", "name": "Cross", "platform": "PS3,PS4", "sources": ["titles"]}])
    hx = {"HX-Request": "true"}

    def says(**params):
        return client.get("/tools/psn-review", params={"kind": "cross_play", **params}, headers=hx).text

    assert "Nothing matches &ldquo;final fantasy&rdquo;." in says(q="final fantasy")
    assert "Nothing matches &ldquo;final fantasy&rdquo; on PS4." in says(q="final fantasy", platform="PS4")
    assert "resolved to a single platform" not in says(q="final fantasy")

    psn.confirm_entry_decision(db_session, user, "NPWR_EM_00", ["PS4"])
    assert "Nothing to review. New games land here after a PSN sync." in says()
    assert (
        "Games you&rsquo;ve played with no purchase behind them"
        in client.get("/tools/psn-review", params={"kind": "played_only"}, headers=hx).text
    )


def test_tools_shows_the_psn_review_card(client, db_session, monkeypatch, tmp_path):
    _seed_platforms(db_session)
    token = _signup_and_login(client)
    user = db_session.query(models.User).filter_by(api_token=token).first()
    user.psn_npsso, user.psn_online_id = "n" * 64, "dude"
    db_session.commit()
    merged = [
        {
            "npCommunicationId": "NPWR_T_00",
            "name": "Cross",
            "displayName": "Cross",
            "platform": "PS3,PSVITA",
            "sources": ["titles"],
        }
    ]
    _seed_review(db_session, user, merged)
    r = client.get("/tools")
    # The same card the PSN configure page shows: title strip "Review", the
    # Pending stat, one button. Two tiles that could disagree was the point.
    assert b">PSN review</div>" in r.content and b"Pending" in r.content
    assert b"/tools/psn-review" in r.content


def test_psn_fetch_report_links_out_instead_of_embedding_the_review(client, db_session):
    """Creating library entries doesn't belong inside a summary of the crawl."""
    _seed_platforms(db_session)
    token = _signup_and_login(client)
    user = db_session.query(models.User).filter_by(api_token=token).first()
    user.psn_npsso, user.psn_online_id = "n" * 64, "dude"
    user.psn_last_sync_report = _report_fixture()
    db_session.commit()
    _seed_review(
        db_session,
        user,
        [{"npCommunicationId": "NPWR_L_00", "name": "Cross", "displayName": "Cross", "platform": "PS3,PSVITA", "sources": ["titles"]}],
    )
    r = client.get("/integrations/psn/snapshot-report")
    assert b"/tools/psn-review" in r.content  # links out
    assert b'name="platforms"' not in r.content  # no checkboxes embedded


def test_import_holds_ambiguous_games_back_instead_of_guessing(db_session):
    """Import does the unambiguous work and funnels the rest to review. It
    creates entries and cannot un-create them, so a wrong platform would need
    manual cleanup — better to wait for the user."""
    _seed_platforms(db_session)
    user = _user(db_session, "hold")
    merged = [
        {  # unambiguous — imports straight away
            "titleId": "CUSA1111_00",
            "name": "Clear",
            "displayName": "Clear",
            "platform": "PS4",
            "sources": ["purchased"],
        },
        {  # cross-play with no decision — held back as a review row
            "npCommunicationId": "NPWR_H_00",
            "name": "Ambiguous",
            "displayName": "Ambiguous",
            "platform": "PS3,PS4",
            "sources": ["titles"],
        },
    ]
    result = psn.import_merged(db_session, user, merged)
    assert result["added"] == 1
    assert result["needs_review"] == 1
    assert db_session.query(models.GameRelease).filter_by(source="psn", external_id="CUSA1111_00").count() == 1
    assert db_session.query(models.GameRelease).filter_by(source="psn", external_id="NPWR_H_00").count() == 0

    # Confirming creates exactly what was chosen, and a later sync neither
    # re-asks nor duplicates it.
    psn.confirm_entry_decision(db_session, user, "NPWR_H_00", ["PS3"])
    result = psn.import_merged(db_session, user, merged)
    assert result["needs_review"] == 0
    rels = db_session.query(models.GameRelease).filter_by(source="psn", external_id="NPWR_H_00").all()
    assert [r.platform_id for r in rels] == [models.resolve_platform_id(db_session, "PS3")]


def test_two_trophy_sets_for_one_title_are_two_review_rows(db_session, monkeypatch, tmp_path):
    """Sony returns two Crimsonland sets — 90% and 23% — both declaring the
    identical PS3,PSVITA,PS4, and nothing anywhere says which console each
    covers. They're two real progress records wanting two entries, so they get
    asked about separately, labelled by the only thing that tells them apart."""
    merged = [
        {
            "npCommunicationId": "NPWR06670_00",
            "titleId": "CUSA00426_00",
            "name": "Crimsonland",
            "displayName": "Crimsonland",
            "normalizedName": "crimsonland",
            "platform": "PS3,PSVITA,PS4",
            "trophyProgress": 90,
            "trophies": {"bronze": 21},
            "earnedTrophies": {"bronze": 19},
            "playByCategory": {"ps4_game": 56},
            "sources": ["played", "purchased", "titles"],
        },
        {
            "npCommunicationId": "NPWR06085_00",
            "name": "Crimsonland",
            "displayName": "Crimsonland",
            "normalizedName": "crimsonland",
            "platform": "PS3,PSVITA,PS4",
            "trophyProgress": 23,
            "trophies": {"bronze": 21},
            "earnedTrophies": {"bronze": 5},
            "sources": ["titles"],
        },
    ]
    user = _user(db_session)
    _seed_review(db_session, user, merged)
    rows = psn.import_review_rows(db_session, 1)

    assert len(rows) == 2
    assert [r["set_index"] for r in rows] == [1, 2]
    assert all(r["set_count"] == 2 for r in rows)
    # Trophy progress is the discriminator, so it has to be on the row.
    assert sorted(r["trophy_progress"] for r in rows) == [23, 90]
    assert sorted((r["trophy_earned"], r["trophy_defined"]) for r in rows) == [(5, 21), (19, 21)]


def test_playtime_is_not_attributed_across_several_trophy_sets(db_session, monkeypatch, tmp_path):
    """The 56m of ps4_game play merged onto Crimsonland's 90% set by title
    alone, and that set is the Vita one. With more than one set for a title the
    attribution is unknowable, so the row must not quote it as a platform hint."""
    merged = [
        {
            "npCommunicationId": "NPWR06670_00",
            "name": "Crimsonland",
            "displayName": "Crimsonland",
            "normalizedName": "crimsonland",
            "platform": "PS3,PSVITA,PS4",
            "trophyProgress": 90,
            "playByCategory": {"ps4_game": 56},
            "sources": ["played", "purchased", "titles"],
        },
        {
            "npCommunicationId": "NPWR06085_00",
            "name": "Crimsonland",
            "displayName": "Crimsonland",
            "normalizedName": "crimsonland",
            "platform": "PS3,PSVITA,PS4",
            "trophyProgress": 23,
            "sources": ["titles"],
        },
    ]
    user = _user(db_session)
    _seed_review(db_session, user, merged)
    rows = psn.import_review_rows(db_session, 1)

    played_row = next(r for r in rows if r["trophy_progress"] == 90)
    assert played_row["total_minutes"] == 0
    assert all(o["minutes"] == 0 for o in played_row["options"])
    assert "2 trophy sets" in played_row["reason"]
    assert "PS4" not in played_row["reason"]


def test_psn_review_card_view_has_the_carousel(client, db_session, monkeypatch, tmp_path):
    """Card view is the same stack + sticky arrows + counter as the other
    review queues, not a bespoke layout."""
    _seed_platforms(db_session)
    token = _signup_and_login(client)
    user = db_session.query(models.User).filter_by(api_token=token).first()
    user.psn_npsso, user.psn_online_id = "n" * 64, "dude"
    db_session.commit()
    merged = [
        {
            "npCommunicationId": "NPWR_CARD_00",
            "name": "Cross",
            "displayName": "Cross",
            "platform": "PS3,PSVITA",
            "sources": ["titles"],
        }
    ]
    _seed_review(db_session, user, merged)

    body = client.get("/tools/psn-review?view=card").content
    assert b'id="psn-stack"' in body
    assert b"cgt-match-stage" in body and b"cgt-match-card" in body
    # Paging lives at the screen edges now, not in a bar under the card.
    assert b"cgt-stack-edge--prev" in body and b"cgt-stack-edge--next" in body
    assert b"psnCardNav(-1)" in body and b"psnCardNav(1)" in body
    # No visible counter: "561 pending" is already in the header and on the
    # tab, and the position rides #psn-nav as data for the paging to read.
    assert b'id="psn-nav-counter"' not in body
    assert b'id="psn-nav"' in body and b"data-total=" in body
    # Per-card actions, same contract as the list rows.
    assert b"/tools/psn-review/NPWR_CARD_00/confirm" in body
    assert b"/tools/psn-review/NPWR_CARD_00/dismiss" in body


def _sgdb_stub(monkeypatch, url="https://sgdb/psn-grid.png"):
    from backend import steamgriddb

    monkeypatch.setattr(steamgriddb, "search_games", lambda k, q: [{"id": 1, "name": q}])
    monkeypatch.setattr(
        steamgriddb,
        "get_grids_for_game",
        lambda k, gid, orientation, page=0: [{"url": url}] if orientation == "h" else [],
    )
    monkeypatch.setattr(steamgriddb, "get_heroes_for_game", lambda k, gid, page=0: [{"url": "https://sgdb/psn-hero.png"}])
    monkeypatch.setattr(steamgriddb, "get_logos_for_game", lambda k, gid, page=0: [{"url": "https://sgdb/psn-logo.png"}])
    return steamgriddb


def test_review_thumbnail_gaps_only_asks_about_pending_rows(db_session):
    """Art is fetched for rows still awaiting a decision — not for already
    cached ones, and not for ones the user has actioned."""
    _seed_platforms(db_session)
    user = _user(db_session, "gaps")
    merged = [
        {"npCommunicationId": "NPWR_G1_00", "name": "Ask Me", "displayName": "Ask Me", "platform": "PS3,PS4", "sources": ["titles"]},
        {"npCommunicationId": "NPWR_G2_00", "name": "Got Art", "displayName": "Got Art", "platform": "PS3,PS4", "sources": ["titles"]},
        {"npCommunicationId": "NPWR_G4_00", "name": "Decided", "displayName": "Decided", "platform": "PS3,PS4", "sources": ["titles"]},
    ]
    _seed_review(db_session, user, merged)
    psn.save_review_thumbnails(
        db_session, user.id, {"NPWR_G2_00": {"thumbnail_url": "https://sgdb/already.png", "hero_url": "https://sgdb/h.png"}}
    )
    psn.confirm_entry_decision(db_session, user, "NPWR_G4_00", ["PS4"])

    assert [g["external_id"] for g in psn.review_thumbnail_gaps(db_session, user.id)] == ["NPWR_G1_00"]


def test_fill_psn_review_thumbnails_caches_onto_the_row(db_session, monkeypatch):
    """Review rows have no library entry to hang art on, so the row itself
    carries it — the same job ImportCandidate.thumbnail_url does."""
    steamgriddb = _sgdb_stub(monkeypatch)
    _seed_platforms(db_session)
    user = _user(db_session, "art")
    user.steamgriddb_api_key = "sgdb-key"
    db_session.commit()
    merged = [{"npCommunicationId": "NPWR_A1_00", "name": "Cross", "displayName": "Cross", "platform": "PS3,PS4", "sources": ["titles"]}]
    _seed_review(db_session, user, merged)

    result = steamgriddb.fill_psn_review_thumbnails(db_session, user)
    assert result == {"filled": 1, "no_candidate": 0, "errored": 0}

    # The list gets the grid; the card gets a hero with the logo over it, which
    # is what every other review card shows.
    rows = psn.import_review_rows(db_session, user.id)
    assert rows[0]["image"] == "https://sgdb/psn-grid.png"
    assert rows[0]["hero"] == "https://sgdb/psn-hero.png"
    assert rows[0]["logo"] == "https://sgdb/psn-logo.png"
    # Re-running asks SGDB for nothing — the gap is closed.
    assert psn.review_thumbnail_gaps(db_session, user.id) == []


def test_review_row_prefers_sgdb_art_over_psns_square_icon(db_session):
    """PSN's own image is an icon0.png — the wrong shape for a review card and
    the reason this queue looked nothing like the others."""
    _seed_platforms(db_session)
    user = _user(db_session, "icon")
    merged = [
        {
            "npCommunicationId": "NPWR_I_00",
            "name": "Cross",
            "displayName": "Cross",
            "platform": "PS3,PS4",
            "sources": ["titles"],
            "image": {"url": "https://psn/icon0.png"},
        }
    ]
    _seed_review(db_session, user, merged)
    psn.save_review_thumbnails(
        db_session, user.id, {"NPWR_I_00": {"thumbnail_url": "https://sgdb/grid.png", "hero_url": "https://sgdb/h.png"}}
    )
    assert psn.import_review_rows(db_session, user.id)[0]["image"] == "https://sgdb/grid.png"


def test_fill_psn_review_thumbnails_needs_an_sgdb_key(db_session, monkeypatch, tmp_path):
    from backend import steamgriddb

    user = models.User(name="t2", username="t2", password_hash="x", api_token="tok2")
    db_session.add(user)
    db_session.commit()
    with pytest.raises(ValueError, match="SteamGridDB"):
        steamgriddb.fill_psn_review_thumbnails(db_session, user)


# ─── one-click sync (#157) ─────────────────────────────────────────────────


def _stub_crawl(monkeypatch, purchased=None, titles_=None, played=None):
    """Stub the three PSN feeds + auth so a sync can run end to end offline."""
    monkeypatch.setattr(psn, "_exchange_npsso", lambda npsso: "tok")
    monkeypatch.setattr(psn, "_whoami", lambda tok: ("acct-1", "dude", None))
    monkeypatch.setattr(psn, "_fetch_purchased", lambda tok, acct: purchased or [])
    monkeypatch.setattr(psn, "_fetch_trophy_titles", lambda tok, acct: (titles_ or [], len(titles_ or [])))
    monkeypatch.setattr(psn, "_fetch_played", lambda tok, acct: (played or [], len(played or [])))


def test_sync_attaches_igdb_suggestions_without_a_second_button(db_session, monkeypatch, tmp_path):
    """A row that says only "held back for review" is a chore, not a review —
    the user still has to work out what the game actually is.

    So the lookup runs INSIDE the sync (#180): the suggestion is already
    attached the first time the queue is opened, and there is no second job to
    remember to press."""
    _seed_platforms(db_session)
    # The lookup is platform-scoped, so the Vita needs its IGDB id to resolve.
    db_session.add(models.Platform(name="PSVITA", display_name="PlayStation Vita", igdb_id=46))
    monkeypatch.setattr(psn, "DATA_DIR", str(tmp_path))
    user = models.User(name="chain", username="chain", password_hash="x", api_token="ctok", psn_npsso="n" * 64, psn_online_id="dude")
    user.twitch_client_id, user.twitch_client_secret = "cid", "sec"
    db_session.add(user)
    db_session.commit()

    _stub_crawl(
        monkeypatch,
        titles_=[
            {"npCommunicationId": "NPWR09999_00", "trophyTitleName": "SHINOVI VERSUS", "trophyTitlePlatform": "PSVITA", "progress": 20}
        ],
    )

    def fake_search(term, platform_ids):
        return [{"id": 77, "name": "Senran Kagura: Shinovi Versus", "platform_ids": platform_ids, "game_type": 0}]

    orig = psn._igdb_search_adapter
    psn._igdb_search_adapter = lambda *a, **k: fake_search
    try:
        result = psn.sync_library(db_session, user)
    finally:
        psn._igdb_search_adapter = orig

    cand = db_session.query(models.PsnReviewCandidate).filter_by(external_id="NPWR09999_00").one()
    assert cand.proposed_title == "Senran Kagura: Shinovi Versus", "the sync itself should have asked IGDB"
    assert cand.proposed_igdb_id == 77
    assert "proposals" in result, "and report what it found alongside the library delta"


def test_sync_library_crawls_and_creates_entries_in_one_step(db_session, monkeypatch, tmp_path):
    """#157: one click crawls PSN and adds what it can place, the Steam way —
    no separate import run standing between the crawl and the library."""
    _seed_platforms(db_session)
    monkeypatch.setattr(psn, "DATA_DIR", str(tmp_path))
    user = models.User(name="s", username="s", password_hash="x", api_token="stok", psn_npsso="n" * 64, psn_online_id="dude")
    db_session.add(user)
    db_session.commit()
    _stub_crawl(
        monkeypatch,
        purchased=[{"name": "Solo Game", "titleId": "CUSA1111_00", "platform": "PS4", "membership": "NONE"}],
    )

    result = psn.sync_library(db_session, user)

    assert result["added"] == 1
    assert db_session.query(models.GameRelease).filter_by(source="psn", external_id="CUSA1111_00").count() == 1
    # The crawl's report rides along so one toast can describe both halves.
    assert result["report"]["merged_total"] == 1


def test_sync_holds_ambiguous_games_back_for_review(db_session, monkeypatch, tmp_path):
    """The write is unguarded now, so the safety has to live in the split: a
    cross-play set PSN can't place is still never guessed at."""
    _seed_platforms(db_session)
    monkeypatch.setattr(psn, "DATA_DIR", str(tmp_path))
    user = models.User(name="s2", username="s2", password_hash="x", api_token="stok2", psn_npsso="n" * 64, psn_online_id="dude")
    db_session.add(user)
    db_session.commit()
    _stub_crawl(
        monkeypatch,
        titles_=[
            {
                "npCommunicationId": "NPWR_SY_00",
                "trophyTitleName": "Cross Play",
                "trophyTitlePlatform": "PS3,PSVITA,PS4",
                "definedTrophies": {"bronze": 1},
                "earnedTrophies": {"bronze": 1},
                "progress": 100,
            }
        ],
    )

    result = psn.sync_library(db_session, user)

    assert result["added"] == 0
    assert result["needs_review"] == 1
    assert db_session.query(models.GameRelease).filter_by(source="psn", external_id="NPWR_SY_00").count() == 0
    assert [r["name"] for r in psn.import_review_rows(db_session, user.id)] == ["Cross Play"]


def test_resync_keeps_review_decisions_and_cached_art(db_session, monkeypatch, tmp_path):
    """Decisions and cached art live on the review row, so a re-sync keeps them
    for free. Under the old snapshot file a crawl rewrote the whole thing and
    silently discarded both — which one-click made routine (#157)."""
    _seed_platforms(db_session)
    monkeypatch.setattr(psn, "DATA_DIR", str(tmp_path))
    user = _user(db_session, "resync")
    trophy_set = [
        {
            "npCommunicationId": "NPWR_RS_00",
            "trophyTitleName": "Cross Play",
            "trophyTitlePlatform": "PS3,PS4",
            "definedTrophies": {"bronze": 1},
            "earnedTrophies": {"bronze": 1},
            "progress": 100,
        }
    ]
    _stub_crawl(monkeypatch, titles_=trophy_set)
    psn.sync_library(db_session, user)

    # User answers the question, and the art job caches a grid.
    psn.confirm_entry_decision(db_session, user, "NPWR_RS_00", ["PS4"])
    psn.save_review_thumbnails(
        db_session, user.id, {"NPWR_RS_00": {"thumbnail_url": "https://sgdb/kept.png", "hero_url": "https://sgdb/h.png"}}
    )
    assert psn.import_review_rows(db_session, user.id) == []

    psn.sync_library(db_session, user)

    cand = db_session.query(models.PsnReviewCandidate).filter_by(user_id=user.id, external_id="NPWR_RS_00").one()
    assert cand.status == "confirmed"
    assert cand.chosen_platforms == ["PS4"]
    assert cand.thumbnail_url == "https://sgdb/kept.png"
    assert psn.import_review_rows(db_session, user.id) == []  # not re-asked
    assert psn.review_thumbnail_gaps(db_session, user.id) == []  # art not re-fetched


def test_sync_toast_reports_every_review_queue(db_session):
    """One job means one toast, so it's the only place the three queues can be
    surfaced. A count silently missing here is work the user never hears about."""
    from backend import integrations

    user = models.User(name="s4", username="s4", password_hash="x", api_token="stok4")
    db_session.add(user)
    db_session.commit()
    msg = integrations._format_sync_result(
        db_session,
        user,
        "psn_sync",
        {
            "added": 12,
            "updated": 3,
            "skipped_no_platform": 0,
            "skipped_no_id": 0,
            "skipped_non_game": 0,
            "skipped_conflict": 0,
            "needs_review": 54,
            "played_only_pending": 7,
            "match_candidates": 9,
        },
    )
    assert "PSN sync complete" in msg
    assert "+12 entries" in msg
    assert "54 cross-play games need a platform" in msg
    assert "7 played-only games" in msg
    assert "9 possible duplicates" in msg


def _run_psn_sync_job(db_session, monkeypatch, user, result):
    """Drive _run_sync_job for a stubbed psn_sync and return the jobs it spawned."""
    import asyncio

    from backend import integrations, jobs
    from backend import psn as psn_mod

    jobs.clear_all()
    monkeypatch.setattr(psn_mod, "sync_library", lambda db, u: result)

    async def _noop(*a, **k):
        return None

    monkeypatch.setattr(integrations, "_run_sgdb_fill_all_job", _noop)
    db_session.close = lambda: None

    job = jobs.create(user_id=user.id, kind="psn_sync", label="Library sync")
    with patch("backend.integrations.SessionLocal", return_value=db_session):
        asyncio.run(integrations._run_sync_job(job.id, user.id, "psn_sync"))
    return {j.kind for j in jobs.active_jobs_for(user.id)}


def test_sync_chains_store_metadata_when_it_added_entries(db_session, monkeypatch):
    """Store metadata is part of syncing, not a step to remember afterwards."""
    user = _user(db_session, "chain")
    kinds = _run_psn_sync_job(db_session, monkeypatch, user, {**_psn_import_result(), "added": 5})
    assert "psn_store_refresh" in kinds


def test_sync_chains_store_metadata_and_trophies_even_when_nothing_was_added(db_session, monkeypatch):
    """Both passes self-gate -- store records by a 30-day staleness window,
    trophies by Sony's last-earned stamp -- so a no-op sync spends nothing on
    them, and a stale record or a new platinum is picked up without a button
    for each (#168, #136)."""
    user = _user(db_session, "nochain")
    kinds = _run_psn_sync_job(db_session, monkeypatch, user, {**_psn_import_result(), "added": 0})
    # The harness sees the chain's first job; the full order is asserted in
    # test_psn_sync_followups_run_in_sequence_store_metadata_first.
    assert "psn_store_refresh" in kinds


def test_tools_card_counts_both_review_queues(client, db_session):
    """Two tabs, one card — a count covering only cross-play would under-report
    the work and send the user to a page with more waiting than it promised."""
    _seed_platforms(db_session)
    token = _signup_and_login(client)
    user = db_session.query(models.User).filter_by(api_token=token).first()
    user.psn_npsso, user.psn_online_id = "n" * 64, "dude"
    db_session.commit()

    _seed_review(
        db_session,
        user,
        [{"npCommunicationId": "NPWR_TC_00", "name": "Cross", "displayName": "Cross", "platform": "PS3,PS4", "sources": ["titles"]}],
    )
    _seed_review(
        db_session,
        user,
        [
            {
                "titleId": "PPSA_TC_00",
                "name": "Disc Game",
                "displayName": "Disc Game",
                "category": "ps5_native_game",
                "playDuration": "PT20H0M0S",
                "playCount": 30,
                "sources": ["played"],
            }
        ],
        kind="played_only",
    )

    from backend.pages import _psn_pending

    assert _psn_pending(db_session, user) == 2
    body = client.get("/tools").content
    # Both queues on the card, as the configure page shows them.
    assert b"Pending" in body and b"Played only" in body


def test_review_tabs_carry_the_view_and_reset_the_platform_filter(client, db_session):
    """A platform chosen on the cross-play tab means nothing on played-only and
    would silently empty it."""
    _seed_platforms(db_session)
    token = _signup_and_login(client)
    user = db_session.query(models.User).filter_by(api_token=token).first()
    user.psn_npsso, user.psn_online_id = "n" * 64, "dude"
    db_session.commit()
    _seed_review(
        db_session,
        user,
        [
            {
                "titleId": "PPSA_TB_00",
                "name": "Disc Game",
                "displayName": "Disc Game",
                "category": "ps5_native_game",
                "playDuration": "PT20H0M0S",
                "playCount": 30,
                "sources": ["played"],
            }
        ],
        kind="played_only",
    )

    body = client.get("/tools/psn-review?kind=played_only&view=card").content
    assert b'id="psn-stack"' in body
    # Paging lives at the screen edges now, not in a bar under the card.
    assert b"cgt-stack-edge--prev" in body and b"cgt-stack-edge--next" in body
    assert b"/tools/psn-review/PPSA_TB_00/played-only/import" in body
    # The filter form carries the kind so the view toggle doesn't drop the tab.
    assert b'id="psn-kind-field"' in body
    assert b"psnSetKind" in body


def test_enrichment_fires_only_once_the_review_queue_empties(db_session, monkeypatch):
    """Rows confirmed after a sync miss its enrichment pass, so the review runs
    one itself — when the LAST row is decided, not on every click. Clicking
    through 54 rows must not spawn 54 pairs of jobs."""
    from backend import integrations, jobs
    from backend import pages_match_review as pmr

    _seed_platforms(db_session)
    jobs.clear_all()
    user = _user(db_session, "enrich")
    _seed_review(
        db_session,
        user,
        [
            {"npCommunicationId": "NPWR_E1_00", "name": "One", "displayName": "One", "platform": "PS3,PS4", "sources": ["titles"]},
            {"npCommunicationId": "NPWR_E2_00", "name": "Two", "displayName": "Two", "platform": "PS3,PS4", "sources": ["titles"]},
        ],
    )

    fired = []
    monkeypatch.setattr(integrations, "kick_psn_enrichment", lambda u: fired.append(u.id))

    # One row left pending — nothing fires yet.
    psn.confirm_entry_decision(db_session, user, "NPWR_E1_00", ["PS4"])
    pmr._maybe_enrich(db_session, user)
    assert fired == []

    # Last row decided — one pass.
    psn.confirm_entry_decision(db_session, user, "NPWR_E2_00", ["PS4"])
    pmr._maybe_enrich(db_session, user)
    assert fired == [user.id]


def test_review_pending_count_spans_both_queues(db_session):
    _seed_platforms(db_session)
    user = _user(db_session, "count")
    _seed_review(
        db_session,
        user,
        [{"npCommunicationId": "NPWR_PC_00", "name": "Cross", "displayName": "Cross", "platform": "PS3,PS4", "sources": ["titles"]}],
    )
    _seed_review(
        db_session,
        user,
        [{"titleId": "PPSA_PC_00", "name": "Disc", "displayName": "Disc", "category": "ps5_native_game", "sources": ["played"]}],
        kind="played_only",
    )
    assert psn.review_pending_count(db_session, user.id) == 2

    psn.dismiss_entry_decision(db_session, user, "NPWR_PC_00")
    assert psn.review_pending_count(db_session, user.id) == 1


def test_tools_psn_card_syncs_from_the_card_like_steam(client, db_session):
    """Parity with the Steam card. Sending the user to a config page to press
    the button they came for is what made this feel two-step (#157)."""
    _seed_platforms(db_session)
    token = _signup_and_login(client)
    user = db_session.query(models.User).filter_by(api_token=token).first()
    user.psn_npsso, user.psn_online_id = "n" * 64, "dude"
    db_session.commit()

    body = client.get("/tools").content
    assert b'hx-post="/integrations/psn/sync"' in body
    assert b"Configure" in body


def test_tools_psn_card_offers_setup_not_sync_without_credentials(client, db_session):
    """No credentials, no Sync button — it could only fail."""
    _seed_platforms(db_session)
    _signup_and_login(client)
    body = client.get("/tools").content
    assert b'hx-post="/integrations/psn/sync"' not in body


def test_review_search_and_sort(client, db_session):
    """Same filter affordances as import review: search by title, plus a sort
    whose options differ per queue."""
    _seed_platforms(db_session)
    token = _signup_and_login(client)
    user = db_session.query(models.User).filter_by(api_token=token).first()
    user.psn_npsso, user.psn_online_id = "n" * 64, "dude"
    db_session.commit()
    _seed_review(
        db_session,
        user,
        [
            {
                "npCommunicationId": "NPWR_S1_00",
                "name": "Alpha Game",
                "displayName": "Alpha Game",
                "platform": "PS3,PS4",
                "trophyProgress": 10,
                "sources": ["titles"],
            },
            {
                "npCommunicationId": "NPWR_S2_00",
                "name": "Zeta Game",
                "displayName": "Zeta Game",
                "platform": "PS3,PS4",
                "trophyProgress": 90,
                "sources": ["titles"],
            },
        ],
    )

    # Search narrows to one.
    body = client.get("/tools/psn-review?q=zeta").content
    assert b"Zeta Game" in body and b"Alpha Game" not in body

    # Default sort is title; progress sort puts the 90% row first.
    order = client.get("/tools/psn-review?sort=progress").content
    assert order.index(b"Zeta Game") < order.index(b"Alpha Game")
    order = client.get("/tools/psn-review?sort=name").content
    assert order.index(b"Alpha Game") < order.index(b"Zeta Game")

    # An unknown sort key falls back to title rather than arbitrary order.
    order = client.get("/tools/psn-review?sort=nonsense").content
    assert order.index(b"Alpha Game") < order.index(b"Zeta Game")

    # Sort options are per-queue, and ride along OOB on an HX swap because the
    # select lives outside the swap target.
    hx = client.get("/tools/psn-review?kind=played_only", headers={"HX-Request": "true"}).content
    assert b'hx-swap-oob="true"' in hx
    assert b"Playtime" in hx and b"Trophy progress" not in hx


def test_cross_buy_reference_restricts_defaults_on_both_axes(db_session, monkeypatch, tmp_path):
    """The reference file exists for what Sony's API can't express. Two
    independent axes break the offer-everything default, and either one is
    enough: separate trophy lists (this set covers ONE platform) or separate
    purchases (owning one implies nothing about the rest)."""
    import json as _j

    ref = tmp_path / "psn_cross_buy.json"
    ref.write_text(
        _j.dumps(
            {
                "titles": [
                    {"title": "Split Lists", "shared_trophies": False, "cross_buy": None, "notes": "Separate lists."},
                    {"title": "Paid Twice", "shared_trophies": True, "cross_buy": False, "notes": "Sold separately."},
                    {"title": "Real Cross Buy", "shared_trophies": True, "cross_buy": True, "notes": "One purchase, both."},
                ]
            }
        )
    )
    monkeypatch.setattr(psn, "_CROSS_BUY_PATH", str(ref))
    monkeypatch.setattr(psn, "_cross_buy_cache", None)

    _seed_platforms(db_session)
    db_session.add(models.Platform(name="PSVITA", display_name="PlayStation Vita"))
    db_session.commit()
    user = _user(db_session, "xbuy")

    def row(name, **extra):
        return {
            "npCommunicationId": f"NPWR_{abs(hash(name)) % 9999}_00",
            "name": name,
            "displayName": name,
            "normalizedName": psn._normalized_name(name),
            "platform": "PS4,PSVITA",
            "sources": ["titles"],
            **extra,
        }

    _seed_review(db_session, user, [row("Split Lists"), row("Paid Twice"), row("Real Cross Buy")])
    by_name = {r["name"]: r for r in psn.import_review_rows(db_session, user.id)}

    # Only the not-cross-buy row restricts. Separate trophy lists say nothing
    # about OWNERSHIP — Axiom Verge and Bastion have per-platform lists AND
    # cross-buy, so both copies are genuinely owned and both belong.
    paid = by_name["Paid Twice"]
    assert [o["platform"] for o in paid["options"]] == ["PS4", "PSVITA"]
    # Nothing pre-ticked and the reason says why. That IS the restriction --
    # the row used to also carry a "restricted" boolean, which no view read.
    assert [o["platform"] for o in paid["options"] if o["selected"]] == []
    assert "Sold separately" in paid["reason"]

    split = by_name["Split Lists"]
    assert all(o["selected"] for o in split["options"])
    assert "Sold separately" not in (split["reason"] or "")

    # A confirmed cross-buy title changes nothing — that's already the default.
    assert all(o["selected"] for o in by_name["Real Cross Buy"]["options"])
    assert "Sold separately" not in (by_name["Real Cross Buy"]["reason"] or "")


def test_restricted_row_still_credits_the_platform_you_bought(db_session, monkeypatch, tmp_path):
    """A purchase names the SKU bought — the only per-platform entitlement
    signal left once a trophy set has overwritten the platform string. Without
    it a bought-on-PS4 row would pre-tick nothing at all."""
    import json as _j

    ref = tmp_path / "psn_cross_buy.json"
    ref.write_text(_j.dumps({"titles": [{"title": "Split Lists", "shared_trophies": True, "cross_buy": False, "notes": ""}]}))
    monkeypatch.setattr(psn, "_CROSS_BUY_PATH", str(ref))
    monkeypatch.setattr(psn, "_cross_buy_cache", None)

    _seed_platforms(db_session)
    db_session.add(models.Platform(name="PSVITA", display_name="PlayStation Vita"))
    db_session.commit()
    user = _user(db_session, "bought")
    _seed_review(
        db_session,
        user,
        [
            {
                "npCommunicationId": "NPWR_B_00",
                "titleId": "CUSA02052_00",
                "name": "Split Lists",
                "displayName": "Split Lists",
                "normalizedName": psn._normalized_name("Split Lists"),
                "platform": "PS4,PSVITA",
                "sources": ["purchased", "titles"],
            }
        ],
    )
    row = psn.import_review_rows(db_session, user.id)[0]
    assert [o["platform"] for o in row["options"] if o["selected"]] == ["PS4"]


def test_missing_cross_buy_reference_degrades_to_no_exceptions(monkeypatch, tmp_path):
    """A sync must never fail because reference data is absent or malformed."""
    monkeypatch.setattr(psn, "_CROSS_BUY_PATH", str(tmp_path / "nope.json"))
    monkeypatch.setattr(psn, "_cross_buy_cache", None)
    assert psn.cross_buy_exception({"displayName": "Anything"}) is None

    bad = tmp_path / "bad.json"
    bad.write_text("{not json")
    monkeypatch.setattr(psn, "_CROSS_BUY_PATH", str(bad))
    monkeypatch.setattr(psn, "_cross_buy_cache", None)
    assert psn.cross_buy_exception({"displayName": "Anything"}) is None


def test_shipped_cross_buy_reference_is_valid_and_ignores_unverified():
    """The file that actually ships parses, and `_unverified` never applies."""
    psn._cross_buy_cache = None
    index = psn._load_cross_buy()
    assert index["by_title"], "shipped reference should carry entries"
    assert psn.cross_buy_exception({"displayName": "Dragon's Crown"})["cross_buy"] is False
    # Parked claims must never RESTRICT. Some are separately confirmed as
    # cross-buy by the bulk list (Sly Cooper), which is fine — that only
    # reinforces the permissive default. What's parked is the unverified
    # *restriction* (its claimed one-way asymmetry), and that must not apply.
    for name in ("Terraria", "Sly Cooper: Thieves in Time", "Volume", "Helldivers"):
        hit = psn.cross_buy_exception({"displayName": name})
        assert hit is None or hit["restricts"] is False, name
    psn._cross_buy_cache = None


def test_curated_exception_beats_the_bulk_cross_buy_list(db_session, monkeypatch, tmp_path):
    """The confirmed-cross-buy list is bulk reference data; a curated entry is a
    deliberate correction. If both match, the correction has to win — otherwise
    a title appearing on both lists would silently lose its restriction."""
    import json as _j

    ref = tmp_path / "psn_cross_buy.json"
    ref.write_text(
        _j.dumps(
            {
                "titles": [{"title": "Contested Game", "shared_trophies": True, "cross_buy": False, "notes": "Sold separately."}],
                "cross_buy_confirmed": {"titles": ["Contested Game", "Plain Game"]},
            }
        )
    )
    monkeypatch.setattr(psn, "_CROSS_BUY_PATH", str(ref))
    monkeypatch.setattr(psn, "_cross_buy_cache", None)

    contested = psn.cross_buy_exception({"displayName": "Contested Game"})
    assert contested["cross_buy"] is False and contested["restricts"] is True
    plain = psn.cross_buy_exception({"displayName": "Plain Game"})
    assert plain["cross_buy"] is True and plain["restricts"] is False
    psn._cross_buy_cache = None


def test_shipped_reference_confirms_the_bulk_list_without_restricting():
    """A confirmed cross-buy title reinforces the default; it must never
    restrict, since restricting is what costs the user an entry they own."""
    psn._cross_buy_cache = None
    hit = psn.cross_buy_exception({"displayName": "Spelunky"})
    assert hit["cross_buy"] is True
    assert hit["restricts"] is False
    # ...while a curated no-cross-buy title still restricts.
    assert psn.cross_buy_exception({"displayName": "Dragon's Crown"})["restricts"] is True
    psn._cross_buy_cache = None


def test_regional_overrides_beat_the_eu_bulk_list_without_catching_siblings():
    """Sony's late PS2-collection Vita ports were cross-buy in EU and not in
    North America — the one place the two source lists genuinely disagree. The
    curated cross_buy=false has to beat the EU bulk confirmation.

    And it must not bleed onto the similarly-named separate games: Thieves in
    Time and Full Frontal Assault were cross-buy in both regions."""
    psn._cross_buy_cache = None
    for name in (
        "The Sly Trilogy",
        "The Sly Collection",
        "The Jak and Daxter Trilogy",
        "Jak and Daxter Collection",
        "The Ratchet & Clank Trilogy",
        "Ratchet & Clank Collection",
    ):
        hit = psn.cross_buy_exception({"displayName": name})
        assert hit is not None, name
        assert hit["cross_buy"] is False and hit["restricts"] is True, name
        assert "REGIONAL" in hit["notes"], name

    for name in ("Sly Cooper: Thieves in Time", "Ratchet & Clank: Full Frontal Assault"):
        hit = psn.cross_buy_exception({"displayName": name})
        assert hit["cross_buy"] is True and hit["restricts"] is False, name
    psn._cross_buy_cache = None


def test_review_page_is_never_cached(client, db_session):
    """Rows are derived live from the candidates and the cross-buy reference, so
    a reload is the refresh — but WKWebView caches header-less GETs and would
    pin a stale queue in a shell with no user-facing reload."""
    _seed_platforms(db_session)
    token = _signup_and_login(client)
    user = db_session.query(models.User).filter_by(api_token=token).first()
    user.psn_npsso, user.psn_online_id = "n" * 64, "dude"
    db_session.commit()
    assert client.get("/tools/psn-review").headers["cache-control"] == "no-store"
    assert client.get("/tools/psn-review", headers={"HX-Request": "true"}).headers["cache-control"] == "no-store"


def test_card_art_is_a_hero_with_a_logo_not_a_cropped_grid(db_session, monkeypatch):
    """The card hero box is shaped 96/22 for SGDB hero art (~1920x620). Feeding
    it a horizontal grid (460x215) cropped half the image away — titles came out
    sliced through the middle. Fetch the right shape rather than reshaping the
    box: hero plus logo overlay, same as import review and the detail pane."""
    steamgriddb = _sgdb_stub(monkeypatch)
    _seed_platforms(db_session)
    user = _user(db_session, "hero")
    user.steamgriddb_api_key = "sgdb-key"
    db_session.commit()
    _seed_review(
        db_session,
        user,
        [{"npCommunicationId": "NPWR_H1_00", "name": "Cross", "displayName": "Cross", "platform": "PS3,PS4", "sources": ["titles"]}],
    )
    steamgriddb.fill_psn_review_thumbnails(db_session, user)

    cand = db_session.query(models.PsnReviewCandidate).filter_by(user_id=user.id, external_id="NPWR_H1_00").one()
    assert cand.hero_url == "https://sgdb/psn-hero.png"
    assert cand.logo_url == "https://sgdb/psn-logo.png"
    assert cand.thumbnail_url == "https://sgdb/psn-grid.png"


def test_rows_cached_before_hero_art_get_topped_up(db_session, monkeypatch):
    """Rows filled when only a grid was fetched have a thumbnail but no hero.
    They must still count as gaps or they'd never get card art at all."""
    steamgriddb = _sgdb_stub(monkeypatch)
    _seed_platforms(db_session)
    user = _user(db_session, "topup")
    user.steamgriddb_api_key = "sgdb-key"
    db_session.commit()
    _seed_review(
        db_session,
        user,
        [{"npCommunicationId": "NPWR_T1_00", "name": "Cross", "displayName": "Cross", "platform": "PS3,PS4", "sources": ["titles"]}],
    )
    # Simulate the old cache shape: grid only.
    psn.save_review_thumbnails(db_session, user.id, {"NPWR_T1_00": {"thumbnail_url": "https://sgdb/old-grid.png"}})
    assert [g["external_id"] for g in psn.review_thumbnail_gaps(db_session, user.id)] == ["NPWR_T1_00"]

    steamgriddb.fill_psn_review_thumbnails(db_session, user)
    assert psn.review_thumbnail_gaps(db_session, user.id) == []


def test_hero_fetch_failure_keeps_the_thumbnail(db_session, monkeypatch):
    """Hero and logo are cosmetic extras — losing them must not cost the
    thumbnail already in hand, or a flaky call blanks the list view too."""
    from backend import steamgriddb

    _seed_platforms(db_session)
    user = _user(db_session, "flaky")
    user.steamgriddb_api_key = "sgdb-key"
    db_session.commit()
    monkeypatch.setattr(steamgriddb, "search_games", lambda k, q: [{"id": 1, "name": q}])
    monkeypatch.setattr(steamgriddb, "get_grids_for_game", lambda k, gid, orientation, page=0: [{"url": "https://sgdb/g.png"}])

    def boom(*a, **k):
        raise RuntimeError("SGDB 503")

    monkeypatch.setattr(steamgriddb, "get_heroes_for_game", boom)
    monkeypatch.setattr(steamgriddb, "get_logos_for_game", boom)

    art = steamgriddb._placeholder_art("sgdb-key", "Anything")
    assert art == {"thumbnail_url": "https://sgdb/g.png"}


def test_bulk_confirm_uses_each_row_s_own_platform_selection(client, db_session):
    """The point of the cross-buy reference is that most rows arrive pre-ticked
    correctly, so bulk confirm carries a per-row platform list rather than just
    ids — otherwise it could only guess what to create."""
    import json as _j

    _seed_platforms(db_session)
    db_session.add(models.Platform(name="PSVITA", display_name="PlayStation Vita"))
    db_session.commit()
    token = _signup_and_login(client)
    user = db_session.query(models.User).filter_by(api_token=token).first()
    user.psn_npsso, user.psn_online_id = "n" * 64, "dude"
    db_session.commit()
    _seed_review(
        db_session,
        user,
        [
            {"npCommunicationId": "NPWR_BC1_00", "name": "Both", "displayName": "Both", "platform": "PS4,PSVITA", "sources": ["titles"]},
            {"npCommunicationId": "NPWR_BC2_00", "name": "One", "displayName": "One", "platform": "PS4,PSVITA", "sources": ["titles"]},
            {
                "npCommunicationId": "NPWR_BC3_00",
                "name": "Untouched",
                "displayName": "Untouched",
                "platform": "PS4,PS3",
                "sources": ["titles"],
            },
        ],
    )

    payload = _j.dumps({"NPWR_BC1_00": ["PS4", "PSVITA"], "NPWR_BC2_00": ["PS4"]})
    r = client.post("/tools/psn-review/bulk-confirm", data={"selections": payload})
    assert r.status_code == 200
    assert b"Confirmed 2 games" in r.content
    assert b"added 3 library entries" in r.content

    assert db_session.query(models.GameRelease).filter_by(source="psn", external_id="NPWR_BC1_00").count() == 2
    assert db_session.query(models.GameRelease).filter_by(source="psn", external_id="NPWR_BC2_00").count() == 1
    # An unselected row is untouched and stays in the queue.
    assert [r_["external_id"] for r_ in psn.import_review_rows(db_session, user.id)] == ["NPWR_BC3_00"]


def test_bulk_confirm_drops_platforms_the_trophy_set_does_not_cover(client, db_session):
    """A stale page can post anything, and an entry this can't un-create is the
    expensive mistake — so the per-row validation still applies in bulk."""
    import json as _j

    _seed_platforms(db_session)
    token = _signup_and_login(client)
    user = db_session.query(models.User).filter_by(api_token=token).first()
    user.psn_npsso, user.psn_online_id = "n" * 64, "dude"
    db_session.commit()
    _seed_review(
        db_session,
        user,
        [{"npCommunicationId": "NPWR_BV_00", "name": "Guard", "displayName": "Guard", "platform": "PS3,PS4", "sources": ["titles"]}],
    )
    client.post("/tools/psn-review/bulk-confirm", data={"selections": _j.dumps({"NPWR_BV_00": ["PS5", "PS4"]})})
    rels = db_session.query(models.GameRelease).filter_by(source="psn", external_id="NPWR_BV_00").all()
    assert [r.platform_id for r in rels] == [models.resolve_platform_id(db_session, "PS4")]


def test_bulk_dismiss_clears_rows_without_creating_anything(client, db_session):
    _seed_platforms(db_session)
    token = _signup_and_login(client)
    user = db_session.query(models.User).filter_by(api_token=token).first()
    user.psn_npsso, user.psn_online_id = "n" * 64, "dude"
    db_session.commit()
    _seed_review(
        db_session,
        user,
        [
            {"npCommunicationId": "NPWR_BD1_00", "name": "A", "displayName": "A", "platform": "PS3,PS4", "sources": ["titles"]},
            {"npCommunicationId": "NPWR_BD2_00", "name": "B", "displayName": "B", "platform": "PS3,PS4", "sources": ["titles"]},
        ],
    )
    r = client.post("/tools/psn-review/bulk-dismiss", data={"keys": "NPWR_BD1_00,NPWR_BD2_00"})
    assert b"Dismissed 2 games" in r.content
    assert db_session.query(models.GameRelease).filter_by(source="psn").count() == 0
    assert psn.import_review_rows(db_session, user.id) == []


def test_bulk_endpoints_reject_an_empty_payload(client, db_session):
    _seed_platforms(db_session)
    _signup_and_login(client)
    assert client.post("/tools/psn-review/bulk-confirm", data={"selections": ""}).status_code == 422
    assert client.post("/tools/psn-review/bulk-confirm", data={"selections": "{not json"}).status_code == 422
    assert client.post("/tools/psn-review/bulk-dismiss", data={"keys": ""}).status_code == 422


def test_bulk_mode_button_only_where_it_applies(client, db_session):
    """Card view shows one row at a time and played-only rows take three
    different actions — neither has anything to bulk."""
    _seed_platforms(db_session)
    token = _signup_and_login(client)
    user = db_session.query(models.User).filter_by(api_token=token).first()
    user.psn_npsso, user.psn_online_id = "n" * 64, "dude"
    db_session.commit()
    _seed_review(
        db_session,
        user,
        [{"npCommunicationId": "NPWR_BM_00", "name": "A", "displayName": "A", "platform": "PS3,PS4", "sources": ["titles"]}],
    )
    body = client.get("/tools/psn-review").content
    assert b'id="psn-select-toggle"' in body
    assert b'id="psn-select-toggle" hidden' not in body.replace(b"\n", b" ")
    # Card view hides it.
    assert b"hidden" in client.get("/tools/psn-review?view=card").content


def test_each_service_gets_its_own_progress_indicator(client, db_session):
    """#sync-indicator was one global id and the poller rendered active_jobs[0]
    into it, so concurrent jobs overwrote each other — and on Tools that one
    indicator sat inside the Steam card, captioning PSN work as Steam's."""
    from backend import jobs

    _seed_platforms(db_session)
    token = _signup_and_login(client)
    user = db_session.query(models.User).filter_by(api_token=token).first()
    jobs.clear_all()
    jobs.update(jobs.create(user_id=user.id, kind="psn_sync", label="Library sync").id, status=jobs.JobStatus.RUNNING)
    jobs.update(jobs.create(user_id=user.id, kind="sgdb_fill_all", label="Artwork fill").id, status=jobs.JobStatus.RUNNING)

    body = client.get("/integrations/jobs/poll").text
    # Split rather than regex: each block contains nested divs, so a non-greedy
    # match to the first </div> stops inside the spinner.
    blocks = {}
    for chunk in body.split('<div id="sync-indicator-')[1:]:
        name, _, rest = chunk.partition('"')
        blocks[name] = rest.split('<div id="sync-indicator')[0]

    # Both run at once and each lands in its own target.
    assert "Library sync in progress" in blocks["psn"]
    assert "Artwork fill in progress" in blocks["artwork"]
    # Steam has nothing running — its target is still emitted (empty), so a
    # finished job's spinner is actively cleared rather than left behind.
    assert "steam" in blocks
    assert "in progress" not in blocks["steam"]
    jobs.clear_all()


def test_job_service_falls_back_rather_than_hiding_a_new_kind():
    """An unmapped kind must land somewhere visible, not vanish."""
    from backend import integrations

    assert integrations.job_service("psn_sync") == "psn"
    assert integrations.job_service("steam_sync_full") == "steam"
    assert integrations.job_service("something_new") == "other"


def test_js_toast_markup_matches_the_server_toast():
    """All toast styling hangs off .toast-success / .toast-danger. The JS
    builder used its own markup with an inline colour and no kind class, so
    every JS-raised toast (cookie refresh, NPSSO refresh) rendered with no
    background — the transparent green one."""
    js = open("frontend/static/js/app.js").read()
    fn = js[js.index("function cgtToast(") : js.index("function _initToast(")]
    assert "'toast toast-' + kind + ' align-items-center show'" in fn
    assert "btn-close-white" not in fn
    assert 'style="color:' not in fn
    # Messages interpolate shell error strings — never parsed as markup.
    assert ".textContent = message" in fn


def test_played_only_rows_carry_the_same_art_as_cross_play(db_session, monkeypatch):
    """Both queues are rows of the same table with the same art columns, and the
    fill job never distinguished them — only the templates did, which left one
    queue looking unfinished next to the other."""
    steamgriddb = _sgdb_stub(monkeypatch)
    _seed_platforms(db_session)
    user = _user(db_session, "poart")
    user.steamgriddb_api_key = "sgdb-key"
    db_session.commit()
    _seed_review(
        db_session,
        user,
        [{"titleId": "PPSA_ART_00", "name": "Disc Game", "displayName": "Disc Game", "category": "ps5_native_game", "sources": ["played"]}],
        kind="played_only",
    )
    steamgriddb.fill_psn_review_thumbnails(db_session, user)

    row = psn.played_only_rows(db_session, user.id)[0]
    assert row["image"] == "https://sgdb/psn-grid.png"
    assert row["hero"] == "https://sgdb/psn-hero.png"
    assert row["logo"] == "https://sgdb/psn-logo.png"


def test_both_review_queues_render_their_art(client, db_session, monkeypatch):
    """Guards the templates, not just the data — the art was already being
    fetched for played-only rows and simply never shown."""
    steamgriddb = _sgdb_stub(monkeypatch)
    _seed_platforms(db_session)
    token = _signup_and_login(client)
    user = db_session.query(models.User).filter_by(api_token=token).first()
    user.psn_npsso, user.psn_online_id, user.steamgriddb_api_key = "n" * 64, "dude", "sgdb-key"
    db_session.commit()
    _seed_review(
        db_session,
        user,
        [{"titleId": "PPSA_T_00", "name": "Disc Game", "displayName": "Disc Game", "category": "ps5_native_game", "sources": ["played"]}],
        kind="played_only",
    )
    steamgriddb.fill_psn_review_thumbnails(db_session, user)

    rows = client.get("/tools/psn-review?kind=played_only").content
    assert b"cgt-list-row-thumb" in rows
    assert b"https://sgdb/psn-grid.png" in rows

    cards = client.get("/tools/psn-review?kind=played_only&view=card").content
    assert b"cgt-import-hero" in cards
    assert b"https://sgdb/psn-hero.png" in cards
    assert b"cgt-detail-hero__logo" in cards


def test_card_dashes_render_as_dashes_not_entity_text(client, db_session):
    """{{ x or "&mdash;" }} escapes the entity and prints the literal characters
    &mdash; on screen. Jinja autoescaping applies to the fallback too."""
    _seed_platforms(db_session)
    token = _signup_and_login(client)
    user = db_session.query(models.User).filter_by(api_token=token).first()
    user.psn_npsso, user.psn_online_id = "n" * 64, "dude"
    db_session.commit()
    _seed_review(
        db_session,
        user,
        # No category, no service — both fall back to a dash.
        [{"titleId": "PPSA_D_00", "name": "Bare", "displayName": "Bare", "sources": ["played"]}],
        kind="played_only",
    )
    body = client.get("/tools/psn-review?kind=played_only&view=card").text
    assert "&amp;mdash;" not in body, "entity was double-escaped and shows as text"


def test_review_tabs_repaint_on_switch(client, db_session):
    """The tab bar sits outside the swap target, so a tab switch replaced the
    body but left the previous tab highlighted. It rides along out-of-band now,
    which also keeps the counts current as rows are confirmed away."""
    _seed_platforms(db_session)
    token = _signup_and_login(client)
    user = db_session.query(models.User).filter_by(api_token=token).first()
    user.psn_npsso, user.psn_online_id = "n" * 64, "dude"
    db_session.commit()
    _seed_review(
        db_session,
        user,
        [{"npCommunicationId": "NPWR_TB_00", "name": "Cross", "displayName": "Cross", "platform": "PS3,PS4", "sources": ["titles"]}],
    )
    _seed_review(
        db_session,
        user,
        [{"titleId": "PPSA_TB_00", "name": "Disc", "displayName": "Disc", "sources": ["played"]}],
        kind="played_only",
    )

    hx = client.get("/tools/psn-review?kind=played_only", headers={"HX-Request": "true"}).text
    tabs = hx[hx.index('id="psn-tabs"') :]
    tabs = tabs[: tabs.index("</div>")]
    # The attribute follows the id on the next line.
    assert 'hx-swap-oob="true"' in tabs[:120]
    # Played-only is the active one; cross-play is not.
    cross_btn = tabs[tabs.index("psnSetKind('cross_play')") - 200 : tabs.index("Needs review")]
    played_btn = tabs[tabs.index("psnSetKind('played_only')") - 200 : tabs.index("Played-only")]
    assert "active" in played_btn
    assert "active" not in cross_btn


def test_switching_tabs_updates_the_count_and_the_blurb(client, db_session):
    """The pending badge and the description live outside the swap target and
    both describe the CURRENT queue — a switch to Played-only left "54 pending"
    and the cross-play blurb sitting above seven rows."""
    _seed_platforms(db_session)
    token = _signup_and_login(client)
    user = db_session.query(models.User).filter_by(api_token=token).first()
    user.psn_npsso, user.psn_online_id = "n" * 64, "dude"
    db_session.commit()
    _seed_review(
        db_session,
        user,
        [
            {
                "npCommunicationId": f"NPWR_C{i}_00",
                "name": f"Cross {i}",
                "displayName": f"Cross {i}",
                "platform": "PS3,PS4",
                "sources": ["titles"],
            }
            for i in range(3)
        ],
    )
    _seed_review(
        db_session,
        user,
        [{"titleId": "PPSA_PO_00", "name": "Disc", "displayName": "Disc", "sources": ["played"]}],
        kind="played_only",
    )

    hx = client.get("/tools/psn-review?kind=played_only", headers={"HX-Request": "true"}).text
    assert 'id="psn-pending-count" hx-swap-oob="true">1<' in hx.replace("\n", "")
    assert "no purchase or trophy set behind them" in hx
    assert "cross-buy the answer is often more than one" not in hx


def test_row_actions_refresh_the_counts_and_retire_the_row(client, db_session):
    """Deciding a row left the tab badges and pending count showing the number
    you started with until a full swap. And a decided row that sits there
    forever turns the queue into a list of things you already dealt with."""
    _seed_platforms(db_session)
    token = _signup_and_login(client)
    user = db_session.query(models.User).filter_by(api_token=token).first()
    user.psn_npsso, user.psn_online_id = "n" * 64, "dude"
    db_session.commit()
    _seed_review(
        db_session,
        user,
        [
            {"npCommunicationId": "NPWR_R1_00", "name": "One", "displayName": "One", "platform": "PS3,PS4", "sources": ["titles"]},
            {"npCommunicationId": "NPWR_R2_00", "name": "Two", "displayName": "Two", "platform": "PS3,PS4", "sources": ["titles"]},
        ],
    )

    r = client.post("/tools/psn-review/NPWR_R1_00/dismiss")
    body = r.content.decode()
    # The row already hid on the click; what happened is a toast, and there's
    # no "done" row to sit in the table and retire itself later.
    assert "toast toast-success" in body and "One — dismissed, nothing added." in body
    assert "<tr" not in body
    # ...and the chrome comes back with one fewer.
    assert 'id="psn-tabs"' in body and 'hx-swap-oob="true"' in body
    assert 'id="psn-pending-count" hx-swap-oob="true">1<' in body.replace("\n", "")


def test_review_rows_wire_up_draft_persistence(client, db_session):
    """Tentative ticks survive leaving the page. Nothing is committed until you
    confirm, so the draft is client-side — but the wiring has to be present on
    every checkbox and every action, which is what silently rots."""
    _seed_platforms(db_session)
    token = _signup_and_login(client)
    user = db_session.query(models.User).filter_by(api_token=token).first()
    user.psn_npsso, user.psn_online_id = "n" * 64, "dude"
    db_session.commit()
    _seed_review(
        db_session,
        user,
        [{"npCommunicationId": "NPWR_DR_00", "name": "Cross", "displayName": "Cross", "platform": "PS3,PS4", "sources": ["titles"]}],
    )

    for view in ("list", "card"):
        body = client.get(f"/tools/psn-review?view={view}").text
        assert body.count("psnRememberDraft('NPWR_DR_00')") == 2, f"{view}: one per platform checkbox"
        assert "psnForgetDraft('NPWR_DR_00')" in body, f"{view}: deciding clears the draft"

    js = client.get("/tools/psn-review").text
    # An empty selection is a real tentative state and must round-trip.
    assert "psnApplyDrafts" in js and "psnWriteDrafts" in js
    # Bulk actions clear what they acted on.
    assert "psnClearActedDrafts" in js


def test_the_list_scrolls_a_page_at_a_time(client, db_session):
    """The list is a table you scroll, so it cannot take a window — but it does
    not need 561 rows in one response either. Same mechanism as the library: a
    sentinel row that swaps ITSELF for the next page, which carries its own
    sentinel, or scrolling stops silently after page two."""
    _seed_platforms(db_session)
    token = _signup_and_login(client)
    user = db_session.query(models.User).filter_by(api_token=token).first()
    user.psn_npsso, user.psn_online_id = "n" * 64, "dude"
    db_session.commit()
    _seed_review(
        db_session,
        user,
        [
            {
                "npCommunicationId": f"NPWR_L{i:03d}_00",
                "name": f"Game {i:03d}",
                "displayName": f"Game {i:03d}",
                "platform": "PS4",
                "normalizedName": f"game{i:03d}",
                "sources": ["titles"],
            }
            for i in range(120)
        ],
    )
    db_session.commit()

    first = client.get("/tools/psn-review?view=list", headers={"HX-Request": "true"}).text
    assert first.count('class="cgt-import-title') == 50, "one page, not the whole queue"
    assert 'id="psn-scroll-sentinel"' in first
    assert "page=2" in first

    second = client.get("/tools/psn-review/more?page=2", headers={"HX-Request": "true"}).text
    assert second.count('class="cgt-import-title') == 50
    assert "page=3" in second, "each page carries the next sentinel"
    assert "Game 000" not in second and "Game 050" in second, "page 2 continues where 1 stopped"

    last = client.get("/tools/psn-review/more?page=3", headers={"HX-Request": "true"}).text
    assert last.count('class="cgt-import-title') == 20
    assert "psn-scroll-sentinel" not in last, "no sentinel on the final page"

    # Filters have to survive into the next page or it shows a different queue.
    filtered = client.get("/tools/psn-review/more?page=2&q=Game%2005", headers={"HX-Request": "true"}).text
    assert "psn-scroll-sentinel" not in filtered

    # The list is windowed on the client, so every row says which page it is
    # from, and the page ABOVE can be fetched back with a sentinel for the
    # one before it -- and none when there is nothing above.
    assert first.count('data-page="1"') >= 50 and second.count('data-page="2"') >= 50
    up = client.get("/tools/psn-review/more?page=2&dir=prev", headers={"HX-Request": "true"}).text
    assert 'id="psn-scroll-prev"' in up and "page=1" in up and "dir=prev" in up
    assert "psn-scroll-sentinel" not in up, "a page fetched upward brings no bottom sentinel"
    top = client.get("/tools/psn-review/more?page=1&dir=prev", headers={"HX-Request": "true"}).text
    assert "psn-scroll-prev" not in top and "Game 000" in top


def test_the_server_marks_which_card_is_showing(client, db_session):
    """Cards used to render hidden and rely on JS to un-hide one. Any error
    before that call — or any path that did not re-run it after an htmx swap —
    left every card at opacity 0: a blank stage with a working counter beside
    it, which is exactly what it looked like.

    The server marks it now, so the stack renders correctly with no script at
    all and the JS only corrects local interactions."""
    _seed_platforms(db_session)
    token = _signup_and_login(client)
    user = db_session.query(models.User).filter_by(api_token=token).first()
    user.psn_npsso, user.psn_online_id = "n" * 64, "dude"
    db_session.commit()
    _seed_review(
        db_session,
        user,
        [
            {
                "npCommunicationId": f"NPWR_A{i}_00",
                "name": f"Game {i}",
                "displayName": f"Game {i}",
                "platform": "PS4",
                "normalizedName": f"game{i}",
                "sources": ["titles"],
            }
            for i in range(6)
        ],
    )
    db_session.commit()

    def cards(html):
        """(key, state) per card, read structurally — the class attribute wraps
        across lines, so a positional regex breaks the moment it is reformatted."""
        out = []
        for chunk in html.split('<div class="cgt-match-card')[1:]:
            head = chunk[: chunk.index(">") + 1]
            key = re.search(r'id="psn-card-(\w+)"', head)
            state = "active" if "--active" in head else "peek" if "--peek" in head else "hidden"
            if key:
                out.append((key.group(1), state))
        return out

    for idx, want in ((0, "NPWR_A0_00"), (3, "NPWR_A3_00"), (5, "NPWR_A5_00")):
        html = client.get(f"/tools/psn-review?view=card&card_index={idx}", headers={"HX-Request": "true"}).text
        shown = [k for k, st in cards(html) if st == "active"]
        assert shown == [want], f"index {idx} should show {want}, got {shown}"

    # Depth comes from real cards on BOTH sides: what you have worked through
    # stacks left, what is ahead stacks right. Vertical offsets could not say
    # which way you were moving, since everything shifted the same direction
    # whichever button you pressed.
    html = client.get("/tools/psn-review?view=card&card_index=3", headers={"HX-Request": "true"}).text
    states = dict(cards(html))
    assert states["NPWR_A3_00"] == "active"
    assert states["NPWR_A1_00"] == "peek" and states["NPWR_A2_00"] == "peek", "the pile behind you"
    # NOTHING waits in view on the right. A card at +1 used to sit UNDER the
    # active card and then had to become the card ON TOP of it, which no
    # physical deck does -- it read as two cards trading places rather than one
    # arriving. What is ahead is parked off-stage, above, and gets dealt in.
    assert states["NPWR_A4_00"] == "hidden" and states["NPWR_A5_00"] == "hidden", "ahead is off-stage"
    # The pile CLUSTERS rather than fanning: the first card out sets the edge at
    # 18px and each one behind it adds only 10px, so a deeper stack shows more
    # edges without reaching further across the screen. A constant step per card
    # spread into a triangle. The sign carries the direction.
    #
    # An inline transform, not a custom property: paging moves these same
    # elements with a CSS transition, and transitions do not run on
    # unregistered custom properties. psnCardPlace() in psn_review.html writes
    # exactly this string, and the two have to agree or the window would jump
    # the moment a refill landed.
    assert "transform: translateX(0px) scale(1.0);" in html, "the active card sits square"
    for off, x in ((-2, -28), (-1, -18)):
        assert f"translateX({x}px) scale({1 - abs(off) * 0.012});" in html
    # Everything ahead waits at the same off-stage spot, unscaled: it is not
    # part of the pile, it is the next card in the dealer's hand.
    assert html.count("translateX(60px) scale(1)") == 2, "both cards ahead are parked"
    # Coming is above here is above done, so the incoming card lands ON the
    # active one rather than swapping depth with it mid-slide.
    for off in (-2, -1, 0, 1, 2):
        assert f"z-index: {100 + off};" in html

    # Every card carries its place in the WHOLE queue, which is what lets the
    # script work out new offsets without asking the server.
    for off in (-2, -1, 0, 1, 2):
        assert f'data-pos="{3 + off}"' in html

    # No view transitions anywhere. They failed three separate ways in the
    # desktop shell's webview -- outgoing snapshots stayed opaque, groups
    # painted in an order the DOM could not control, and a card entering the
    # window rendered full-size in the centre before vanishing. Movement comes
    # from a CSS transition on cards that survive paging instead.
    assert "view-transition-name" not in html

    # DOM ORDER IS PAINT ORDER, and it has to run deepest-first with the active
    # card LAST. A view transition paints its groups in DOM order and ignores
    # z-index entirely, so rendering the window in queue order put the card one
    # ahead on top of the card actually arriving -- 900px wide, 18px apart, so
    # it covered it for the whole animation. You saw the wrong game flash and
    # then snap to the right one when the transition ended.
    order = [k for k, _ in cards(html)]
    assert order[-1] == "NPWR_A3_00", f"the active card must paint last, got {order}"
    depth = [abs(int(k[6]) - 3) for k in order]
    assert depth == sorted(depth, reverse=True), f"deepest card must paint first, got {order}"


def test_the_card_stack_is_a_window_that_moves(client, db_session):
    """The card view shows one row out of ~561, and used to build every one of
    them on every interaction to find it. It now builds a window around a
    server-side position: the light index orders the queue in ~20ms, the
    position IS the counter, and only the rows either side are built.

    The window has to MOVE with the index, and the counter has to keep counting
    the whole queue rather than the handful in the DOM."""
    _seed_platforms(db_session)
    token = _signup_and_login(client)
    user = db_session.query(models.User).filter_by(api_token=token).first()
    user.psn_npsso, user.psn_online_id = "n" * 64, "dude"
    db_session.commit()
    _seed_review(
        db_session,
        user,
        [
            {
                "npCommunicationId": f"NPWR_W{i:02d}_00",
                "name": f"Game {i:02d}",
                "displayName": f"Game {i:02d}",
                "platform": "PS4",
                "normalizedName": f"game{i:02d}",
                "sources": ["titles"],
            }
            for i in range(10)
        ],
    )
    db_session.commit()

    def window(idx):
        html = client.get(f"/tools/psn-review?view=card&card_index={idx}", headers={"HX-Request": "true"}).text
        return html, sorted(set(re.findall(r"psn-card-(NPWR_W\d\d_00)", html)))

    first, keys = window(0)
    assert keys == [f"NPWR_W{i:02d}_00" for i in range(5)], "clamped at the start"
    assert "1 of 10" in first, "counts the queue, not the window"

    middle, keys = window(5)
    # FOUR either side, not two. You still only see two deep; the extra ring is
    # the buffer that lets paging be a local move instead of a fetch per click.
    assert keys == [f"NPWR_W{i:02d}_00" for i in (1, 2, 3, 4, 5, 6, 7, 8, 9)], "four either side"
    assert "6 of 10" in middle
    assert 'data-active-key="NPWR_W05_00"' in middle, "the server says which one is on show"

    last, keys = window(9)
    assert keys == [f"NPWR_W{i:02d}_00" for i in range(5, 10)], "clamped at the end"
    assert "10 of 10" in last

    # Out of range is clamped rather than 500ing or rendering an empty stage.
    _, keys = window(99)
    assert keys == [f"NPWR_W{i:02d}_00" for i in range(5, 10)]


def test_card_stacks_defer_their_images(client, db_session):
    """Card art is deferred behind data-src, and only a WINDOW of cards reaches
    the DOM at all.

    Hidden cards use opacity: 0 rather than display: none, so the browser
    fetched and decoded every one up front — loading="lazy" does not help when
    they are absolutely positioned at the same spot and all count as
    in-viewport. 54 cards meant 102 SGDB heroes decoded before the first
    appeared, and the queue is now ~561.

    Four seeded rows all fit inside one window (_CARD_RADIUS is 4), so this
    guards the rule rather than the arithmetic: what loads is the window, and
    the window is bounded — it does not grow with the 561-row queue."""
    import re

    _seed_platforms(db_session)
    token = _signup_and_login(client)
    user = db_session.query(models.User).filter_by(api_token=token).first()
    user.psn_npsso, user.psn_online_id, user.steamgriddb_api_key = "n" * 64, "dude", "k"
    db_session.commit()
    _seed_review(
        db_session,
        user,
        [
            {
                "npCommunicationId": f"NPWR_HY{i}_00",
                "name": f"Cross {i}",
                "displayName": f"Cross {i}",
                "platform": "PS3,PS4",
                "sources": ["titles"],
            }
            for i in range(4)
        ],
    )
    psn.save_review_thumbnails(
        db_session,
        user.id,
        {
            f"NPWR_HY{i}_00": {"thumbnail_url": "https://sgdb/g.png", "hero_url": "https://sgdb/h.png", "logo_url": "https://sgdb/l.png"}
            for i in range(4)
        },
    )

    card = client.get("/tools/psn-review?view=card").text
    # One hero + one logo per card IN THE WINDOW. What this guards is that the
    # count follows the window and not the queue: nine cards maximum however
    # long the list gets, against the 561 x 2 that made the stack unusable.
    assert card.count("cgt-match-card--import") == 4, "all four fit one window"
    assert len(re.findall(r'<img [^>]*\ssrc="https?://', card)) == 8, "only the window's art loads"

    # The real proof, with more rows than a window holds.
    _seed_review(
        db_session,
        user,
        [
            {
                "npCommunicationId": f"NPWR_HZ{i:02d}_00",
                "name": f"Zross {i}",
                "displayName": f"Zross {i}",
                "platform": "PS3,PS4",
                "sources": ["titles"],
            }
            for i in range(20)
        ],
    )
    db_session.commit()
    wide = client.get("/tools/psn-review?view=card&card_index=12").text
    assert wide.count("cgt-match-card--import") == 9, "the window is bounded, the queue is not"

    # The list view keeps eager thumbnails — small, and in a normal scrolling
    # list where the browser's own lazy-loading actually works.
    rows = client.get("/tools/psn-review?view=list").text
    assert 'class="cgt-list-row-thumb" src="https://sgdb/g.png"' in rows


def test_unwindowed_card_stacks_still_defer_their_images():
    """Deferring art exists for stacks that put EVERY card in the DOM — import
    review is 253 — where loading them all up front decoded hundreds of heroes
    before the first appeared.

    The PSN review stack is windowed now: five cards, of which the browser has
    just been showing three, so deferring buys nothing and costs a blip on every
    advance while JS fills in src. It loads directly instead. The helper still
    governs the stacks that need it."""
    helper = open("frontend/static/js/app.js").read()
    assert "window.cgtHydrateCards" in helper
    for page in ("frontend/templates/psn_review.html", "frontend/templates/import_review.html"):
        assert "cgtHydrateCards(" in open(page).read(), page
    for tpl in (
        "frontend/templates/partials/_psn_played_only_cards.html",
        "frontend/templates/partials/_import_cards.html",
    ):
        body = open(tpl).read()
        assert "data-src=" in body, tpl
        assert 'hero__img" src=' not in body, tpl

    windowed = open("frontend/templates/partials/_psn_review_cards.html").read()
    assert 'hero__img" src=' in windowed, "the windowed stack loads its art directly"


def test_stack_pages_do_not_call_deferred_helpers_at_parse_time():
    """app.js is loaded with defer, so it has NOT executed while an inline
    script in the body runs. Calling into it there threw, which aborted
    psnShowCard before any card got --active and left the whole stack hidden —
    a blank card view.

    Two guards: the call site is defensive, and the initial render waits for
    DOMContentLoaded, which fires after deferred scripts."""
    base = open("frontend/templates/base.html").read()
    assert "app.js" in base and "defer" in base, "premise: app.js is deferred"

    for page in ("frontend/templates/psn_review.html", "frontend/templates/import_review.html"):
        body = open(page).read()
        # Guarding alone silently skipped hydration forever — cards kept their
        # data-src and showed no art. It has to RETRY once defer completes.
        assert "cgtHydrateWhenReady(" in body, page
        assert "window.addEventListener('load'" in body, page
        assert "if (window.cgtHydrateCards) cgtHydrateCards(cards," not in body, page

    psn_page = open("frontend/templates/psn_review.html").read()
    assert "DOMContentLoaded" in psn_page
    # The bare top-level call is what blanked the stage.
    assert "\npsnRebuildNav(true);" not in psn_page


def test_played_only_cards_carry_their_position(client, db_session):
    """Every stacked card must declare its row, in EVERY stack.

    psnPlaceCards derives each card's offset from data-pos. When the played-only
    partial did not emit it, every card read as row 0, so the whole queue was
    marked active at once: twenty cards at the same spot with twenty identical
    box-shadows compounding into a black halo around the stage. The cross-play
    stack had it and this one did not, which is exactly the trap waiting for
    import review and match review when the stack mechanics are ported to them.
    """
    _seed_platforms(db_session)
    token = _signup_and_login(client)
    user = db_session.query(models.User).filter_by(api_token=token).first()
    user.psn_npsso, user.psn_online_id = "n" * 64, "dude"
    db_session.commit()
    _seed_review(
        db_session,
        user,
        [
            {
                "titleId": f"CUSA9{i:04d}_00",
                "name": f"Played {i}",
                "displayName": f"Played {i}",
                "category": "ps4_game",
                "playDuration": "PT2M16S",
                "playCount": 3,
                "sources": ["played"],
            }
            for i in range(4)
        ],
        kind="played_only",
    )
    db_session.commit()

    html = client.get("/tools/psn-review?view=card&kind=played_only", headers={"HX-Request": "true"}).text
    cards = re.findall(r'<div class="cgt-match-card[^"]*"[^>]*?id="psn-card-[^"]+"', html, re.S)
    assert len(cards) == 4, f"expected four cards, got {len(cards)}"
    for i in range(4):
        assert f'data-pos="{i}"' in html, f"row {i} must declare its position"
    # Exactly one active card, not all of them.
    assert html.count("cgt-match-card--active") == 1


def test_the_view_toggle_is_remembered_without_opting_in(client, db_session):
    """Which layout you chose is a display preference, not a filter.

    It used to live in the opt-in "Remember filters" bundle, which meant it was
    only remembered if you had ALSO ticked a checkbox about filters -- and it
    was written by a listener bound to 'change', an event a hidden input set
    from script never fires. So for anyone who had not ticked that box the
    toggle never stuck at all. It has its own always-on cookie now, the same
    contract the library and completions toggles use.
    """
    _seed_platforms(db_session)
    token = _signup_and_login(client)
    user = db_session.query(models.User).filter_by(api_token=token).first()
    user.psn_npsso, user.psn_online_id = "n" * 64, "dude"
    db_session.commit()
    _seed_review(
        db_session,
        user,
        [{"npCommunicationId": "NPWR_V_00", "name": "Viewy", "displayName": "Viewy", "platform": "PS4,PS5", "sources": ["titles"]}],
    )
    db_session.commit()

    # No remember-filters cookie anywhere: this must work regardless of it.
    client.cookies.set("cgt-psn-review-view", "card")
    html = client.get("/tools/psn-review", headers={"HX-Request": "true"}).text
    assert 'id="psn-stack"' in html, "the stored view is the card stack"

    # An explicit choice still wins over the stored one -- that is the user
    # clicking the toggle right now.
    html = client.get("/tools/psn-review?view=list", headers={"HX-Request": "true"}).text
    assert 'id="psn-stack"' not in html, "?view=list must beat the cookie"

    client.cookies.set("cgt-psn-review-view", "list")
    html = client.get("/tools/psn-review", headers={"HX-Request": "true"}).text
    assert 'id="psn-stack"' not in html
    client.cookies.delete("cgt-psn-review-view")


def test_card_position_is_remembered_per_queue(client, db_session):
    """Position already survived view and tab switches in memory; this makes it
    survive a reload. Stored per queue — the two stacks are different lists, so
    one slot would have each tab trying to restore the other's card."""
    _seed_platforms(db_session)
    token = _signup_and_login(client)
    user = db_session.query(models.User).filter_by(api_token=token).first()
    user.psn_npsso, user.psn_online_id = "n" * 64, "dude"
    db_session.commit()
    _seed_review(
        db_session,
        user,
        [{"npCommunicationId": "NPWR_CP_00", "name": "Cross", "displayName": "Cross", "platform": "PS3,PS4", "sources": ["titles"]}],
    )

    page = client.get("/tools/psn-review?view=card").text
    assert "psnRememberCard(" in page
    assert "psnReadCardMemory()[psnCurrentKind()]" in page
    # Restored on first render, not only after a swap.
    head = page[page.index("DOMContentLoaded") :][:400]
    assert "psnReadCardMemory" in head
    assert "psnRebuildNav(false)" in head, "must not reset to the top"


def test_card_shows_the_trophy_tiers_not_a_summed_chip(client, db_session):
    """The feed carries per-tier counts and a summed chip threw them away. This
    is also the shape trophy tracking (#136) needs, so it's a step toward that
    rather than decoration."""
    _seed_platforms(db_session)
    token = _signup_and_login(client)
    user = db_session.query(models.User).filter_by(api_token=token).first()
    user.psn_npsso, user.psn_online_id = "n" * 64, "dude"
    db_session.commit()
    _seed_review(
        db_session,
        user,
        [
            {
                "npCommunicationId": "NPWR_TT_00",
                "name": "Tiered",
                "displayName": "Tiered",
                "platform": "PS3,PS4",
                "trophyProgress": 60,
                "trophies": {"bronze": 31, "silver": 8, "gold": 7, "platinum": 1},
                "earnedTrophies": {"bronze": 20, "silver": 4, "gold": 2, "platinum": 0},
                "sources": ["titles"],
            }
        ],
    )

    row = psn.import_review_rows(db_session, user.id)[0]
    # Sony's order, and tiers the game doesn't have are omitted entirely.
    assert [t["tier"] for t in row["trophy_tiers"]] == ["platinum", "gold", "silver", "bronze"]
    assert row["trophy_tiers"][3] == {"tier": "bronze", "earned": 20, "defined": 31}

    body = client.get("/tools/psn-review?view=card").text
    assert "cgt-trophy-tier--platinum" in body
    assert "20/31" in body
    # Both halves sit side by side, matching the played-only card.
    assert "cgt-psn-card-split" in body


def test_trophyless_row_says_so_rather_than_rendering_an_empty_box(db_session, client):
    _seed_platforms(db_session)
    token = _signup_and_login(client)
    user = db_session.query(models.User).filter_by(api_token=token).first()
    user.psn_npsso, user.psn_online_id = "n" * 64, "dude"
    db_session.commit()
    _seed_review(
        db_session,
        user,
        [{"titleId": "CUSA_NT_00", "name": "Bare", "displayName": "Bare", "platform": "PS3,PS4", "sources": ["purchased"]}],
    )
    row = psn.import_review_rows(db_session, user.id)[0]
    assert row["trophy_tiers"] == []
    assert b"No trophy data." in client.get("/tools/psn-review?view=card").content


def test_card_title_is_not_the_faintest_thing_on_the_card(client, db_session):
    """A bare h6 inherits the body colour and read fainter than the small-caps
    block headings under it — on a card whose job is naming one game."""
    _seed_platforms(db_session)
    token = _signup_and_login(client)
    user = db_session.query(models.User).filter_by(api_token=token).first()
    user.psn_npsso, user.psn_online_id = "n" * 64, "dude"
    db_session.commit()
    _seed_review(
        db_session,
        user,
        [{"npCommunicationId": "NPWR_TI_00", "name": "Named", "displayName": "Named", "platform": "PS3,PS4", "sources": ["titles"]}],
    )
    assert "cgt-review-card-title" in client.get("/tools/psn-review?view=card").text
    css = open("frontend/static/css/theme.css").read()
    block = css[css.index(".cgt-review-card-title {") :][:200]
    assert "var(--ctp-text)" in block

    # The title also has to start at the same x as the reason beneath it — the
    # old table's label cell kept its padding even when empty.
    cards = open("frontend/templates/partials/_psn_review_cards.html").read()
    assert "cgt-source-table__label" not in cards


def test_sibling_sets_cannot_silently_claim_the_same_platform(db_session):
    """Both Crimsonland sets declare the identical PS3,PSVITA,PS4 — nothing in
    Sony's data tells them apart. Confirming both with overlapping platforms
    made _import_one drop the second as a (game, platform) conflict, so the 90%
    set's data vanished and Vita ended up showing 23%."""
    _seed_platforms(db_session)
    db_session.add(models.Platform(name="PSVITA", display_name="PlayStation Vita"))
    db_session.commit()
    user = _user(db_session, "sib")
    merged = [
        {
            "npCommunicationId": f"NPWR_SIB{i}_00",
            "name": "Twinned",
            "displayName": "Twinned",
            "normalizedName": psn._normalized_name("Twinned"),
            "platform": "PS3,PSVITA,PS4",
            "trophyProgress": p,
            "sources": ["titles"],
        }
        for i, p in enumerate((90, 23))
    ]
    _seed_review(db_session, user, merged)

    rows = psn.import_review_rows(db_session, user.id)
    assert [r["set_count"] for r in rows] == [2, 2]
    assert all(o["claimed_by"] is None for r in rows for o in r["options"])

    # Claim Vita on the first set.
    psn.confirm_entry_decision(db_session, user, "NPWR_SIB0_00", ["PSVITA"])

    survivor = psn.import_review_rows(db_session, user.id)[0]
    opts = {o["platform"]: o for o in survivor["options"]}
    # Vita is marked taken and no longer pre-ticked...
    assert opts["PSVITA"]["claimed_by"] == "set 1"
    assert opts["PSVITA"]["selected"] is False
    # ...but is still offered, because Sony gives nothing to prove which set
    # owns it and the user may know better.
    assert "PSVITA" in opts
    # The untaken platforms are what's pre-ticked now.
    assert opts["PS4"]["selected"] is True
    # And "set 1 of 2" keeps saying 2 after one is decided.
    assert survivor["set_count"] == 2


def test_confirm_reports_when_siblings_need_re_rendering(db_session):
    """The sibling card is already on screen offering platforms this row just
    claimed — the response has to say so or it sits there stale."""
    _seed_platforms(db_session)
    user = _user(db_session, "stale")
    merged = [
        {
            "npCommunicationId": f"NPWR_ST{i}_00",
            "name": "Twinned",
            "displayName": "Twinned",
            "normalizedName": psn._normalized_name("Twinned"),
            "platform": "PS3,PS4",
            "sources": ["titles"],
        }
        for i in range(2)
    ]
    _seed_review(db_session, user, merged)
    first = psn.confirm_entry_decision(db_session, user, "NPWR_ST0_00", ["PS4"])
    # Named by row key, so the list refreshes that row in place.
    assert first["siblings_stale"] is True and first["stale_keys"] == ["NPWR_ST1_00"]
    # Nothing left to go stale once the sibling is decided too.
    last = psn.confirm_entry_decision(db_session, user, "NPWR_ST1_00", ["PS3"])
    assert last["siblings_stale"] is False and last["stale_keys"] == []


def test_a_confirm_names_the_sibling_rows_and_they_can_be_fetched_alone(client, db_session):
    """The list swaps just the stale sibling in place; re-rendering the whole
    queue threw you back to page one mid-batch."""
    _seed_platforms(db_session)
    token = _signup_and_login(client)
    user = db_session.query(models.User).filter_by(api_token=token).first()
    merged = [
        {
            "npCommunicationId": f"NPWR_SW{i}_00",
            "name": "Twinned",
            "displayName": "Twinned",
            "normalizedName": psn._normalized_name("Twinned"),
            "platform": "PS3,PS4",
            "sources": ["titles"],
        }
        for i in range(2)
    ]
    _seed_review(db_session, user, merged)

    r = client.post("/tools/psn-review/NPWR_SW0_00/confirm", data={"platforms": ["PS4"]})
    assert r.status_code == 200
    assert json.loads(r.headers["HX-Trigger-After-Settle"]) == {"cgt:psnSiblingsStale": {"keys": ["NPWR_SW1_00"]}}

    rows = client.get("/tools/psn-review/rows", params={"key": ["NPWR_SW1_00"]}, headers={"HX-Request": "true"})
    assert rows.status_code == 200
    assert rows.text.count('id="psn-row-') == 1 and 'id="psn-row-NPWR_SW1_00"' in rows.text
    # A decided key comes back as nothing, which sends the client to a full re-render.
    gone = client.get("/tools/psn-review/rows", params={"key": ["NPWR_SW0_00"]}, headers={"HX-Request": "true"})
    assert 'id="psn-row-' not in gone.text


def test_the_next_batch_starts_after_the_last_row_on_screen(client, db_session, monkeypatch):
    """Confirming rows shrinks the queue under the list; fetched by position,
    the next batch skipped as many rows as had been confirmed."""
    from backend import pages_match_review

    monkeypatch.setattr(pages_match_review, "_LIST_PAGE_SIZE", 2)
    _seed_platforms(db_session)
    token = _signup_and_login(client)
    user = db_session.query(models.User).filter_by(api_token=token).first()
    names = ["Alpha", "Bravo", "Charlie", "Delta", "Echo", "Foxtrot"]
    merged = [
        {
            "npCommunicationId": f"NPWR_P{i}_00",
            "name": n,
            "displayName": n,
            "normalizedName": psn._normalized_name(n),
            "platform": "PS3,PS4",
            "sources": ["titles"],
        }
        for i, n in enumerate(names)
    ]
    _seed_review(db_session, user, merged)

    def shown(resp):
        return re.findall(r'id="psn-row-(NPWR_P\d_00)"', resp.text)

    # Alpha and Bravo were on screen and Alpha was confirmed: by position,
    # page 2 is now Delta/Echo and Charlie is never shown.
    psn.confirm_entry_decision(db_session, user, "NPWR_P0_00", ["PS4"])
    hx = {"HX-Request": "true"}
    assert shown(client.get("/tools/psn-review/more", params={"page": 2, "sort": "name"}, headers=hx)) == ["NPWR_P3_00", "NPWR_P4_00"]
    nxt = client.get("/tools/psn-review/more", params={"page": 2, "sort": "name", "after": "NPWR_P1_00"}, headers=hx)
    assert shown(nxt) == ["NPWR_P2_00", "NPWR_P3_00"] and "psn-scroll-sentinel" in nxt.text
    # The batch above the first row on screen ends just before it.
    prev = client.get("/tools/psn-review/more", params={"page": 2, "sort": "name", "dir": "prev", "before": "NPWR_P4_00"}, headers=hx)
    assert shown(prev) == ["NPWR_P2_00", "NPWR_P3_00"] and "psn-scroll-prev" in prev.text
    # The last batch carries no sentinel.
    last = client.get("/tools/psn-review/more", params={"page": 3, "sort": "name", "after": "NPWR_P3_00"}, headers=hx)
    assert shown(last) == ["NPWR_P4_00", "NPWR_P5_00"] and "psn-scroll-sentinel" not in last.text


def test_attach_search_is_scoped_to_playstation_and_ranked(client, db_session):
    """Searching the whole library returned eight Devil May Cry 5 DLC rows
    alphabetically and pushed the Special Edition past the limit — the entry the
    user wanted was structurally unreachable, so they hit Import and got a
    duplicate game instead."""
    _seed_platforms(db_session)
    token = _signup_and_login(client)
    user = db_session.query(models.User).filter_by(api_token=token).first()

    def add(title, source, platform="PS5"):
        g = models.Game(title=title)
        db_session.add(g)
        db_session.flush()
        rel = models.GameRelease(
            game_id=g.id, platform=platform, platform_id=models.resolve_platform_id(db_session, platform), source=source, external_id=title
        )
        db_session.add(rel)
        db_session.flush()
        db_session.add(models.UserLibraryEntry(user_id=user.id, release_id=rel.id))

    for i in range(9):
        add(f"Devil May Cry 5 - Alt Colors {i}", "steam", "Steam")
    add("Devil May Cry 5 Special Edition", "psn")
    db_session.commit()

    body = client.get("/integrations/psn/attach-search", params={"external_id": "X", "q": "devil"}).text
    assert "Devil May Cry 5 Special Edition" in body
    assert "Alt Colors" not in body, "Steam DLC is never an attach target"


# ─────────────────────────────────────────────────────────────────────────────
# IGDB title proposals (#180)
# ─────────────────────────────────────────────────────────────────────────────


def test_trophy_only_rows_are_the_ones_with_suspect_names():
    """A store-backed row got its name from a store listing and is fine. A row
    whose external_id is an npCommunicationId was named after its trophy SET —
    and the purchased feed can never supply a store record for PS3/Vita (#181),
    so that name is permanent unless something external fixes it."""
    assert psn.is_trophy_only("NPWR03481_00")
    assert psn.is_trophy_only("npwr00791_00")
    assert not psn.is_trophy_only("CUSA12431_00")
    assert not psn.is_trophy_only("PPSA21564_00")
    assert not psn.is_trophy_only(None)


def test_mixed_script_titles_fall_back_to_their_latin_run():
    """IGDB returns ZERO results for "閃乱カグラ SHINOVI VERSUS" and an exact hit
    for "SHINOVI VERSUS" — verified against the live API 2026-08-07. Sending
    the raw title alone would fail the case this feature exists for, and fail
    silently, because 0 results reads as "no proposal" rather than an error."""
    terms = psn.search_terms("閃乱カグラ SHINOVI VERSUS")
    assert terms[0] == "閃乱カグラ SHINOVI VERSUS", "raw title is tried first"
    assert "SHINOVI VERSUS" in terms[1], "latin run is the fallback"

    # A pure-Latin title must not queue a duplicate query.
    assert psn.search_terms("Modern Warfare 2") == ["Modern Warfare 2"]
    assert psn.search_terms("") == []


def test_proposal_requires_platform_overlap_not_agreement():
    """Shinovi Versus' trophy set claims PS3 + Vita; IGDB says Vita alone. The
    phantom PS3 IS the bad data being corrected, so demanding the sets agree
    would reject the very row this feature targets."""
    hits = [{"id": 4242, "name": "Senran Kagura: Shinovi Versus", "platform_ids": [46]}]

    def fake_search(term, platform_ids):
        # Faithful to the live API: the mixed-script string returns nothing,
        # the latin run returns the exact game.
        return hits if term == "SHINOVI VERSUS" else []

    got = psn.build_proposal("閃乱カグラ SHINOVI VERSUS", ["PS3", "PSVITA"], [9, 46], fake_search)
    assert got["proposed_title"] == "Senran Kagura: Shinovi Versus"
    assert got["proposed_igdb_id"] == 4242
    assert got["proposed_platforms"] == [46], "the corrected set, not the trophy set's claim"
    assert got["matched_term"] == "SHINOVI VERSUS", "matched via the latin fallback"


def test_no_proposal_when_nothing_overlaps():
    """Zero overlap means no proposal. A row left raw beats a confident wrong
    rename, which is harder to notice because it looks authoritative."""
    hits = [{"id": 1, "name": "Some Xbox Game", "platform_ids": [12]}]
    assert psn.build_proposal("Whatever", ["PS3"], [9], lambda t, p: hits) is None
    assert psn.build_proposal("Whatever", ["PS3"], [9], lambda t, p: []) is None
    # No resolvable platforms at all -> nothing to corroborate against.
    assert psn.build_proposal("Whatever", [], [], lambda t, p: [{"id": 1, "name": "X", "platform_ids": [9]}]) is None


def test_an_already_correct_name_still_keeps_its_igdb_id():
    """Most rows are already named right, and that is NOT a dead end — the id is
    the whole point of the lookup. Discarding it reported ~279 rows as "not
    identified" when IGDB had matched every one of them exactly.

    No rename is proposed (there is nothing to approve), but the id and IGDB's
    platform list come back so confirm can attach them."""
    hits = [{"id": 7, "name": "Bloodborne", "platform_ids": [48], "game_type": 0}]
    got = psn.build_proposal("Bloodborne™", ["PS4"], [48], lambda t, p: hits)
    assert got is not None, "an exact match is a match, not a miss"
    assert got["exact"] is True
    assert got["proposed_title"] is None, "nothing to rename"
    assert got["proposed_igdb_id"] == 7
    assert got["proposed_platforms"] == [48]


def test_an_edition_collapses_to_the_game_it_repackages():
    """version_parent + game_type main means "same game, different box" (#180).

    Shapes taken from a live IGDB probe on 2026-08-11. The library wants
    "Mass Effect: Andromeda", not the edition words trailing off the end."""
    hit = {
        "id": 9999,
        "name": "Mass Effect: Andromeda - Super Deluxe Edition",
        "platform_ids": [48],
        "game_type": 0,
        "version_parent": {"id": 11, "name": "Mass Effect: Andromeda"},
    }
    got = psn._collapse_edition(hit)
    assert got["id"] == 11, "the parent's id, so metadata attaches to the real game"
    assert got["name"] == "Mass Effect: Andromeda"
    assert got["collapsed_from"] == "Mass Effect: Andromeda - Super Deluxe Edition"


def test_a_distinct_product_is_never_collapsed():
    """Devil May Cry 5: Special Edition is game_type EXPANDED — a different
    product that happens to carry a version_parent, not a repackaging. Ghost of
    Tsushima: Legends links by parent_game only, which is also not an edition.

    Collapsing either would erase a game the user genuinely owns separately."""
    dmc = {
        "id": 5,
        "name": "Devil May Cry 5: Special Edition",
        "platform_ids": [167],
        "game_type": 10,
        "version_parent": {"id": 4, "name": "Devil May Cry 5"},
        "parent_game": {"id": 4, "name": "Devil May Cry 5"},
    }
    assert psn._collapse_edition(dmc)["id"] == 5
    assert psn._collapse_edition(dmc)["name"] == "Devil May Cry 5: Special Edition"

    legends = {
        "id": 6,
        "name": "Ghost of Tsushima: Legends",
        "platform_ids": [48],
        "game_type": 4,
        "parent_game": {"id": 3, "name": "Ghost of Tsushima"},
    }
    assert psn._collapse_edition(legends)["id"] == 6


def test_the_search_adapter_preserves_both_igdb_parent_links():
    """Regression. The adapter reshapes IGDB rows, and it used to drop
    version_parent and parent_game — which disabled _collapse_edition entirely
    in production while every test still passed, because the tests hand-build
    hits with those fields already present.

    Live symptom: editions never collapsed onto their game, and the Telltale
    Batman episode never resolved to its series, so a sparse "Batman" got a
    confident dart-throw rename to "LEGO Batman 3: Beyond Gotham" instead."""
    rows = [
        {
            "id": 26638,
            "name": "Batman: The Telltale Series - Episode 1: Realm of Shadows",
            "platform_ids": [48],
            "game_type": 6,
            "version_parent": None,
            "parent_game": {"id": 14746, "name": "Batman: The Telltale Series"},
        }
    ]
    with patch("backend.igdb.search_games_on_platforms", return_value=rows):
        got = psn._igdb_search_adapter("cid", "sec")("Batman", [48])
    assert got[0]["parent_game"] == {"id": 14746, "name": "Batman: The Telltale Series"}
    assert "version_parent" in got[0], "both links must survive the reshape"
    # and the collapse it feeds actually fires on what the adapter returns
    assert psn._collapse_edition(got[0])["id"] == 14746


def test_an_episode_resolves_to_the_series_it_belongs_to():
    """A concept page names the current SKU, and for an episodic game that is
    episode one. Searched verbatim, IGDB returns ONLY the episode — so without
    this we would propose one chapter as the whole game.

    Resolved via IGDB's own parent_game rather than by stripping "Episode N"
    off the string: the relationship is authoritative, and it cannot misfire on
    a title where "Episode" is genuinely part of the name (Episode Gladiolus,
    Episode Prologue). Shapes verified live — Telltale Batman episodes 1 and 5
    both point at series id 14746."""
    episode = {
        "id": 26638,
        "name": "Batman: The Telltale Series - Episode 1: Realm of Shadows",
        "platform_ids": [48],
        "game_type": 6,
        "parent_game": {"id": 14746, "name": "Batman: The Telltale Series", "game_type": 0},
    }
    got = psn._collapse_edition(episode)
    assert got["id"] == 14746
    assert got["name"] == "Batman: The Telltale Series"
    assert got["game_type"] == 0, "ranks as the main game it resolved to, not as an episode"

    # A title that merely CONTAINS "Episode" is untouched — no parent, no type 6.
    gladiolus = {"id": 900, "name": "Final Fantasy XV: Episode Gladiolus", "platform_ids": [48], "game_type": 1}
    assert psn._collapse_edition(gladiolus)["id"] == 900


def test_the_store_name_rescues_a_sparse_feed_name():
    """Batman. Sony's PS4 trophy set is named just "Batman" — unidentifiable,
    and IGDB on that term is a dart throw. The store page names it properly.

    The store title is offered to IGDB as a second candidate name rather than
    applied as an override, so the match is something IGDB vouched for and the
    id comes with it. This is the case the store retitle was built for (#180)."""

    def fake_search(term, platform_ids):
        # Only the store's name finds anything; "Batman" alone matches nothing
        # this search is willing to stand behind.
        if "telltale" not in term.lower():
            return []
        return [{"id": 501, "name": "Batman: The Telltale Series", "platform_ids": platform_ids, "game_type": 0}]

    got = psn.build_proposal("Batman", ["PS4"], [48], fake_search, store_title="Batman: The Telltale Series")
    assert got is not None, "the store name is a lead, not noise"
    assert got["proposed_igdb_id"] == 501
    assert got["proposed_title"] == "Batman: The Telltale Series", "matching the store name IS a rename for us"


def test_the_feed_name_wins_when_the_store_sku_was_repurposed():
    """Ghost of Tsushima. Sony's store SKU now serves a page titled "Ghost of
    Tsushima: Legends", a separate standalone product — adopting it renamed the
    game to something never bought.

    Both names match IGDB exactly, so ordering cannot decide it. The main game
    beats the standalone expansion, and the feed name survives. Same rule as
    Batman, opposite input, opposite answer — which is the point: no global
    winner between the two sources, IGDB arbitrates per row."""
    hits = {
        "Ghost of Tsushima": {"id": 3, "name": "Ghost of Tsushima", "platform_ids": [48], "game_type": 0},
        "Ghost of Tsushima: Legends": {
            "id": 44,
            "name": "Ghost of Tsushima: Legends",
            "platform_ids": [48],
            "game_type": 4,  # standalone expansion
            "parent_game": {"id": 3, "name": "Ghost of Tsushima"},
        },
    }

    def fake_search(term, platform_ids):
        # The expansion is returned FIRST for every term, so position alone
        # would hand it the win.
        return [hits["Ghost of Tsushima: Legends"], hits["Ghost of Tsushima"]]

    got = psn.build_proposal("Ghost of Tsushima", ["PS4"], [48], fake_search, store_title="Ghost of Tsushima: Legends")
    assert got["proposed_igdb_id"] == 3, "the game, not the standalone expansion"
    assert got["proposed_title"] is None, "our name was already right — nothing to rename"


def test_an_exact_match_prefers_the_main_game_over_a_derivative():
    """Exact matches are collected, not returned on sight (#180).

    IGDB routinely lists several entries under the SAME name — a main game and
    a port, a remaster, a bundle. Returning whichever came back first meant the
    derivative won on ordering alone, and ordering is not identity. It also
    blocks feeding a second source name (the store title) into the same search,
    because then two genuinely different names can each match exactly and the
    spin-off would win by position.

    The derivative is deliberately listed FIRST here — first-hit logic passes
    this test only by accident."""
    hits = [
        {"id": 11, "name": "Ghost of Tsushima", "platform_ids": [48], "game_type": 11},  # port
        {"id": 3, "name": "Ghost of Tsushima", "platform_ids": [48], "game_type": 0},  # main
    ]
    got = psn.build_proposal("Ghost of Tsushima", ["PS4"], [48], lambda t, p: hits)
    assert got["exact"] is True
    assert got["proposed_igdb_id"] == 3, "the main game, not whichever IGDB listed first"


def test_an_edition_hit_can_exact_match_a_plain_trophy_title():
    """The payoff. PSN's trophy set is named "Ghost of Tsushima"; IGDB returns
    the Special Edition. The old `version_parent = null` filter dropped that hit
    before ranking, so the row reported no match at all — the same mechanism
    that made Devil May Cry 5: Special Edition unfindable."""
    hits = [
        {
            "id": 99,
            "name": "Ghost of Tsushima: Special Edition",
            "platform_ids": [48],
            "game_type": 0,
            "version_parent": {"id": 3, "name": "Ghost of Tsushima"},
        }
    ]
    got = psn.build_proposal("Ghost of Tsushima", ["PS4"], [48], lambda t, p: hits)
    assert got is not None, "an edition of the game IS the game"
    assert got["exact"] is True
    assert got["proposed_igdb_id"] == 3, "the parent's id, not the edition's"


def test_igdb_platform_ids_come_from_the_platforms_table(db_session):
    """The app's platform rows already carry IGDB ids, so there is no name
    mapping to do — and a hand-rolled one would drift from the real catalogue.
    Real ids: PS3=9, Vita=46 (confirmed against the live IGDB platform list)."""
    db_session.add_all(
        [
            models.Platform(name="PlayStation 3", display_name="PS3", igdb_id=9),
            models.Platform(name="PlayStation Vita", display_name="PS Vita", igdb_id=46),
        ]
    )
    db_session.commit()

    got = psn.igdb_platform_ids(db_session, ["PS3", "PSVITA"])
    assert sorted(got) == [9, 46], f"expected the platforms table's own igdb ids, got {got}"
    # An unresolvable token contributes nothing rather than guessing.
    assert psn.igdb_platform_ids(db_session, ["NotAPlatform"]) == []


def _prop_user(db, name):
    user = models.User(name=name, username=name, password_hash="x", api_token=f"{name}-tok")
    user.twitch_client_id, user.twitch_client_secret = "cid", "sec"
    db.add(user)
    db.add(models.Platform(name="PlayStation 3", display_name="PS3", igdb_id=9))
    db.flush()
    return user


def _cand(db, user, ext, title, kind="title_fix", status="pending", proposal_status=None, platform="PS3"):
    c = models.PsnReviewCandidate(
        user_id=user.id,
        external_id=ext,
        title=title,
        kind=kind,
        status=status,
        proposal_status=proposal_status,
        raw_data={"platform": platform},
    )
    db.add(c)
    return c


def test_only_overlapping_sets_are_flagged_as_contested(db_session):
    """Two sets for a title only COMPETE when they claim the same platform.

    Big Sky Infinity has a PS3 set and a PSVITA set — each already says which
    console it covers, so there is nothing to choose and nothing to warn about.
    Crimsonland has two sets both declaring PS3,PSVITA,PS4, where nothing says
    which is which and picking wrong silently drops one as a (game, platform)
    conflict.

    Warning on set_count alone cried wolf on every ordinary cross-gen pair."""
    user = _prop_user(db_session, "u-contested")
    for n in ("PS3", "PlayStation 4", "PlayStation Vita"):
        db_session.add(models.Platform(name=n, display_name=n))

    for ext, plat in (("NPWR03639_00", "PS3"), ("NPWR03640_00", "PSVITA")):
        c = _cand(db_session, user, ext, "Big Sky Infinity", kind="title_fix", platform=plat)
        c.raw_data = {"platform": plat, "normalizedName": "bigskyinfinity"}
    for ext in ("NPWR06670_00", "NPWR06085_00"):
        c = _cand(db_session, user, ext, "Crimsonland", kind="title_fix", platform="PS3,PSVITA,PS4")
        c.raw_data = {"platform": "PS3,PSVITA,PS4", "normalizedName": "crimsonland"}
    db_session.commit()

    rows = {r["key"]: r for r in psn.import_review_rows(db_session, user.id)}
    # Big Sky's two sets do not compete, so they are ONE row now (#212): one
    # decision, an entry per platform, each from its own set.
    assert "NPWR03640_00" not in rows, "folded into its sibling"
    big_sky = rows["NPWR03639_00"]
    assert big_sky["contested"] is False, "distinct platforms are already determined"
    assert sorted(big_sky["members"]) == ["NPWR03639_00", "NPWR03640_00"]
    # Crimsonland's identical claims genuinely compete, so they stay two rows.
    assert rows["NPWR06670_00"]["contested"] is True
    assert rows["NPWR06085_00"]["contested"] is True


def test_two_trophy_sets_for_one_title_are_one_decision(db_session):
    """Big Sky Infinity has a PS3 set and a Vita set — consecutive npCommIds,
    same 14 trophies, both 3/14. Two real progress records wanting two ENTRIES
    — and that is still what confirm creates. But they were two rows, each
    asking about its own platform, "set 1 of 2" / "set 2 of 2", and a PS+
    resubscription turned that into Balatro twice and Nioh 2 three times
    (#212). One game is one question: PS3 and/or Vita?

    Each platform's option comes from the set that OWNS it, so what is
    pre-ticked and what gets created are the same record's answer."""
    user = _prop_user(db_session, "u-sets")
    db_session.add(models.Platform(name="PS3", display_name="PlayStation 3"))
    for ext, plat in (("NPWR03639_00", "PS3"), ("NPWR03640_00", "PSVITA")):
        c = _cand(db_session, user, ext, "Big Sky Infinity", kind="title_fix", platform=plat)
        c.raw_data = {"platform": plat, "normalizedName": "bigskyinfinity"}
    db_session.commit()

    rows = psn.import_review_rows(db_session, user.id)
    assert len(rows) == 1, "one row for the game, not one per set"
    row = rows[0]
    assert row["key"] == "NPWR03639_00", "keyed by the smallest member id, so it is stable"
    assert sorted(row["members"]) == ["NPWR03639_00", "NPWR03640_00"]
    opts = {o["platform"]: o for o in row["options"]}
    assert set(opts) == {"PS3", "PSVITA"}, "the union of both sets' platforms"
    assert opts["PS3"]["owner"] == "NPWR03639_00" and opts["PSVITA"]["owner"] == "NPWR03640_00"
    assert all(o["selected"] for o in row["options"]), "each set pre-ticks its own platform"
    assert row["set_count"] == 1, "no 'set N of M' -- there is nothing left to explain"


def test_a_platform_claimed_by_a_decided_set_is_marked_on_its_sibling(db_session):
    """Crimsonland. Two trophy sets for one title, both declaring the identical
    PS3,PSVITA,PS4 — nothing in any feed says which console each covers. Confirm
    one on PS4 and the other must SHOW that PS4 is spoken for, or confirming it
    too drops silently as a (game, platform) conflict. That is how the 90% set's
    data vanished and Vita ended up showing 23%.

    Still overridable: the platform stays tickable, it just says who has it.

    Seeded as title_fix, because the sync holds every new title back that way
    now and the guard was scoped to cross_play until #180."""
    user = _prop_user(db_session, "u-claim")
    for n in ("PS3", "PlayStation 4", "PlayStation Vita"):
        db_session.add(models.Platform(name=n, display_name=n))
    decided = _cand(db_session, user, "NPWR06670_00", "Crimsonland", kind="title_fix", status="confirmed", platform="PS3,PSVITA,PS4")
    decided.raw_data = {"platform": "PS3,PSVITA,PS4", "normalizedName": "crimsonland"}
    decided.chosen_platforms = ["PS4"]
    pending = _cand(db_session, user, "NPWR06085_00", "Crimsonland", kind="title_fix", platform="PS3,PSVITA,PS4")
    pending.raw_data = {"platform": "PS3,PSVITA,PS4", "normalizedName": "crimsonland"}
    db_session.commit()

    row = next(r for r in psn.import_review_rows(db_session, user.id) if r["key"] == "NPWR06085_00")
    opts = {o["platform"]: o for o in row["options"]}
    assert opts["PS4"]["claimed_by"], "PS4 is taken by the other set and must say so"
    assert not opts["PS3"]["claimed_by"] and not opts["PSVITA"]["claimed_by"]


def test_rows_without_a_normalized_name_are_not_siblings(db_session):
    """They used to all bucket under "", so unrelated titles counted as several
    sets for one title — which marks their playtime unattributable and hides it."""
    user = _prop_user(db_session, "u-nosib")
    db_session.add(models.Platform(name="PS4", display_name="PlayStation 4"))
    for ext, title in (("CUSA0AA_00", "Alpha"), ("CUSA0BB_00", "Beta")):
        c = _cand(db_session, user, ext, title, kind="title_fix", platform="PS4")
        c.raw_data = {"platform": "PS4"}  # no normalizedName
    db_session.commit()

    rows = psn.import_review_rows(db_session, user.id)
    assert all(r["set_count"] == 1 for r in rows), "unrelated titles are not each other's sets"


def test_each_kind_of_row_says_why_it_is_actually_there(db_session):
    """The reason line only ever reported PLATFORM reasoning, so a media app
    read "Only one platform on this trophy set" — true, and not why it was in
    front of you. The queue became multi-kind; this text never did (#180).

    An igdb_link row is the one that already exists in the library, so it must
    not read like a pending import."""
    user = _prop_user(db_session, "u-reasons")
    db_session.add(models.Platform(name="PS4", display_name="PlayStation 4"))
    for ext, title, kind in (
        ("CUSA00130_00", "Amazon Prime Video", "media_app"),
        ("CUSA00900_00", "Bloodborne", "title_fix"),
        ("CUSA00901_00", "Already Here", "igdb_link"),
    ):
        c = _cand(db_session, user, ext, title, kind=kind, platform="PS4")
        c.raw_data = {"platform": "PS4"}
    db_session.commit()

    rows = {r["name"]: r["reason"] for r in psn.import_review_rows(db_session, user.id)}
    assert "media app" in rows["Amazon Prime Video"].lower()
    assert "platform" not in rows["Amazon Prime Video"].lower(), "the old bug: platform reasoning on a non-platform question"
    assert "library" in rows["Bloodborne"].lower()
    assert "already in your library" in rows["Already Here"].lower()


def test_the_merge_carries_the_concept_id():
    """Regression, and the second seam of its kind today (#180).

    merge_library builds merged items from a fixed set of keys, and `concept`
    was not one of them — so the concept fallback in _store_title_for could
    never fire. "Batman" had a concept page naming it properly, never reached
    it, and the lookup fell back to the bare word and proposed "Batman: The
    Enemy Within".

    Only the id is carried: concept.titleIds is the whole SKU family (37 for
    ELDEN RING) and nothing downstream reads it off the row."""
    played = [
        {
            "titleId": "CUSA05332_00",
            "name": "Batman",
            "category": "ps4_game",
            "concept": {"id": 221667, "titleIds": ["CUSA05332_00", "CUSA05333_00"]},
        }
    ]
    merged = psn.merge_library([], [], played)["merged"]
    assert merged[0]["conceptId"] == 221667
    assert "titleIds" not in str(merged[0].get("conceptId")), "just the id, not the family"


def test_an_exact_match_that_still_renames_is_a_question(db_session, monkeypatch):
    """ "matched" means IGDB knows the game AND our name is already right.

    An exact match can still produce a rename — Sony's "BattleWorldsKronos"
    matches "Battle Worlds: Kronos" once spacing is ignored — and labelling that
    matched made the modal say "the name is already right" while proposing to
    change it, and the row report an identity problem it did not have."""
    user = _prop_user(db_session, "u-spaceless")
    db_session.add(models.Platform(name="PS4", display_name="PlayStation 4", igdb_id=48))
    cand = _cand(db_session, user, "CUSA04483_00", "BattleWorldsKronos", platform="PS4")
    cand.raw_data = {"platform": "PS4"}
    db_session.commit()

    monkeypatch.setattr(psn.psn_store, "fetch_product", lambda p, locale=None: {"name": ""})

    def fake_search(term, platform_ids):
        return [{"id": 7206, "name": "Battle Worlds: Kronos", "platform_ids": platform_ids, "game_type": 0}]

    orig = psn._igdb_search_adapter
    psn._igdb_search_adapter = lambda *a, **k: fake_search
    try:
        psn.fill_review_proposals(db_session, user, store_sleep=0)
        db_session.commit()
    finally:
        psn._igdb_search_adapter = orig

    row = db_session.query(models.PsnReviewCandidate).filter_by(external_id="CUSA04483_00").one()
    assert row.proposed_title == "Battle Worlds: Kronos", "the spacing fix is a real improvement"
    assert row.proposal_status == "pending", "a rename is a question, not a settled match"


def test_search_terms_space_out_jammed_punctuation():
    """Sony writes "NieR:Automata" with no space after the colon, and IGDB
    returns ZERO results for that string while matching "NieR Automata"
    exactly — the words never get tokenized apart. Without this the row got no
    proposal at all once its store name (a bundle) was correctly rejected."""
    assert "NieR Automata" in psn.search_terms("NieR:Automata")
    # A title already spaced gains nothing and must not be searched twice.
    assert psn.search_terms("Gone Home") == ["Gone Home"]
    assert psn.search_terms("Ghost of Tsushima") == ["Ghost of Tsushima"]


def test_the_edition_that_matched_reaches_the_library(db_session, monkeypatch):
    """When an edition is folded onto its base game, WHICH edition matched is
    kept — the user owns "Game of the Yorha Edition", which bundles content the
    base game does not, and that is a different fact from matching NieR:
    Automata outright.

    Recorded rather than displayed, and it rides raw_data onto the library entry
    at confirm, which is where it is actually wanted (#180)."""
    user = _prop_user(db_session, "u-via")
    db_session.add(models.Platform(name="PS4", display_name="PlayStation 4", igdb_id=48))
    cand = _cand(db_session, user, "CUSA0NIER_00", "NieR Automata", platform="PS4")
    cand.raw_data = {"platform": "PS4", "normalizedName": "nierautomata", "titleId": "CUSA0NIER_00", "name": "NieR Automata"}
    db_session.commit()

    monkeypatch.setattr(psn.psn_store, "fetch_product", lambda p, locale=None: {"name": ""})

    def fake_search(term, platform_ids):
        # the edition, typed as a bundle, carrying its version_parent
        return [
            {
                "id": 55555,
                "name": "Nier: Automata - Game of the Yorha Edition",
                "platform_ids": platform_ids,
                "game_type": 3,
                "version_parent": {"id": 11208, "name": "NieR: Automata"},
            }
        ]

    orig = psn._igdb_search_adapter
    psn._igdb_search_adapter = lambda *a, **k: fake_search
    try:
        psn.fill_review_proposals(db_session, user, store_sleep=0)
        db_session.commit()
    finally:
        psn._igdb_search_adapter = orig

    row = db_session.query(models.PsnReviewCandidate).filter_by(external_id="CUSA0NIER_00").one()
    assert row.proposed_igdb_id == 11208, "folded onto the base game"
    assert row.raw_data["matchedVia"] == {"name": "Nier: Automata - Game of the Yorha Edition", "igdb_id": 55555}

    psn.confirm_entry_decision(db_session, user, "CUSA0NIER_00", ["PS4"])
    db_session.commit()
    rel = db_session.query(models.GameRelease).filter_by(source="psn", external_id="CUSA0NIER_00").one()
    assert rel.raw_data["matchedVia"]["igdb_id"] == 55555, "and it reaches the library entry"


def test_psvr_games_are_searched_on_the_headset_too(db_session):
    """Sony has no VR platform — a PSVR game's trophy set and its purchase both
    report PS4 — but IGDB models PlayStation VR separately.

    Moss is IGDB 37095 on platforms 165/390/163/…, with NO 48. Filtering the
    search to 48 excluded the game from its own lookup, so the row got whatever
    else mentioned "moss": "Where Moss Grows". ASTRO BOT Rescue Mission came
    back unidentified by the same route. The filter is "any of", so widening
    only lets the real game back in."""
    db_session.add(models.Platform(name="PS4", display_name="PlayStation 4", igdb_id=48))
    db_session.add(models.Platform(name="PS5", display_name="PlayStation 5", igdb_id=167))
    db_session.commit()

    assert psn.igdb_platform_ids(db_session, ["PS4"]) == [48, 165], "PS4 carries PlayStation VR"
    assert psn.igdb_platform_ids(db_session, ["PS5"]) == [167, 390], "PS5 carries PSVR2"

    # And the reverse, or accepting a VR game's proposal strikes out the only
    # platform it has and confirming creates nothing.
    assert psn._platform_in_igdb_set(db_session, "PS4", [165]) is True
    assert psn._platform_in_igdb_set(db_session, "PS4", [48]) is True
    assert psn._platform_in_igdb_set(db_session, "PS5", [165]) is False, "a PS4 headset is not a PS5"


def test_artwork_is_refetched_when_the_name_moves_on(db_session):
    """Art found for "Batman" is a different game's cover once the row reads
    "Batman: The Telltale Series" — confidently wrong, which is worse than none.

    The gap query only ever looked for MISSING art, so a renamed row kept its
    old cover forever. It now also refetches when the name it was fetched under
    is no longer the name the row carries."""
    user = _prop_user(db_session, "u-refetch")

    settled = _cand(db_session, user, "CUSA0AAA_00", "Bloodborne", platform="PS4")
    settled.thumbnail_url, settled.hero_url = "grid.png", "hero.png"
    settled.raw_data = {"platform": "PS4", "artForTitle": "Bloodborne"}

    renamed = _cand(db_session, user, "CUSA0BBB_00", "Batman", platform="PS4")
    renamed.thumbnail_url, renamed.hero_url = "grid.png", "hero.png"
    renamed.proposed_title = "Batman: The Telltale Series"
    renamed.raw_data = {"platform": "PS4", "artForTitle": "Batman"}
    db_session.commit()

    gaps = {g["external_id"]: g["title"] for g in psn.review_thumbnail_gaps(db_session, user.id)}
    assert "CUSA0AAA_00" not in gaps, "art still matches its name — nothing to do"
    assert gaps["CUSA0BBB_00"] == "Batman: The Telltale Series", "refetch under the name it has now"


def test_artwork_searches_the_corrected_name(db_session):
    """SGDB is asked for the best name we hold, not Sony's (#180).

    A sparse feed name is precisely what SGDB cannot resolve — "Batman" returns
    nothing usable — and precisely what IGDB has already corrected on the row.
    Searching the raw name meant the rows most in need of art were the ones
    guaranteed never to get any."""
    user = _prop_user(db_session, "u-art")
    sparse = _cand(db_session, user, "CUSA05332_00", "Batman", platform="PS4")
    sparse.proposed_title = "Batman: The Telltale Series"
    sparse.proposed_igdb_id = 14746
    sparse.proposal_status = "pending"
    plain = _cand(db_session, user, "CUSA00900_00", "Bloodborne", platform="PS4")
    plain.proposal_status = "matched"
    db_session.commit()

    gaps = {g["external_id"]: g["title"] for g in psn.review_thumbnail_gaps(db_session, user.id)}
    assert gaps["CUSA05332_00"] == "Batman: The Telltale Series"
    assert gaps["CUSA00900_00"] == "Bloodborne", "with nothing proposed, Sony's name is the best we have"


def test_better_sony_data_reopens_a_settled_row(db_session):
    """The PS+ lifecycle (#180). "Batman" was confirmed under Sony's sparse name
    because nothing could identify it — no purchase meant no productId meant no
    store name. Renewing PS+ puts the purchase back, so the sync can now do
    better and says so, instead of leaving the entry wrong forever and relying
    on the user knowing a relink button exists."""
    user = _prop_user(db_session, "u-reopen")
    user.twitch_client_id, user.twitch_client_secret = "cid", "sec"
    cand = _cand(db_session, user, "CUSA05332_00", "Batman", status="confirmed", platform="PS4")
    cand.raw_data = {"platform": "PS4"}  # no productId, no concept: nothing to go on
    cand.chosen_platforms = ["PS4"]
    db_session.commit()

    # Same data again: nothing new, so nothing is disturbed.
    same = {"name": "Batman", "titleId": "CUSA05332_00", "platform": "PS4", "sources": ["titles"]}
    out = psn.import_merged(db_session, user, [same])
    db_session.commit()
    assert out["reopened"] == 0, "a re-sync with identical data must never resurface a decision"
    assert db_session.query(models.PsnReviewCandidate).filter_by(external_id="CUSA05332_00").one().status == "confirmed"

    # PS+ renewed: the purchase is back, so a store name is reachable.
    richer = {**same, "productId": "UP1018-CUSA05332_00-BATMANTELLTALE00", "sources": ["purchased", "titles"]}
    out = psn.import_merged(db_session, user, [richer])
    db_session.commit()
    assert out["reopened"] == 1
    row = db_session.query(models.PsnReviewCandidate).filter_by(external_id="CUSA05332_00").one()
    assert row.status == "pending", "back in the queue as a proposed change"
    assert row.proposal_status is None, "and eligible to be looked up again"


def test_a_dismissal_is_never_reopened(db_session):
    """A dismissal is an answer, not a gap. Better data does not entitle the
    sync to re-ask something already refused outright — that is how a queue
    turns into a treadmill."""
    user = _prop_user(db_session, "u-dismissed")
    user.twitch_client_id, user.twitch_client_secret = "cid", "sec"
    cand = _cand(db_session, user, "CUSA00130_00", "Amazon Prime Video", status="dismissed", platform="PS4")
    cand.raw_data = {"platform": "PS4"}
    db_session.commit()

    richer = {
        "name": "Amazon Prime Video",
        "titleId": "CUSA00130_00",
        "platform": "PS4",
        "productId": "UP0000-CUSA00130_00-XXXXXXXXXXXXXXXX",
        "sources": ["purchased"],
    }
    out = psn.import_merged(db_session, user, [richer])
    db_session.commit()
    assert out["reopened"] == 0
    assert db_session.query(models.PsnReviewCandidate).filter_by(external_id="CUSA00130_00").one().status == "dismissed"


def test_a_resync_does_not_forget_what_you_refused(db_session):
    """The crawl payload is refreshed wholesale on every sync — trophy progress
    and playtime move — but three keys on that blob are NOT crawl data.

    rejectedTitle is the name you already turned down. Losing it meant a resync
    silently re-asked a refused question, so the refusal memory lasted exactly
    until the next sync. storeTitle is the fetch cache; losing it re-fetched
    hundreds of store pages for nothing."""
    user = _prop_user(db_session, "u-carry")
    cand = _cand(db_session, user, "CUSA07000_00", "Thing", platform="PS4")
    cand.raw_data = {
        "platform": "PS4",
        "rejectedTitle": "Wrong Guess",
        "storeTitle": "Thing: Special Edition",
        "proposalVersion": 1,
        "trophyProgress": 10,
    }
    db_session.commit()

    fresh = {"name": "Thing", "titleId": "CUSA07000_00", "platform": "PS4", "trophyProgress": 55, "sources": ["titles"]}
    psn._upsert_review_candidate(db_session, user, fresh, "title_fix")
    db_session.commit()

    raw = db_session.query(models.PsnReviewCandidate).filter_by(external_id="CUSA07000_00").one().raw_data
    assert raw["trophyProgress"] == 55, "crawl data IS refreshed"
    assert raw["rejectedTitle"] == "Wrong Guess", "a refusal must survive a resync"
    assert raw["storeTitle"] == "Thing: Special Edition"
    assert raw["proposalVersion"] == 1


def test_a_refused_name_is_not_proposed_again(db_session, monkeypatch):
    """Reopening must carry refusals forward. Otherwise the next lookup offers
    the name you already turned down, every sync, and a row reappearing stops
    meaning anything changed."""
    user = _prop_user(db_session, "u-refused")
    db_session.add(models.Platform(name="PS4", display_name="PlayStation 4", igdb_id=48))
    cand = _cand(db_session, user, "CUSA09999_00", "Sparse", platform="PS4")
    cand.raw_data = {"platform": "PS4", "rejectedTitle": "Sparse Name Deluxe"}
    db_session.commit()

    monkeypatch.setattr(psn.psn_store, "fetch_product", lambda p, locale=None: {"name": ""})

    def fake_search(term, platform_ids):
        return [{"id": 77, "name": "Sparse Name Deluxe", "platform_ids": platform_ids, "game_type": 0}]

    orig = psn._igdb_search_adapter
    psn._igdb_search_adapter = lambda *a, **k: fake_search
    try:
        psn.fill_review_proposals(db_session, user, store_sleep=0)
        db_session.commit()
    finally:
        psn._igdb_search_adapter = orig

    row = db_session.query(models.PsnReviewCandidate).filter_by(external_id="CUSA09999_00").one()
    assert row.proposal_status == "rejected", "the same refused name must not come back as a question"


def test_the_store_name_is_fetched_during_the_sync_and_cached(db_session, monkeypatch):
    """Batman, end to end. The store name is fetched HERE — during the review
    lookup — rather than by the store-metadata job, because that job works on
    library ENTRIES and this row is not an entry yet. Waiting until after
    import is what forced the correct-then-relink dance across three buttons.

    Cached on the row, so a re-sync over hundreds of rows spends nothing."""
    user = _prop_user(db_session, "u-store")
    db_session.add(models.Platform(name="PS4", display_name="PlayStation 4", igdb_id=48))
    cand = _cand(db_session, user, "CUSA05332_00", "Batman", platform="PS4")
    cand.raw_data = {"platform": "PS4", "productId": "UP1018-CUSA05332_00-BATMANTELLTALE00"}
    db_session.commit()

    fetches = []

    def fake_fetch(product_id, locale=None):
        fetches.append(product_id)
        return {"name": "Batman: The Telltale Series"}

    monkeypatch.setattr(psn.psn_store, "fetch_product", fake_fetch)

    def fake_search(term, platform_ids):
        # Sony's "Batman" is a dart throw; only the store's name identifies it.
        if "telltale" not in term.lower():
            return []
        return [{"id": 501, "name": "Batman: The Telltale Series", "platform_ids": platform_ids, "game_type": 0}]

    orig = psn._igdb_search_adapter
    psn._igdb_search_adapter = lambda *a, **k: fake_search
    try:
        psn.fill_review_proposals(db_session, user, store_sleep=0)
        db_session.commit()
        row = db_session.query(models.PsnReviewCandidate).filter_by(external_id="CUSA05332_00").one()
        assert row.proposed_title == "Batman: The Telltale Series", "the store name identified it"
        assert row.proposed_igdb_id == 501
        assert row.raw_data["storeTitle"] == "Batman: The Telltale Series", "cached on the row"

        # A re-sync must not pay for it again. Reset the row's lookup state so
        # it is eligible, and confirm the cache — not the network — answers.
        row.proposal_status = None
        db_session.commit()
        psn.fill_review_proposals(db_session, user, store_sleep=0)
    finally:
        psn._igdb_search_adapter = orig

    assert fetches == ["UP1018-CUSA05332_00-BATMANTELLTALE00"], "fetched once, then cached"


def test_a_transient_store_failure_is_not_cached_as_no_name(db_session, monkeypatch):
    """A flaky fetch must not permanently decide this game has no store name.
    A 404 is a real answer (delisted) and is cached; anything else retries."""
    user = _prop_user(db_session, "u-flaky")
    cand = _cand(db_session, user, "CUSA07777_00", "Sparse", platform="PS3")
    cand.raw_data = {"platform": "PS3", "productId": "UP0000-CUSA07777_00-XXXXXXXXXXXXXXXX"}
    db_session.commit()

    def boom(product_id, locale=None):
        raise httpx.ConnectError("network went away")

    monkeypatch.setattr(psn.psn_store, "fetch_product", boom)
    assert psn._store_title_for(cand, sleep=0) == ""
    assert "storeTitle" not in (cand.raw_data or {}), "a transient failure must stay retryable"

    monkeypatch.setattr(psn.psn_store, "fetch_product", lambda p, locale=None: (_ for _ in ()).throw(psn.psn_store.ProductNotFound("gone")))
    assert psn._store_title_for(cand, sleep=0) == ""
    assert cand.raw_data["storeTitle"] == "", "delisted IS an answer — cache it"


def test_trophy_only_rows_are_held_back_for_review_not_imported(db_session):
    """A trophy-set name is often wrong and Sony can never improve it — no store
    record exists for these generations (#181), and there's no playtime or
    metadata to fall back on. Importing one silently is how "SF3: Online
    Edition" became a library entry nobody knew was wrong. So it is held back
    and the entry is created on confirm, under the approved name. There is no
    rename path because nothing is written under the bad name first."""
    user = _prop_user(db_session, "u-hold")
    db_session.commit()

    merged = [
        {"name": "SF3: Online Edition", "npCommunicationId": "NPWR01456_00", "platform": "PS3"},
        {"name": "Bloodborne", "titleId": "CUSA00900_00", "platform": "PS4"},
    ]
    db_session.add(models.Platform(name="PlayStation 4", display_name="PS4", igdb_id=48))
    db_session.commit()

    result = psn.import_merged(db_session, user, merged)
    db_session.commit()

    held = db_session.query(models.PsnReviewCandidate).filter_by(external_id="NPWR01456_00").first()
    assert held is not None, "a suspect trophy-set name must not import silently"
    assert held.kind == "title_fix"
    assert result["needs_review"] >= 1

    titles_in_lib = {g.title for g in db_session.query(models.Game).all()}
    assert "SF3: Online Edition" not in titles_in_lib, "held back, so never written under the bad name"
    # This user HAS IGDB credentials, so store-backed titles are vetted too and
    # wait alongside the trophy-only one — Sony's store names go wrong in their
    # own way ("Ghost of Tsushima Legends", edition suffixes, an Elden Ring
    # bonus guide arriving as a game). Without credentials there is nothing to
    # check against and they import directly, which the other import tests cover.
    assert "Bloodborne" not in titles_in_lib
    store_row = db_session.query(models.PsnReviewCandidate).filter_by(external_id="CUSA00900_00").first()
    assert store_row is not None and store_row.kind == "title_fix"


def test_proposal_job_runs_on_candidates_not_the_library(db_session):
    """Phase 1 is candidates only — nothing in the library is touched. Walking
    existing library entries to attach igdb_ids is phase 2 (#161), and a
    button rather than part of sync."""
    user = _prop_user(db_session, "u-cand")
    _cand(db_session, user, "NPWR00001_00", "Shinovi Versus")
    _cand(db_session, user, "CUSA00001_00", "Store Backed Name")  # store name is fine
    db_session.commit()

    seen = []

    def fake_search(term, platform_ids):
        seen.append(term)
        # A realistic correction: the canonical name ADDS a franchise prefix.
        # An unrelated name is now rejected by the similarity gate, which is
        # what stops "ELDEN RING" becoming "Elden Ring Nightreign".
        return [{"id": 1, "name": "Senran Kagura: Shinovi Versus", "platform_ids": platform_ids}]

    import backend.psn as psn_mod

    orig = psn_mod._igdb_search_adapter
    psn_mod._igdb_search_adapter = lambda *a, **k: fake_search
    try:
        out = psn_mod.fill_review_proposals(db_session, user)
    finally:
        psn_mod._igdb_search_adapter = orig

    # Store-backed rows ARE looked up now. The old rule skipped them on the
    # theory that a store name is fine as-is, which the PS4/PS5 import
    # disproved — and with the sync holding those rows back too, skipping them
    # would queue them and then never ask IGDB anything about them (#180).
    assert seen == ["Shinovi Versus", "Store Backed Name"]
    assert out["checked"] == 2 and out["proposed"] == 1
    row = db_session.query(models.PsnReviewCandidate).filter_by(external_id="NPWR00001_00").first()
    assert row.proposed_title == "Senran Kagura: Shinovi Versus"
    assert row.proposal_status == "pending"


def test_proposal_job_records_a_miss_so_it_stays_visible(db_session):
    """SF3: IGDB cannot expand the abbreviation. The row is marked, not
    forgotten — it still shows in the queue so the name can be fixed by hand."""
    user = _prop_user(db_session, "u-miss")
    _cand(db_session, user, "NPWR09999_00", "SF3: Online Edition")
    db_session.commit()

    import backend.psn as psn_mod

    orig = psn_mod._igdb_search_adapter
    psn_mod._igdb_search_adapter = lambda *a, **k: lambda term, pids: []
    try:
        out = psn_mod.fill_review_proposals(db_session, user)
    finally:
        psn_mod._igdb_search_adapter = orig

    assert out["no_match"] == 1 and out["proposed"] == 0
    row = db_session.query(models.PsnReviewCandidate).filter_by(external_id="NPWR09999_00").first()
    assert row.proposal_status == "none", "recorded, so a re-sync doesn't pay for the same miss"
    assert row.proposed_title is None


def test_proposal_job_skips_rows_already_looked_up_or_decided(db_session):
    """Self-gating is what makes this safe to chain off a sync — but it gates on
    "looked up BY THIS MATCHER", not merely "looked up".

    Gating on the latter froze every answer in place: a matcher improvement
    could never reach rows that had already been asked about, and the only way
    to revisit them was hand-written SQL against the candidates table."""
    user = _prop_user(db_session, "u-skip")
    _cand(db_session, user, "NPWR00002_00", "Decided", status="confirmed")
    current = {"platform": "PS3", "proposalVersion": psn._PROPOSAL_VERSION, "searchProfile": psn._SEARCH_PROFILE}
    proposed = _cand(db_session, user, "NPWR00003_00", "Proposed", proposal_status="pending")
    proposed.raw_data = dict(current)
    missed = _cand(db_session, user, "NPWR00004_00", "Missed", proposal_status="none")
    missed.raw_data = dict(current)
    db_session.commit()

    import backend.psn as psn_mod

    called = []
    orig = psn_mod._igdb_search_adapter
    psn_mod._igdb_search_adapter = lambda *a, **k: lambda t, p: called.append(t) or []
    try:
        out = psn_mod.fill_review_proposals(db_session, user)
    finally:
        psn_mod._igdb_search_adapter = orig

    assert called == [], f"no IGDB calls should be spent, got {called}"
    assert out["checked"] == 0

    # ...but a row answered by an OLDER matcher is asked again, so an
    # improvement reaches it on the next sync without anyone running SQL.
    stale = db_session.query(models.PsnReviewCandidate).filter_by(external_id="NPWR00003_00").one()
    stale.raw_data = {"platform": "PS3", "proposalVersion": psn._PROPOSAL_VERSION - 1}
    db_session.commit()

    called.clear()
    psn_mod._igdb_search_adapter = lambda *a, **k: lambda t, p: called.append(t) or []
    try:
        out = psn_mod.fill_review_proposals(db_session, user, store_sleep=0)
    finally:
        psn_mod._igdb_search_adapter = orig
    assert out["checked"] == 1, "a stale proposal is revisited"


def test_proposal_job_is_a_no_op_without_igdb_credentials(db_session):
    """No Twitch/IGDB key means no lookup — and it must say so rather than
    silently reporting zero suggestions, which reads as 'nothing to fix'."""
    user = models.User(name="u-nokey", username="u-nokey", password_hash="x", api_token="nokey-tok")
    db_session.add(user)
    db_session.commit()
    out = psn.fill_review_proposals(db_session, user)
    assert out["skipped_no_credentials"] is True
    assert out["checked"] == 0


def test_one_queue_carries_both_kinds_and_their_proposals(db_session):
    """A trophy set can need its name approved, its platforms chosen, or BOTH.
    Splitting those into two queues would mean importing one game required
    visiting two places, with no ordering guarantee — and a row needing both
    would either appear twice or land in whichever queue won."""
    user = _prop_user(db_session, "u-queue")
    db_session.add(models.Platform(name="PlayStation Vita", display_name="PS Vita", igdb_id=46))
    db_session.flush()

    # Needs BOTH: cross-play platforms AND a name fix.
    db_session.add(
        models.PsnReviewCandidate(
            user_id=user.id,
            external_id="NPWR0BOTH_00",
            title="閃乱カグラ SHINOVI VERSUS",
            kind="cross_play",
            status="pending",
            raw_data={"platform": "PS3,PSVITA", "trophyTitlePlatform": "PS3,PSVITA"},
            proposed_title="Senran Kagura: Shinovi Versus",
            proposed_igdb_id=11536,
            proposed_platforms=[46],
            proposal_status="pending",
        )
    )
    # Needs only a name fix — imported cleanly, single platform.
    db_session.add(
        models.PsnReviewCandidate(
            user_id=user.id,
            external_id="NPWR0NAME_00",
            title="SF3: Online Edition",
            kind="title_fix",
            status="pending",
            raw_data={"platform": "PS3", "trophyTitlePlatform": "PS3"},
            proposal_status="none",
        )
    )
    db_session.commit()

    rows = {r["external_id"]: r for r in psn.import_review_rows(db_session, user.id)}
    assert set(rows) == {"NPWR0BOTH_00", "NPWR0NAME_00"}, "both kinds share one queue"

    both = rows["NPWR0BOTH_00"]
    assert both["proposed_title"] == "Senran Kagura: Shinovi Versus"
    assert both["proposal_status"] == "pending"
    # Accepting narrows the platform choice to what IGDB confirms: the trophy
    # set claims PS3,PSVITA, IGDB says Vita, and the phantom PS3 losing its
    # tick IS the correction. Asserted through the options the view renders
    # rather than a proposed_platforms field nothing read.
    assert [o["platform"] for o in both["options"] if o["selected"]] == ["PSVITA"]
    assert both["kind"] == "cross_play", "this row is here for its platforms too"

    unknown = rows["NPWR0NAME_00"]
    assert unknown["proposal_status"] == "none", "an unidentified row still has to be seen"
    assert unknown["proposed_title"] is None
    assert unknown["kind"] == "title_fix", "a name-only row still sits in the same queue"


def test_pre_ticks_are_not_filtered_by_hardware_owned(db_session):
    """One cross-buy purchase puts every version on the account whether or not
    the console was ever in the house — and a PS3 sold years ago doesn't
    un-buy the PS3 copy. So every platform in the set is pre-ticked.

    Narrowing comes from the two things that actually know something: a
    cross-buy exception (sold separately per platform), and an accepted IGDB
    proposal restricting to the platforms the game really shipped on."""
    _seed_platforms(db_session)
    user = _user(db_session, "notick")
    # Nothing at all in the library — under an ownership filter this would be
    # the worst case, with no evidence for any platform.
    db_session.add(
        models.PsnReviewCandidate(
            user_id=user.id,
            external_id="NPWR_XBUY_00",
            title="Shovel Knight: Treasure Trove",
            kind="cross_play",
            status="pending",
            raw_data={"platform": "PS3,PSVITA,PS4", "normalizedName": "shovelknighttreasuretrove"},
        )
    )
    db_session.commit()

    row = psn.import_review_rows(db_session, user.id)[0]
    ticked = {o["platform"] for o in row["options"] if o["selected"]}
    assert ticked == {"PS3", "PSVITA", "PS4"}, f"every platform in the set should pre-tick, got {ticked}"


def test_accepting_the_igdb_name_creates_the_entry_under_it(client, db_session):
    """The corrected name is applied AT CREATION — the bad name is never
    written, so there is nothing to rename. Approving the name and choosing
    platforms is ONE decision on ONE row."""
    _seed_platforms(db_session)
    token = _signup_and_login(client)
    user = db_session.query(models.User).filter_by(api_token=token).first()
    # Most trophy-only rows are PS3/Vita, and a cross-buy set narrowed by IGDB
    # commonly resolves to Vita alone. Seeded here rather than in the shared
    # fixture, which other tests assert exact platform sets against.
    db_session.add(models.Platform(name="PSVITA", display_name="PlayStation Vita"))
    db_session.flush()
    db_session.add(
        models.PsnReviewCandidate(
            user_id=user.id,
            external_id="NPWR03481_00",
            title="閃乱カグラ SHINOVI VERSUS",
            kind="cross_play",
            status="pending",
            raw_data={
                "npCommunicationId": "NPWR03481_00",
                "name": "閃乱カグラ SHINOVI VERSUS",
                "displayName": "閃乱カグラ SHINOVI VERSUS",
                "platform": "PS3,PSVITA",
                "normalizedName": "shinoviversus",
            },
            proposed_title="Senran Kagura: Shinovi Versus",
            proposed_igdb_id=11536,
            proposed_platforms=[46],
            proposal_status="pending",
        )
    )
    db_session.commit()

    r = client.post("/tools/psn-review/NPWR03481_00/confirm", data={"platforms": ["PSVITA"]}, headers={"HX-Request": "true"})
    assert r.status_code == 200

    games = {g.title for g in db_session.query(models.Game).all()}
    assert "Senran Kagura: Shinovi Versus" in games
    assert "閃乱カグラ SHINOVI VERSUS" not in games, "the bad name must never be written"
    game = db_session.query(models.Game).filter_by(title="Senran Kagura: Shinovi Versus").one()
    assert game.igdb_id == 11536, "the id is what later unblocks metadata and the match veto"


def test_confirm_applies_the_igdb_name_with_nothing_asked_of_the_page(client, db_session):
    """The regression: post EXACTLY what the Confirm button posts.

    Both views hx-include only "#psn-opts-<key> input:checked", i.e. the
    platform ticks -- there is no name field and has not been one since the
    accept/reject decision moved inline. Confirm read the name off a
    use_proposed form value anyway, so it was false on every request and every
    row landed under Sony's name while the card showed IGDB's.

    Sony calls this one "BattleWorldsKronos"; the whole reason to ask IGDB is to
    get "Battle Worlds: Kronos" out of it.
    """
    _seed_platforms(db_session)
    token = _signup_and_login(client)
    user = db_session.query(models.User).filter_by(api_token=token).first()
    db_session.add(
        models.PsnReviewCandidate(
            user_id=user.id,
            external_id="NPWR0KRONOS",
            title="BattleWorldsKronos",
            kind="cross_play",
            status="pending",
            raw_data={
                "npCommunicationId": "NPWR0KRONOS",
                "name": "BattleWorldsKronos",
                "displayName": "BattleWorldsKronos",
                "platform": "PS4",
                "normalizedName": "battleworldskronos",
            },
            proposed_title="Battle Worlds: Kronos",
            proposed_igdb_id=7206,
            proposed_platforms=[48],
            proposal_status="pending",
        )
    )
    db_session.commit()

    r = client.post("/tools/psn-review/NPWR0KRONOS/confirm", data={"platforms": ["PS4"]}, headers={"HX-Request": "true"})
    assert r.status_code == 200

    games = {g.title for g in db_session.query(models.Game).all()}
    assert "Battle Worlds: Kronos" in games, "the corrected name is the point of the lookup"
    assert "BattleWorldsKronos" not in games, "Sony's run-together name must never be written"
    assert db_session.query(models.Game).filter_by(title="Battle Worlds: Kronos").one().igdb_id == 7206


def test_bulk_confirm_applies_the_igdb_name_too(client, db_session):
    """Same rule through the bulk path, which posts platforms per row and
    nothing else. It used to read the name off an element that no longer
    existed, so it reported "keep Sony's" for every row it ever sent."""
    import json as _json

    _seed_platforms(db_session)
    token = _signup_and_login(client)
    user = db_session.query(models.User).filter_by(api_token=token).first()
    db_session.add(
        models.PsnReviewCandidate(
            user_id=user.id,
            external_id="NPWR0KRONOS2",
            title="BattleWorldsKronos",
            kind="cross_play",
            status="pending",
            raw_data={"platform": "PS4", "normalizedName": "battleworldskronos"},
            proposed_title="Battle Worlds: Kronos",
            proposed_igdb_id=7206,
            proposed_platforms=[48],
            proposal_status="pending",
        )
    )
    db_session.commit()

    payload = _json.dumps({"NPWR0KRONOS2": {"platforms": ["PS4"]}})
    r = client.post("/tools/psn-review/bulk-confirm", data={"selections": payload}, headers={"HX-Request": "true"})
    assert r.status_code == 200

    games = {g.title for g in db_session.query(models.Game).all()}
    assert "Battle Worlds: Kronos" in games
    assert "BattleWorldsKronos" not in games


def test_a_rejected_proposal_keeps_sonys_name(client, db_session):
    """Sony's name survives exactly one way: the proposal was turned down.

    This test used to assert that confirming with no flag on the request kept
    Sony's name -- which is exactly what the page posts, so the suite was
    asserting the bug as the specification. A row carrying a rename you can read
    off the card must create the entry under it; only a rejection opts out.

    Shape here is the re-refused one: proposed_title still set, status
    "rejected" (psn.py sets that when a suggestion matches a name already turned
    down), so both halves of the check are exercised."""
    _seed_platforms(db_session)
    token = _signup_and_login(client)
    user = db_session.query(models.User).filter_by(api_token=token).first()
    db_session.add(
        models.PsnReviewCandidate(
            user_id=user.id,
            external_id="NPWR00791_00",
            title="Modern Warfare 2",
            kind="cross_play",
            status="pending",
            raw_data={
                "npCommunicationId": "NPWR00791_00",
                "name": "Modern Warfare 2",
                "displayName": "Modern Warfare 2",
                "platform": "PS3",
                "normalizedName": "modernwarfare2",
            },
            proposed_title="Call of Duty: Modern Warfare 2",
            proposed_igdb_id=559,
            proposed_platforms=[9],
            proposal_status="rejected",
        )
    )
    db_session.commit()

    client.post("/tools/psn-review/NPWR00791_00/confirm", data={"platforms": ["PS3"]}, headers={"HX-Request": "true"})

    games = {g.title for g in db_session.query(models.Game).all()}
    assert "Modern Warfare 2" in games
    assert "Call of Duty: Modern Warfare 2" not in games


def test_rejecting_a_proposal_discards_the_whole_match(client, db_session):
    """Name and platforms go together. A lookup wrong about the name has no
    claim to be right about the platforms it returned — honouring half of a
    rejected match would map the row to the wrong name AND platform."""
    _seed_platforms(db_session)
    token = _signup_and_login(client)
    user = db_session.query(models.User).filter_by(api_token=token).first()
    db_session.add(
        models.PsnReviewCandidate(
            user_id=user.id,
            external_id="NPWR0BAD_00",
            title="Some Trophy Set",
            kind="cross_play",
            status="pending",
            raw_data={"platform": "PS3,PSVITA", "normalizedName": "sometrophyset"},
            proposed_title="Wrong Game",
            proposed_igdb_id=1,
            proposed_platforms=[9],
            proposal_status="pending",
        )
    )
    db_session.commit()

    r = client.post("/tools/psn-review/NPWR0BAD_00/reject-name", headers={"HX-Request": "true"})
    assert r.status_code == 200

    cand = db_session.query(models.PsnReviewCandidate).filter_by(external_id="NPWR0BAD_00").one()
    assert cand.proposal_status == "rejected"
    assert cand.proposed_title is None and cand.proposed_igdb_id is None
    assert cand.proposed_platforms is None, "the platform narrowing goes with the name"
    assert cand.status == "pending", "the row stays in the queue with Sony's raw data"
    assert cand.title == "Some Trophy Set"


def test_bulk_confirm_honours_the_igdb_name(client, db_session):
    """Bulk posted platforms only, so bulk-confirming a row that was visibly
    showing the IGDB name created the entry under Sony's — the per-row Confirm
    honoured the suggestion and bulk silently did not."""
    import json as _json

    _seed_platforms(db_session)
    token = _signup_and_login(client)
    user = db_session.query(models.User).filter_by(api_token=token).first()
    db_session.add(
        models.PsnReviewCandidate(
            user_id=user.id,
            external_id="NPWR00791_00",
            title="Modern Warfare 2",
            kind="cross_play",
            status="pending",
            raw_data={
                "npCommunicationId": "NPWR00791_00",
                "name": "Modern Warfare 2",
                "displayName": "Modern Warfare 2",
                "platform": "PS3",
                "normalizedName": "modernwarfare2",
            },
            proposed_title="Call of Duty: Modern Warfare 2",
            proposed_igdb_id=559,
            proposed_platforms=[9],
            proposal_status="pending",
        )
    )
    db_session.commit()

    payload = _json.dumps({"NPWR00791_00": {"platforms": ["PS3"]}})
    r = client.post("/tools/psn-review/bulk-confirm", data={"selections": payload}, headers={"HX-Request": "true"})
    assert r.status_code == 200

    games = {g.title for g in db_session.query(models.Game).all()}
    assert "Call of Duty: Modern Warfare 2" in games, "bulk must honour the accepted name"
    assert "Modern Warfare 2" not in games


def test_bulk_confirm_still_accepts_the_old_payload_shape(client, db_session):
    """A page loaded before the shape changed posts a bare list. It must confirm
    the platforms rather than being silently dropped as malformed."""
    import json as _json

    _seed_platforms(db_session)
    token = _signup_and_login(client)
    user = db_session.query(models.User).filter_by(api_token=token).first()
    db_session.add(
        models.PsnReviewCandidate(
            user_id=user.id,
            external_id="NPWR00123_00",
            title="Some Game",
            kind="cross_play",
            status="pending",
            raw_data={
                "npCommunicationId": "NPWR00123_00",
                "name": "Some Game",
                "displayName": "Some Game",
                "platform": "PS3",
                "normalizedName": "somegame",
            },
        )
    )
    db_session.commit()

    payload = _json.dumps({"NPWR00123_00": ["PS3"]})
    r = client.post("/tools/psn-review/bulk-confirm", data={"selections": payload}, headers={"HX-Request": "true"})
    assert r.status_code == 200
    cand = db_session.query(models.PsnReviewCandidate).filter_by(external_id="NPWR00123_00").one()
    assert cand.status == "confirmed"


def test_a_typed_name_beats_both_sony_and_igdb(client, db_session):
    """When the trophy-set name AND the IGDB suggestion are both wrong, the fix
    belongs in the review row. Otherwise the only route is accepting a name you
    know is bad to create the entry, then editing it in the library after."""
    _seed_platforms(db_session)
    token = _signup_and_login(client)
    user = db_session.query(models.User).filter_by(api_token=token).first()
    db_session.add(
        models.PsnReviewCandidate(
            user_id=user.id,
            external_id="NPWR0TYPE_00",
            title="METAL GEAR SOLID 4",
            kind="title_fix",
            status="pending",
            raw_data={
                "npCommunicationId": "NPWR0TYPE_00",
                "name": "METAL GEAR SOLID 4",
                "displayName": "METAL GEAR SOLID 4",
                "platform": "PS3",
                "normalizedName": "metalgearsolid4",
            },
            proposed_title="Metal Gear Solid 4 Database",
            proposed_igdb_id=999,
            proposed_platforms=[9],
            proposal_status="pending",
        )
    )
    db_session.commit()

    client.post(
        "/tools/psn-review/NPWR0TYPE_00/confirm",
        data={"platforms": ["PS3"], "custom_title": "Metal Gear Solid 4: Guns of the Patriots"},
        headers={"HX-Request": "true"},
    )

    games = {g.title for g in db_session.query(models.Game).all()}
    assert "Metal Gear Solid 4: Guns of the Patriots" in games
    assert "Metal Gear Solid 4 Database" not in games, "the typed name must win"
    assert "METAL GEAR SOLID 4" not in games

    game = db_session.query(models.Game).filter_by(title="Metal Gear Solid 4: Guns of the Patriots").one()
    assert game.igdb_id is None, "a typed name overrules the match, so its id must not ride along"


def test_leaving_the_prefilled_name_alone_still_takes_the_igdb_id(client, db_session):
    """The field is prefilled with what would be written anyway, so not touching
    it has to behave exactly like accepting the suggestion — id included."""
    _seed_platforms(db_session)
    token = _signup_and_login(client)
    user = db_session.query(models.User).filter_by(api_token=token).first()
    db_session.add(
        models.PsnReviewCandidate(
            user_id=user.id,
            external_id="NPWR0KEEP_00",
            title="GTA IV",
            kind="title_fix",
            status="pending",
            raw_data={
                "npCommunicationId": "NPWR0KEEP_00",
                "name": "GTA IV",
                "displayName": "GTA IV",
                "platform": "PS3",
                "normalizedName": "gta4",
            },
            proposed_title="Grand Theft Auto IV",
            proposed_igdb_id=731,
            proposed_platforms=[9],
            proposal_status="pending",
        )
    )
    db_session.commit()

    client.post(
        "/tools/psn-review/NPWR0KEEP_00/confirm",
        data={"platforms": ["PS3"], "custom_title": "Grand Theft Auto IV"},
        headers={"HX-Request": "true"},
    )
    game = db_session.query(models.Game).filter_by(title="Grand Theft Auto IV").one()
    assert game.igdb_id == 731


def test_a_numeral_appended_after_our_title_is_a_different_installment():
    """ "Stealth Inc." must not become "Stealth Inc 2: A Game of Clones". IGDB
    ranks the sequel as a main game and the correct answer as a port, so
    game_type alone picks the wrong one — position of the numeral is what
    separates them.

    A franchise prefix puts its numeral BEFORE our words and is the same game:
    "Skyrim" -> "The Elder Scrolls V: Skyrim" has to survive."""
    assert not psn._is_same_game("Stealth Inc.", "Stealth Inc 2: A Game of Clones")
    assert not psn._is_same_game("Sly", "Sly 2: Band of Thieves")
    # ...but the same numeral repeated is the same game, spelled out further.
    assert psn._is_same_game("Sly 2", "Sly 2: Band of Thieves")
    assert psn._is_same_game("Skyrim", "The Elder Scrolls V: Skyrim")
    assert psn._is_same_game("Modern Warfare 2", "Call of Duty: Modern Warfare 2")
    assert psn._is_same_game("METAL GEAR SOLID 4", "Metal Gear Solid 4: Guns of the Patriots")


def test_game_type_beats_word_counting():
    """IGDB classifies its own entries, which is authoritative where guessing
    from the title was not. "Metal Gear Solid 4 Database" (dlc) added FEWER
    words than "…: Guns of the Patriots" and so won on word count alone."""
    hits = [
        {"id": 1, "name": "Metal Gear Solid 4 Database", "platform_ids": [9], "game_type": 1},
        {"id": 2, "name": "Metal Gear Solid 4: Guns of the Patriots", "platform_ids": [9], "game_type": 0},
    ]
    got = psn.build_proposal("METAL GEAR SOLID 4", ["PS3"], [9], lambda t, p: hits)
    assert got["proposed_title"] == "Metal Gear Solid 4: Guns of the Patriots"
    assert got["proposed_igdb_id"] == 2

    # A bundle is never a better name for one trophy set — this is the row that
    # is a MEMBER of the collection, not the collection.
    only_bundle = [{"id": 3, "name": "Devil May Cry HD Collection", "platform_ids": [9], "game_type": 3}]
    assert psn.build_proposal("Devil May Cry HD", ["PS3"], [9], lambda t, p: only_bundle) is None

    # RANKING, not rejection: neither of these is filtered out, so the only
    # thing separating them is that one is a main game and the other an
    # expanded edition. On word count alone "Ultimate" (1 added word) beats
    # "Fate of Two Worlds" (4) and the wrong release wins.
    mvc = [
        {"id": 4, "name": "Ultimate Marvel vs. Capcom 3", "platform_ids": [9], "game_type": 10},
        {"id": 5, "name": "Marvel vs. Capcom 3: Fate of Two Worlds", "platform_ids": [9], "game_type": 0},
    ]
    got = psn.build_proposal("MARVEL VS. CAPCOM 3", ["PS3"], [9], lambda t, p: mvc)
    assert got["proposed_title"] == "Marvel vs. Capcom 3: Fate of Two Worlds"


def test_edit_modal_renames_and_confirm_uses_it(client, db_session):
    """Editing is a modal like every other review page, not an inline field.
    The name saved there is what the entry gets created under."""
    _seed_platforms(db_session)
    token = _signup_and_login(client)
    user = db_session.query(models.User).filter_by(api_token=token).first()
    db_session.add(
        models.PsnReviewCandidate(
            user_id=user.id,
            external_id="NPWR0EDIT_00",
            title="METAL GEAR SOLID 4",
            kind="title_fix",
            status="pending",
            raw_data={
                "npCommunicationId": "NPWR0EDIT_00",
                "name": "METAL GEAR SOLID 4",
                "displayName": "METAL GEAR SOLID 4",
                "platform": "PS3",
                "normalizedName": "metalgearsolid4",
            },
            proposed_title="Metal Gear Solid 4 Database",
            proposed_igdb_id=999,
            proposed_platforms=[9],
            proposal_status="pending",
        )
    )
    db_session.commit()

    assert client.get("/tools/psn-review/NPWR0EDIT_00/edit", headers={"HX-Request": "true"}).status_code == 200

    client.post(
        "/tools/psn-review/NPWR0EDIT_00/edit", data={"title": "Metal Gear Solid 4: Guns of the Patriots"}, headers={"HX-Request": "true"}
    )
    cand = db_session.query(models.PsnReviewCandidate).filter_by(external_id="NPWR0EDIT_00").one()
    assert cand.proposed_title == "Metal Gear Solid 4: Guns of the Patriots"
    assert cand.proposed_igdb_id is None, "overruling the match drops its id"

    client.post("/tools/psn-review/NPWR0EDIT_00/confirm", data={"platforms": ["PS3"]}, headers={"HX-Request": "true"})
    games = {g.title for g in db_session.query(models.Game).all()}
    assert "Metal Gear Solid 4: Guns of the Patriots" in games
    assert "Metal Gear Solid 4 Database" not in games


def test_a_matched_row_attaches_its_id_without_renaming(client, db_session):
    """An exact name match is identified, not unidentified. Nothing to approve,
    but the id still lands — that id is the whole point of the lookup."""
    _seed_platforms(db_session)
    token = _signup_and_login(client)
    user = db_session.query(models.User).filter_by(api_token=token).first()
    db_session.add(
        models.PsnReviewCandidate(
            user_id=user.id,
            external_id="NPWR0EXACT_00",
            title="3D DOT GAME HEROES",
            kind="title_fix",
            status="pending",
            raw_data={
                "npCommunicationId": "NPWR0EXACT_00",
                "name": "3D DOT GAME HEROES",
                "displayName": "3D DOT GAME HEROES",
                "platform": "PS3",
                "normalizedName": "3ddotgameheroes",
            },
            proposed_title=None,
            proposed_igdb_id=7265,
            proposed_platforms=[9],
            proposal_status="matched",
        )
    )
    db_session.commit()

    client.post("/tools/psn-review/NPWR0EXACT_00/confirm", data={"platforms": ["PS3"]}, headers={"HX-Request": "true"})
    game = db_session.query(models.Game).filter_by(title="3D DOT GAME HEROES").one()
    assert game.igdb_id == 7265, "a matched row must still attach its id"


def test_picking_an_igdb_result_in_the_modal_corrects_the_match(client, db_session):
    """The user is already making the judgement call while editing, so let them
    fix the MATCH there rather than just the text and have to look it up again
    later. A chosen id wins outright over whatever the automatic lookup found."""
    _seed_platforms(db_session)
    token = _signup_and_login(client)
    user = db_session.query(models.User).filter_by(api_token=token).first()
    db_session.add(
        models.PsnReviewCandidate(
            user_id=user.id,
            external_id="NPWR0PICK_00",
            title="God of War",
            kind="title_fix",
            status="pending",
            raw_data={
                "npCommunicationId": "NPWR0PICK_00",
                "name": "God of War",
                "displayName": "God of War",
                "platform": "PS3",
                "normalizedName": "godofwar",
            },
            proposed_title="God of War: Ascension",
            proposed_igdb_id=1291,
            proposed_platforms=[9],
            proposal_status="pending",
        )
    )
    db_session.commit()

    # The automatic match was the wrong game; pick the right one.
    client.post("/tools/psn-review/NPWR0PICK_00/edit", data={"title": "God of War", "igdb_id": "6036"}, headers={"HX-Request": "true"})

    cand = db_session.query(models.PsnReviewCandidate).filter_by(external_id="NPWR0PICK_00").one()
    assert cand.proposed_igdb_id == 6036, "a chosen id overrules the automatic match"
    assert cand.proposed_title is None, "the name is unchanged from Sony's, so nothing to rename"

    client.post("/tools/psn-review/NPWR0PICK_00/confirm", data={"platforms": ["PS3"]}, headers={"HX-Request": "true"})
    game = db_session.query(models.Game).filter_by(title="God of War").one()
    assert game.igdb_id == 6036, "the corrected id has to reach the library entry"


def test_media_apps_are_flagged_for_review_not_dropped(db_session):
    """A demo is never a completion, so filtering it silently is safe. "Do you
    want Netflix in your library" is a preference and not ours to decide — and a
    hardcoded list can never be complete, so silently dropping whatever it
    happens to match is the one mistake nobody can notice afterwards."""
    _seed_platforms(db_session)
    user = _user(db_session, "media")
    db_session.commit()

    merged = [
        {"name": "Amazon Prime Video", "titleId": "CUSA00130_00", "platform": "PS4", "sources": ["purchased"]},
        {"name": "Bloodborne", "titleId": "CUSA00900_00", "platform": "PS4", "sources": ["purchased"]},
    ]
    psn.import_merged(db_session, user, merged)
    db_session.commit()

    flagged = db_session.query(models.PsnReviewCandidate).filter_by(external_id="CUSA00130_00").first()
    assert flagged is not None, "a media app must be asked about, not silently dropped"
    assert flagged.kind == "media_app"
    titles_in_lib = {g.title for g in db_session.query(models.Game).all()}
    assert "Amazon Prime Video" not in titles_in_lib
    assert "Bloodborne" in titles_in_lib


def test_media_app_matching_never_eats_a_real_game():
    """Substring matching would take "Zen Pinball 2" (pi-NBA-ll) and "Shadow
    Complex" (com-PLEX). Whole-title comparison, spaceless because
    "PlayStation(TM)Vue" loses its glyph and becomes one word."""
    for name in ("Amazon Prime Video", "Netflix", "HBO GO", "PlayStation™Vue", "Twitch"):
        assert psn.is_media_app({"name": name}), name
    for name in ("Zen Pinball 2", "Shadow Complex Remastered", "NBA Playgrounds", "MARVEL Pinball", "Bloodborne™"):
        assert not psn.is_media_app({"name": name}), name


def test_the_platform_filter_works_on_every_review_tab(client, db_session):
    """It only ever filtered cross-play, so "review my PS5 games" was impossible
    on played-only and decided (#227). Played-only goes by where a game was
    played, every play record counted; decided by what was chosen, or for a
    dismissal the row's own platforms. Each tab offers its own rows' platforms,
    and one that isn't among them filters nothing."""
    _seed_platforms(db_session)
    token = _signup_and_login(client)
    user = db_session.query(models.User).filter_by(api_token=token).first()
    played = [
        ("PPSA90001_00", "Native Five", "ps5_native_game", None),
        ("CUSA90001_00", "Old Four", "ps4_game", None),
        ("CUSA90002_00", "Played Both", "ps5_native_game", ["ps4_game", "ps5_native_game"]),
    ]
    _seed_review(
        db_session,
        user,
        [
            {
                "titleId": tid,
                "name": name,
                "displayName": name,
                "category": cat,
                "playDuration": "PT3H",
                "sources": ["played"],
                **({"playCategories": cats} if cats else {}),
            }
            for tid, name, cat, cats in played
        ],
        kind="played_only",
    )
    for ext, title, status, chosen, plat in (
        ("NPWR90005_00", "Kept Five", "confirmed", ["PS5"], "PS4,PS5"),
        ("NPWR90004_00", "Dropped Four", "dismissed", [], "PS4"),
    ):
        db_session.add(
            models.PsnReviewCandidate(
                user_id=user.id,
                external_id=ext,
                title=title,
                kind="cross_play",
                status=status,
                chosen_platforms=chosen,
                raw_data={"npCommunicationId": ext, "name": title, "displayName": title, "platform": plat},
            )
        )
    db_session.commit()

    hx = {"HX-Request": "true"}
    five = client.get("/tools/psn-review?kind=played_only&view=list&platform=PS5", headers=hx).text
    assert "Native Five" in five and "Played Both" in five
    assert "Old Four" not in five
    assert '<option value="PS4"' in five, "played-only offers its own rows' platforms"

    five = client.get("/tools/psn-review?kind=decided&platform=PS5", headers=hx).text
    assert "Kept Five" in five and "Dropped Four" not in five
    # The set offered PS4 too, but only PS5 was chosen.
    four = client.get("/tools/psn-review?kind=decided&platform=PS4", headers=hx).text
    assert "Dropped Four" in four and "Kept Five" not in four

    stale = client.get("/tools/psn-review?kind=decided&platform=PS3", headers=hx).text
    assert "Kept Five" in stale and "Dropped Four" in stale, "a platform the tab doesn't offer filtered it"


def test_a_decided_row_can_be_reopened(client, db_session):
    """This queue used to drop decided rows entirely, so a mis-click was
    unrecoverable from the UI — import review keeps a Confirmed tab and
    played-only leaves them inline. Reopening restores the row only; entries a
    confirm created are left alone, since silently deleting library rows from an
    undo is a bigger surprise than leaving them."""
    _seed_platforms(db_session)
    token = _signup_and_login(client)
    user = db_session.query(models.User).filter_by(api_token=token).first()
    db_session.add(
        models.PsnReviewCandidate(
            user_id=user.id,
            external_id="NPWR0UNDO_00",
            title="Some Game",
            kind="title_fix",
            status="dismissed",
            chosen_platforms=[],
            raw_data={
                "npCommunicationId": "NPWR0UNDO_00",
                "name": "Some Game",
                "displayName": "Some Game",
                "platform": "PS3",
                "normalizedName": "somegame",
            },
        )
    )
    db_session.commit()

    assert [r["key"] for r in psn.decided_rows(db_session, user.id)] == ["NPWR0UNDO_00"]
    assert psn.import_review_rows(db_session, user.id) == []

    r = client.post("/tools/psn-review/NPWR0UNDO_00/reopen", headers={"HX-Request": "true"})
    assert r.status_code == 200

    cand = db_session.query(models.PsnReviewCandidate).filter_by(external_id="NPWR0UNDO_00").one()
    assert cand.status == "pending"
    assert psn.decided_rows(db_session, user.id) == []
    assert [row["key"] for row in psn.import_review_rows(db_session, user.id)] == ["NPWR0UNDO_00"]


def test_a_ps4_purchase_never_merges_into_a_ps3_trophy_set():
    """_platforms_compatible recognised only PS4 and PS5, so PS3 and Vita
    returned None and "no opinion" was read as compatible. A PS4 purchase then
    merged into a PS3 trophy set on name alone.

    Against the real library that mislabelled all 11 PS3/Vita entries,
    overwrote titles ("Gravity Rush Remastered" became "GRAVITY RUSH"), and
    suppressed the cross-play question entirely: Sound Shapes' PS3 set merged
    into its PS4 purchase, so the row looked single-platform and nothing asked.
    """
    purchased = [{"titleId": "CUSA04313_00", "name": "Dead Rising 2", "platform": "PS4"}]
    trophies = [{"npCommunicationId": "NPWR00699_00", "trophyTitleName": "Dead Rising 2", "trophyTitlePlatform": "PS3"}]
    merged = psn.merge_library(purchased, trophies, [])["merged"]

    assert len(merged) == 2, "a PS4 purchase and a PS3 trophy set are two releases"
    by_platform = {m["platform"]: m for m in merged}
    assert set(by_platform) == {"PS4", "PS3"}
    assert by_platform["PS4"]["titleId"] == "CUSA04313_00"
    assert by_platform["PS3"]["npCommunicationId"] == "NPWR00699_00"


def test_a_genuine_cross_buy_set_still_merges():
    """The guard is OVERLAP, not equality — a trophy set covering PS3, Vita and
    PS4 shares a platform with the PS4 purchase and is genuinely one item."""
    purchased = [{"titleId": "CUSA00001_00", "name": "Cross Buy Game", "platform": "PS4"}]
    trophies = [{"npCommunicationId": "NPWR00001_00", "trophyTitleName": "Cross Buy Game", "trophyTitlePlatform": "PS3,PSVITA,PS4"}]
    merged = psn.merge_library(purchased, trophies, [])["merged"]
    assert len(merged) == 1, "one purchase covering several platforms is one item"
    assert set(merged[0]["sources"]) == {"purchased", "titles"}


def test_unknown_platform_still_merges():
    """A played row carries a category, not a platform. Unknown on either side
    has to keep meaning "no opinion" or those stop merging entirely."""
    purchased = [{"titleId": "CUSA00002_00", "name": "Some Game", "platform": "PS4"}]
    played = [{"titleId": "CUSA00002_00", "name": "Some Game", "category": "ps4_game", "playDuration": "PT1H"}]
    merged = psn.merge_library(purchased, [], played)["merged"]
    assert len(merged) == 1


def test_a_completed_trophy_set_is_never_absorbed_by_a_play_record():
    """Limbo: a 100% Vita trophy set and a PS4 play session with no trophies.
    They used to merge into one row wearing the Vita label and the PS4 id,
    which is two different things pretending to be one. The trophy set — the
    thing carrying the achievement — has to survive on its own."""
    trophies = [
        {
            "npCommunicationId": "NPWR04612_00",
            "trophyTitleName": "Limbo",
            "trophyTitlePlatform": "PSVITA",
            "progress": 100,
            "earnedTrophies": {"bronze": 9, "silver": 3, "gold": 1, "platinum": 0},
        }
    ]
    played = [{"titleId": "CUSA01664_00", "name": "LIMBO", "category": "ps4_game", "playDuration": "PT2H"}]
    merged = psn.merge_library([], trophies, played)["merged"]

    vita = [m for m in merged if m.get("npCommunicationId") == "NPWR04612_00"]
    assert len(vita) == 1, "the completed trophy set must remain its own row"
    assert vita[0]["trophyProgress"] == 100
    assert vita[0]["platform"] == "PSVITA"
    assert psn.is_played_only(vita[0]) is False, "it has a trophy set, so it is not played-only"


def _linkable(db, user, ext, title, platform="PS4"):
    g = models.Game(title=title, display_name=title)
    db.add(g)
    db.flush()
    rel = models.GameRelease(
        game_id=g.id,
        source="psn",
        external_id=ext,
        platform=platform,
        platform_id=models.resolve_platform_id(db, platform),
        raw_data={"platform": platform},
    )
    db.add(rel)
    db.flush()
    db.add(models.UserLibraryEntry(user_id=user.id, release_id=rel.id, import_source="psn_import"))
    db.flush()
    return g


def test_phase2_attaches_a_confident_match_and_queues_an_ambiguous_one(db_session):
    """Store-backed entries import directly, so their name is fine and there is
    nothing to rename — but without an id there is no metadata (#161) and the
    match veto stays inert.

    An exact name match attaches silently. Anything else is a judgement call, so
    it goes to the queue rather than guessing: a wrong id attaches wrong
    metadata, which is quiet and only visible if you go looking."""
    _seed_platforms(db_session)
    user = _prop_user(db_session, "link")
    # _seed_platforms already made PS4 — give it the real IGDB id (48).
    db_session.query(models.Platform).filter_by(name="PS4").update({"igdb_id": 48})
    db_session.flush()
    sure = _linkable(db_session, user, "CUSA00001_00", "Bloodborne")
    unsure = _linkable(db_session, user, "CUSA00002_00", "Some Ambiguous Game")
    db_session.commit()

    def fake_search(term, ids):
        if term == "Bloodborne":
            return [{"id": 7, "name": "Bloodborne", "platform_ids": ids, "game_type": 0}]
        return [
            {"id": 11, "name": "Some Ambiguous Game: Director's Cut", "platform_ids": ids, "game_type": 0},
            {"id": 12, "name": "Some Ambiguous Game Remake", "platform_ids": ids, "game_type": 0},
        ]

    import backend.psn as psn_mod

    orig = psn_mod._igdb_search_adapter
    psn_mod._igdb_search_adapter = lambda *a, **k: fake_search
    try:
        out = psn_mod.link_igdb_ids(db_session, user)
    finally:
        psn_mod._igdb_search_adapter = orig

    assert out["linked"] == 1 and out["queued"] == 1, out
    db_session.refresh(sure)
    assert sure.igdb_id == 7, "an exact match attaches without asking"
    db_session.refresh(unsure)
    assert unsure.igdb_id is None, "an ambiguous one must not guess"

    cand = db_session.query(models.PsnReviewCandidate).filter_by(external_id="CUSA00002_00").one()
    assert cand.kind == "igdb_link"
    assert cand.proposed_igdb_id == 11


def test_confirming_an_igdb_link_row_attaches_rather_than_creating(db_session):
    """These entries are ALREADY in the library. Confirming attaches the id to
    the existing entry — creating would duplicate it."""
    _seed_platforms(db_session)
    user = _prop_user(db_session, "attach")
    # _seed_platforms already made PS4 — give it the real IGDB id (48).
    db_session.query(models.Platform).filter_by(name="PS4").update({"igdb_id": 48})
    db_session.flush()
    game = _linkable(db_session, user, "CUSA00003_00", "Some Game")
    db_session.add(
        models.PsnReviewCandidate(
            user_id=user.id,
            external_id="CUSA00003_00",
            title="Some Game",
            kind="igdb_link",
            status="pending",
            proposed_igdb_id=42,
            proposed_platforms=[48],
            proposal_status="pending",
            raw_data={"platform": "PS4"},
        )
    )
    db_session.commit()
    before = db_session.query(models.GameRelease).filter_by(source="psn").count()

    psn.confirm_entry_decision(db_session, user, "CUSA00003_00", [])
    db_session.refresh(game)

    assert game.igdb_id == 42
    assert db_session.query(models.GameRelease).filter_by(source="psn").count() == before, "must not create a release"
    cand = db_session.query(models.PsnReviewCandidate).filter_by(external_id="CUSA00003_00").one()
    assert cand.status == "confirmed"


def test_store_retitle_defers_to_an_igdb_id():
    """Sony repurposes store listings: the base Ghost of Tsushima SKU now serves
    a page titled "Ghost of Tsushima: Legends", a separate standalone product.
    An id means something already verified the name against the platform, so the
    store must not overwrite it."""
    src = open("backend/psn_store.py").read()
    block = src[src.index("def _apply_title(") : src.index("def apply_metadata(")]
    assert "if game.igdb_id:" in block, "the retitle must defer when an id exists"
    assert "return False" in block[block.index("if game.igdb_id:") :][:80]


def test_a_review_row_renders_its_new_shape(client, db_session):
    """The row said the same thing three times — a "Needs you: …" verdict, a
    generic reason line, and a rename badge — while showing raw minutes and a
    redundant "100% 30/30" (#180).

    Now: each name carries its source, so the strikethrough explains itself; one
    short badge says why the row is here; playtime goes through the same filter
    as the Steam library; trophies get a glyph, a count and a bar.

    Rendered for real, because none of that is reachable from unit tests — a
    missing filter or a bad include only fails at request time."""
    token = _signup_and_login(client)
    user = db_session.query(models.User).filter_by(api_token=token).first()
    user.psn_npsso = "n" * 64
    db_session.add(models.Platform(name="PS4", display_name="PlayStation 4"))
    cand = _cand(db_session, user, "CUSA0RENDER_00", "Atelier Totori The Adventurer of Arland", platform="PS4")
    cand.raw_data = {
        "platform": "PS4",
        "trophyProgress": 62,
        "playByCategory": {"ps4_game": 690},
        "trophies": {"bronze": 30, "silver": 8},
        "earnedTrophies": {"bronze": 20, "silver": 4},
    }
    cand.proposed_title = "Atelier Totori Plus: The Adventurer of Arland"
    cand.proposed_igdb_id = 999
    cand.proposal_status = "pending"
    db_session.commit()

    # A row IGDB vouched for WITHOUT needing a rename. Before, it rendered
    # identically to one IGDB could not identify at all — nothing on the row
    # said a match had been found.
    matched = _cand(db_session, user, "CUSA0MATCH_00", "Assassin's Creed II", platform="PS4")
    matched.raw_data = {"platform": "PS4", "trophies": {"bronze": 51}, "earnedTrophies": {"bronze": 51}}
    matched.proposed_igdb_id = 4321
    matched.proposal_status = "matched"
    db_session.commit()

    body = client.get("/tools/psn-review", headers={"HX-Request": "true"}).text

    assert "Matched to IGDB 4321" in body, "a match with nothing to rename must still say so"
    assert "Atelier Totori Plus: The Adventurer of Arland" in body
    assert "IGDB" in body and "PlayStation" in body, "each name says where it came from"
    assert "Edit to correct the match" not in body, "no reasoning line — it was true of every row"
    assert "tag-platform-playstation" in body and "tag-igdb" in body, "sources are coloured chips"
    assert "Name corrected" not in body, "reason badges are gone — the strikethrough says it"
    assert "11.5 hours" in body, "playtime uses the shared filter, beside the title where width is free"
    assert "690m" not in body
    assert "24/38" in body and "cgt-trophy-bar" in body


def test_the_card_geometry_agrees_between_the_server_and_the_script():
    """The stack is painted twice: the server renders the first frame so it is
    right before any script runs, and cgtCardPlace moves it afterwards. They
    have to produce the same numbers or the stack jumps the moment a server
    render lands on top of a client one -- which is exactly what a PSN refill
    does, silently, every few clicks.

    Shared by all three stacks since #195, so drift here would move import
    review and match review too.
    """
    js = open("frontend/static/js/app.js").read()
    tpl = open("frontend/templates/partials/_psn_review_cards.html").read()

    place = js[js.index("window.cgtCardPlace = function") :][:700]

    # Ahead: parked just off the edge, unscaled, above.
    assert "ahead ? 60 :" in place, "parked distance"
    assert "60 if off > 0" in tpl, "parked distance (server)"

    # Behind: 18px for the first card out, 10 more for each one after it.
    assert "-(18 + (mag - 1) * 10)" in place, "done-pile step"
    assert "-(18 + (mag - 1) * 10)" in tpl, "done-pile step (server)"

    # The same token scale and dim.
    for expr in ("1 - mag * 0.012", "1 - mag * 0.06"):
        assert expr in place, f"{expr} missing from the script"
    assert "1 - mag * 0.012" in tpl and "1 - mag * 0.06" in tpl, "scale/dim (server)"

    # Coming is above here is above done, so the order never inverts mid-move.
    assert "el.style.zIndex = 100 + off" in place
    assert "z-index: {{ 100 + off }}" in tpl

    # A card with no data-pos is skipped rather than read as row 0 -- that
    # default marked a whole queue active at once and piled twenty box-shadows
    # into a black halo around the stage.
    assert "el.dataset.pos === undefined) continue" in place.replace("\n", " ") or "dataset.pos === undefined" in js


def test_the_other_stacks_use_the_shared_placer():
    """Import review showed one card and hid the rest -- no pile at all. Match
    review had five hand-written classes fanning cards either side, which put
    the card at +1 UNDER the active one and then required it to become the card
    ON TOP of it. Both now deal from the shared implementation (#195)."""
    js = open("frontend/static/js/app.js").read()
    assert "window.cgtPlaceCards" in js, "the shared placer must live in app.js"

    for page in ("import_review.html", "match_review.html"):
        html = open(f"frontend/templates/{page}").read()
        assert "cgtPlaceCards(" in html, f"{page} still has its own stack"
        assert "dataset.pos" in html, f"{page} must number its cards"

    # The fan classes are gone from the stylesheet, not just unused.
    css = open("frontend/static/css/theme.css").read()
    for dead in (".cgt-match-card--far-prev {", ".cgt-match-card--far-next {", ".cgt-match-card--prev {", ".cgt-match-card--next {"):
        assert dead not in css, f"{dead} survived"

    # And the movement is declared for EVERY card, not only import-sized ones --
    # match review's are 560px and were left out of it. Checked by looking at
    # which selector actually owns the transition.
    moving = css.rindex("transform 260ms cubic-bezier(0.22, 0.61, 0.36, 1)")
    # The selector is the last line before the "transition:" line above it.
    head = [ln.strip() for ln in css[:moving].split("\n") if ln.strip()][-2]
    assert head == ".cgt-match-card {", f"the transition belongs to {head!r}, not to every card"


# ─── One row per game (#212) ────────────────────────────────────────────────


def _record(db, user, ext, title, *, platform, norm, npwr=None, igdb=None, proposed=None, sources=("purchased",)):
    """A PSN review record the way the crawl writes one: a store SKU, or a
    trophy set (npwr) that may also be a SKU."""
    c = models.PsnReviewCandidate(
        user_id=user.id,
        external_id=ext,
        title=title,
        kind="title_fix",
        status="pending",
        proposed_title=proposed,
        proposed_igdb_id=igdb,
        proposal_status="pending" if proposed else ("matched" if igdb else None),
        raw_data={
            "name": title,
            "displayName": title,
            "platform": platform,
            "normalizedName": norm,
            "titleId": ext if not ext.startswith("NPWR") else None,
            "npCommunicationId": npwr,
            "sources": list(sources),
            "trophies": {"bronze": 40, "silver": 8, "gold": 2, "platinum": 1} if npwr else {},
            "earnedTrophies": {"bronze": 40, "silver": 8, "gold": 2, "platinum": 1} if npwr else {},
            "trophyProgress": 100 if npwr else 0,
        },
    )
    db.add(c)
    return c


def test_one_trophy_set_under_two_skus_is_one_row_and_one_entry(client, db_session):
    """Nioh, from the real queue on 2026-09-12: NPWR10261_00 under CUSA05892
    (the bought copy) and CUSA07113 (the PS+ edition), both PS4, both 47/86.
    Two rows, "set 1 of 2" / "set 2 of 2", two Confirms — for one trophy set.

    One row. Confirming PS4 creates one entry from the SKU with play evidence;
    the other SKU is consumed by the same click rather than asked again."""
    _seed_platforms(db_session)
    token = _signup_and_login(client)
    user = db_session.query(models.User).filter_by(api_token=token).first()
    _record(
        db_session, user, "CUSA05892_00", "Nioh", platform="PS4", norm="nioh", npwr="NPWR10261_00", igdb=12571, sources=("played", "titles")
    )
    _record(
        db_session,
        user,
        "CUSA07113_00",
        "Nioh",
        platform="PS4",
        norm="nioh",
        npwr="NPWR10261_00",
        igdb=12571,
        sources=("purchased", "titles"),
    )
    db_session.commit()

    rows = psn.import_review_rows(db_session, user.id)
    assert len(rows) == 1, "one trophy set is one game is one row"
    row = rows[0]
    assert sorted(row["members"]) == ["CUSA05892_00", "CUSA07113_00"]
    assert [o["platform"] for o in row["options"]] == ["PS4"], "two SKUs of one set do not make two platforms"
    assert row["options"][0]["owner"] == "CUSA05892_00", "the SKU with play evidence owns the platform"
    assert len(row["sets"]) == 1 and row["sets"][0]["platforms"] == ["PS4"], "one trophy line, not two"

    r = client.post(f"/tools/psn-review/{row['key']}/confirm", data={"platforms": ["PS4"]}, headers={"HX-Request": "true"})
    assert r.status_code == 200

    entries = db_session.query(models.UserLibraryEntry).filter_by(user_id=user.id).all()
    assert len(entries) == 1, "one entry, not one per SKU"
    assert entries[0].release.external_id == "CUSA05892_00", "created from the owning record"
    decided = {c.external_id: (c.status, c.chosen_platforms) for c in db_session.query(models.PsnReviewCandidate).all()}
    assert decided["CUSA05892_00"] == ("confirmed", ["PS4"])
    assert decided["CUSA07113_00"][0] == "dismissed", "the other SKU is consumed, not left pending"
    assert psn.review_pending_count(db_session, user.id) == 0


def test_two_platform_skus_are_one_row_with_an_entry_per_platform(client, db_session):
    """Balatro: a PS4 SKU and a PS5 SKU, no trophy set, same IGDB game. Was two
    rows each asking about one platform. One row, PS4 and/or PS5, and each
    ticked platform's entry is created from ITS SKU -- so the PS5 entry carries
    the PPSA id and the PS4 entry the CUSA id."""
    _seed_platforms(db_session)
    token = _signup_and_login(client)
    user = db_session.query(models.User).filter_by(api_token=token).first()
    _record(db_session, user, "CUSA47498_00", "Balatro", platform="PS4", norm="balatro", igdb=250616)
    _record(db_session, user, "PPSA21401_00", "Balatro", platform="PS5", norm="balatro", igdb=250616)
    db_session.commit()

    rows = psn.import_review_rows(db_session, user.id)
    assert len(rows) == 1
    row = rows[0]
    opts = {o["platform"]: o for o in row["options"]}
    assert set(opts) == {"PS4", "PS5"}
    assert opts["PS4"]["owner"] == "CUSA47498_00" and opts["PS5"]["owner"] == "PPSA21401_00"
    # One line per platform, dashes included, so the progress column matches
    # the stacked checkboxes line for line.
    assert [(s["platforms"], s["defined"]) for s in row["sets"]] == [(["PS4"], 0), (["PS5"], 0)]

    r = client.post(f"/tools/psn-review/{row['key']}/confirm", data={"platforms": ["PS4", "PS5"]}, headers={"HX-Request": "true"})
    assert r.status_code == 200

    entries = db_session.query(models.UserLibraryEntry).filter_by(user_id=user.id).all()
    by_platform = {e.release.platform: e.release.external_id for e in entries}
    assert by_platform == {"PlayStation 4": "CUSA47498_00", "PlayStation 5": "PPSA21401_00"}, "each entry from its own SKU"


def test_a_different_trophy_set_on_another_platform_is_its_own_row(db_session, client):
    """Nioh 2 (NPWR18604_00, PS4, IGDB 103330) and Nioh 2 Remastered (NPWR21360_00,
    PS5, IGDB 143350). IGDB says they are different games, and they are two
    platinums wanting two entries -- so two rows is right. The point of keying
    on IGDB is that it settles this rather than the name."""
    _seed_platforms(db_session)
    token = _signup_and_login(client)
    user = db_session.query(models.User).filter_by(api_token=token).first()
    _record(
        db_session,
        user,
        "CUSA16063_00",
        "Nioh 2",
        platform="PS4",
        norm="nioh2",
        npwr="NPWR18604_00",
        igdb=103330,
        sources=("played", "titles"),
    )
    _record(
        db_session,
        user,
        "CUSA15532_00",
        "Nioh 2",
        platform="PS4",
        norm="nioh2",
        npwr="NPWR18604_00",
        igdb=103330,
        sources=("purchased", "titles"),
    )
    _record(
        db_session,
        user,
        "PPSA02489_00",
        "Nioh 2",
        platform="PS5",
        norm="nioh2",
        npwr="NPWR21360_00",
        igdb=143350,
        proposed="Nioh 2 Remastered: The Complete Edition",
        sources=("played", "purchased", "titles"),
    )
    db_session.commit()

    rows = {(r["proposed_title"] or r["name"]): r for r in psn.import_review_rows(db_session, user.id)}
    assert set(rows) == {"Nioh 2", "Nioh 2 Remastered: The Complete Edition"}, "two games, two rows -- not three"
    assert sorted(rows["Nioh 2"]["members"]) == ["CUSA15532_00", "CUSA16063_00"]
    assert rows["Nioh 2 Remastered: The Complete Edition"]["members"] == ["PPSA02489_00"]
    assert psn.review_pending_count(db_session, user.id) == 2, "the badge counts decisions, not records"


def test_a_game_whose_primary_id_changed_is_the_same_row(client, db_session):
    """external_id_for prefers titleId. With the PS+ sub lapsed, a played game
    came back from Sony as a trophy set only -- no entitlement, no titleId --
    and was keyed NPWR. The next crawl with the sub back had the entitlement,
    keyed the same game CUSA, looked it up under CUSA, found nothing, and made
    a sibling. Same game, same trophy set, two rows (#212).

    The upsert now looks under every id the item carries before deciding it is
    new, and re-keys the row to the current primary."""
    _seed_platforms(db_session)
    token = _signup_and_login(client)
    user = db_session.query(models.User).filter_by(api_token=token).first()
    # August: trophy set only.
    psn._upsert_review_candidate(
        db_session,
        user,
        {"npCommunicationId": "NPWR10261_00", "name": "Nioh", "platform": "PS4", "normalizedName": "nioh", "sources": ["titles"]},
        "title_fix",
    )
    db_session.commit()
    assert [c.external_id for c in db_session.query(models.PsnReviewCandidate).all()] == ["NPWR10261_00"]

    # Today: the entitlement is back, so the same game has a titleId.
    psn._upsert_review_candidate(
        db_session,
        user,
        {
            "titleId": "CUSA05892_00",
            "npCommunicationId": "NPWR10261_00",
            "name": "Nioh",
            "platform": "PS4",
            "normalizedName": "nioh",
            "sources": ["played", "purchased", "titles"],
        },
        "title_fix",
    )
    db_session.commit()

    rows = db_session.query(models.PsnReviewCandidate).all()
    assert len(rows) == 1, "one game, one row -- not a sibling under the new id"
    assert rows[0].external_id == "CUSA05892_00", "re-keyed to the current primary"
    assert rows[0].raw_data["aliasIds"] == ["NPWR10261_00"], "and still findable under the old one"


def test_a_second_sku_for_the_same_set_joins_the_row(client, db_session):
    """Nioh on PS4: the bought copy (CUSA05892) and the PS+ edition (CUSA07113)
    both point at NPWR10261_00. Two SKUs, one trophy set, one platform -- one
    row. The second SKU joins the first rather than replacing it: the existing
    key stays, since that is the record the entry is created from, and the
    sources are the union so play evidence on either counts."""
    _seed_platforms(db_session)
    token = _signup_and_login(client)
    user = db_session.query(models.User).filter_by(api_token=token).first()
    base = {"npCommunicationId": "NPWR10261_00", "name": "Nioh", "platform": "PS4", "normalizedName": "nioh"}
    psn._upsert_review_candidate(db_session, user, {**base, "titleId": "CUSA05892_00", "sources": ["played", "titles"]}, "title_fix")
    db_session.commit()
    psn._upsert_review_candidate(db_session, user, {**base, "titleId": "CUSA07113_00", "sources": ["purchased", "titles"]}, "title_fix")
    db_session.commit()

    rows = db_session.query(models.PsnReviewCandidate).all()
    assert len(rows) == 1, "one set on one platform is one row however many SKUs point at it"
    row = rows[0]
    assert row.external_id == "CUSA05892_00", "the first SKU keeps the key"
    assert row.raw_data["aliasIds"] == ["CUSA07113_00"]
    assert row.raw_data["sources"] == ["played", "purchased", "titles"], "play evidence from either SKU counts"
    assert row.raw_data["titleId"] == "CUSA05892_00"


# FINAL FANTASY XVI on PS5, from the real library (#235): the demo
# (PPSA13802, played before launch) is on the game's trophy set, so its
# progress carried into the game (PPSA10664). One copy; its time is the sum.
_FF16 = {"npCommunicationId": "NPWR19955_00", "name": "FINAL FANTASY XVI", "platform": "PS5", "sources": ["played", "titles"]}
_FF16_DEMO = {**_FF16, "titleId": "PPSA13802_00", "playDuration": "PT2H58M41S", "lastPlayed": "2023-06-17T16:42:06Z"}
_FF16_GAME = {**_FF16, "titleId": "PPSA10664_00", "playDuration": "PT93H25S", "lastPlayed": "2024-05-31T06:40:57Z"}


def test_a_second_title_id_on_one_set_adds_its_playtime_once(client, db_session):
    _seed_platforms(db_session)
    token = _signup_and_login(client)
    user = db_session.query(models.User).filter_by(api_token=token).first()
    # Twice over: a re-sync replaces each ID's figure, it doesn't add it again.
    for item in (_FF16_DEMO, _FF16_GAME, _FF16_DEMO, _FF16_GAME):
        psn._upsert_review_candidate(db_session, user, dict(item), "title_fix")
        db_session.commit()

    (row,) = db_session.query(models.PsnReviewCandidate).all()
    assert row.raw_data["playBySku"] == {"PPSA13802_00": 178, "PPSA10664_00": 5580}
    assert psn.duration_to_minutes(row.raw_data["playDuration"]) == 178 + 5580
    assert row.raw_data["lastPlayed"] == _FF16_GAME["lastPlayed"], "the latest play of either ID"


@pytest.mark.parametrize("game_first", [False, True])
def test_a_confirmed_sets_second_title_id_folds_into_it_not_back_into_the_queue(db_session, game_first):
    """FF XVI was confirmed from the demo's ID; the next sync brought the
    game's ID on the same set, and the lookup that joins a second ID only
    searched PENDING rows -- so it landed back in the queue as if new, with
    the real 93 hours on it and PS5 "taken"."""
    _seed_platforms(db_session)
    user = _user(db_session)
    db_session.add(
        models.PsnReviewCandidate(
            user_id=user.id,
            external_id="PPSA13802_00",
            title="FINAL FANTASY XVI",
            kind="title_fix",
            status="confirmed",
            chosen_platforms=["PS5"],
            raw_data=dict(_FF16_DEMO),
        )
    )
    db_session.commit()
    psn.import_merged(db_session, user, [dict(_FF16_DEMO)])
    # Before this fix the second ID got a pending row of its own.
    db_session.add(
        models.PsnReviewCandidate(
            user_id=user.id,
            external_id="PPSA10664_00",
            title="FINAL FANTASY XVI",
            kind="title_fix",
            status="pending",
            raw_data=dict(_FF16_GAME),
        )
    )
    db_session.commit()

    items = [_FF16_GAME, _FF16_DEMO] if game_first else [_FF16_DEMO, _FF16_GAME]
    for _ in range(2):  # and a re-sync changes nothing
        psn.import_merged(db_session, user, [dict(i) for i in items])

    assert psn.review_pending_count(db_session, user.id) == 0, "the stray row is folded away"
    (row,) = db_session.query(models.PsnReviewCandidate).all()
    assert (row.external_id, row.status, row.raw_data["aliasIds"]) == ("PPSA13802_00", "confirmed", ["PPSA10664_00"])
    (entry,) = db_session.query(models.UserLibraryEntry).filter_by(user_id=user.id).all()
    assert entry.release.external_id == "PPSA13802_00", "the existing entry, not a second one"
    assert entry.playtime_minutes == 178 + 5580, "demo time carried into the game: the sum, in either order"
    assert entry.last_played_at.strftime("%Y-%m-%d") == "2024-05-31"


def test_a_groups_consumed_second_sku_still_adds_its_playtime(db_session):
    """Both IDs in the queue at once: confirming the group dismisses the second
    as consumed. It is still the same copy, so its time counts."""
    _seed_platforms(db_session)
    user = _user(db_session)
    for ext, item, status, chosen in (
        ("PPSA13802_00", _FF16_DEMO, "confirmed", ["PS5"]),
        ("PPSA10664_00", _FF16_GAME, "dismissed", None),
    ):
        db_session.add(
            models.PsnReviewCandidate(
                user_id=user.id,
                external_id=ext,
                title="FINAL FANTASY XVI",
                kind="title_fix",
                status=status,
                chosen_platforms=chosen,
                raw_data=dict(item),
            )
        )
    db_session.commit()
    psn.import_merged(db_session, user, [dict(_FF16_DEMO), dict(_FF16_GAME)])

    (entry,) = db_session.query(models.UserLibraryEntry).filter_by(user_id=user.id).all()
    assert entry.playtime_minutes == 178 + 5580


def test_the_search_window_is_wide_enough_to_reach_the_right_game():
    """The real "God of War" on PS3, in IGDB's order: Ascension first, God of
    War II, Ghost of Sparta, Saga, Origins Collection, God of War III -- and the
    2009 HD remaster, the one the 2010 trophy set belongs to, SEVENTH. The
    adapter asked for five hits, so the exact match was never seen and the
    near-miss on Ascension won. Ten hits, and it wins on name alone (#212)."""
    real_order = [
        {"id": 1291, "name": "God of War: Ascension", "platform_ids": [9], "game_type": 0, "released": "2013-03-12"},
        {"id": 117882, "name": "God of War II", "platform_ids": [9, 46], "game_type": 9, "released": "2009-11-17"},
        {"id": 224438, "name": "God of War: Ghost of Sparta", "platform_ids": [9], "game_type": 9, "released": "2011-09-13"},
        {"id": 23827, "name": "God of War Saga", "platform_ids": [9], "game_type": 3, "released": "2012-08-27"},
        {"id": 20579, "name": "God of War: Origins Collection", "platform_ids": [9], "game_type": 3, "released": "2011-09-13"},
        {"id": 499, "name": "God of War III", "platform_ids": [9], "game_type": 0, "released": "2010-03-16"},
        {"id": 117883, "name": "God of War", "platform_ids": [9, 46], "game_type": 9, "released": "2009-11-17"},
        {"id": 44653, "name": "God of War Trilogy", "platform_ids": [9], "game_type": 3, "released": "2010-03-25"},
    ]

    def five(term, platform_ids):
        return real_order[:5]

    def ten(term, platform_ids):
        return real_order[:10]

    assert psn.build_proposal("God of War", ["PS3"], [9], five)["proposed_igdb_id"] == 1291, "the old window: Ascension"
    assert psn.build_proposal("God of War", ["PS3"], [9], ten)["proposed_igdb_id"] == 117883, "wide enough: the remaster"


def test_a_game_released_after_the_trophies_were_earned_is_not_proposed():
    """Where the window cannot help: a same-name reboot. Two exact matches for
    "Tomb Raider" on PS3 -- 2013's and the 1996 original's PS3 port -- and
    nothing in the names says which set this is. The trophies' last-updated
    date does: a set completed in 2010 cannot be the 2013 game. A vetoed hit
    falls through, so the other exact match wins (#212)."""

    def search(term, platform_ids):
        return [
            {"id": 1164, "name": "Tomb Raider", "platform_ids": [9], "game_type": 0, "released": "2013-03-05"},
            {"id": 912, "name": "Tomb Raider", "platform_ids": [9], "game_type": 11, "released": "1996-10-25"},
        ]

    without = psn.build_proposal("Tomb Raider", ["PS3"], [9], search)
    assert without["proposed_igdb_id"] == 1164, "on names alone the main game outranks the port -- and is wrong here"

    with_date = psn.build_proposal("Tomb Raider", ["PS3"], [9], search, earned_before="2010-06-01")
    assert with_date["proposed_igdb_id"] == 912, "the 2013 game did not exist when these trophies were earned"

    # And a set completed after both exist keeps the normal ranking.
    later = psn.build_proposal("Tomb Raider", ["PS3"], [9], search, earned_before="2014-01-01")
    assert later["proposed_igdb_id"] == 1164


def test_a_store_concept_id_identifies_the_game_outright(db_session, monkeypatch):
    """IGDB records Sony's store concept id as an external id, so a
    store-backed row is identified, not searched for -- no title fuzz. Only
    entitlement rows carry one; trophy-only sets never do (#212)."""
    from backend import igdb

    user = _prop_user(db_session, "u-concept")
    db_session.add(models.Platform(name="PS5", display_name="PlayStation 5", igdb_id=167))
    db_session.commit()

    calls = []

    def fake_lookup(cid, sec, concept):
        calls.append(concept)
        return {
            "id": 251833,
            "name": "Balatro",
            "slug": "balatro",
            "platform_ids": [167],
            "year": 2024,
            "released": "2024-02-20",
            "game_type": 0,
        }

    monkeypatch.setattr(igdb, "lookup_by_ps_concept", fake_lookup)

    item = {"name": "Balatro", "displayName": "Balatro", "conceptId": "10008993", "platform": "PS5"}
    p = psn._proposal_by_concept(user, item, [167])
    assert calls == ["10008993"], "looked up by concept id, nothing searched"
    assert p["proposed_igdb_id"] == 251833 and p["exact"] is True
    assert p["proposed_title"] is None, "name already matches -- id is the payload"
    # The same evidence the search path keeps: a store-backed row is the
    # common case, and it was the one arriving on the card with nothing.
    assert p["meta"]["slug"] == "balatro" and p["meta"]["year"] == 2024 and p["meta"]["game_type"] == 0

    assert psn._proposal_by_concept(user, {"name": "God of War", "npCommunicationId": "NPWR00950_00"}, [9]) is None, (
        "a trophy-only row has no concept id and is not this path's problem"
    )


# ─── Search form: what a search ENGINE can read ─────────────────────────────


def test_search_form_spells_glyphs_and_keeps_the_rest():
    """normalize_for_match folds a title down to COMPARE it -- lowercase, no
    punctuation, editions gone -- and none of that is what you type into a
    search box. search_form fixes only what an index cannot see. SteamGridDB
    was sent "NINJA GAIDEN Σ PLUS" as-is and the auto-fetch settled on the NES
    Ninja Gaiden's art."""
    from backend import titles

    assert titles.search_form("NINJA GAIDEN Σ PLUS") == "NINJA GAIDEN Sigma PLUS"
    assert titles.search_form("NINJA GAIDEN Σ2") == "NINJA GAIDEN Sigma 2", "a glyph glued to a digit gets a space"
    assert titles.search_form("STREET FIGHTER Ⅳ") == "STREET FIGHTER IV"
    assert titles.search_form("ABZÛ") == "ABZU"
    assert titles.search_form("Castlevania: Symphony of the Night & Rondo of Blood") == (
        "Castlevania: Symphony of the Night & Rondo of Blood"
    ), "case, punctuation and & are what the index has -- keep them"


def test_search_ladder_drops_a_trailing_plus_and_nothing_else():
    """Spelled correctly, "Ninja Gaiden Sigma Plus" is found by SGDB and has
    no covers; "Ninja Gaiden Sigma" has six. A trailing Plus is never what
    distinguishes the game. Deliberately no subtitle rung: that one can slide
    to a different game and hand the auto-fetch plausible wrong art."""
    from backend import titles

    assert titles.search_ladder("NINJA GAIDEN Σ PLUS") == ["NINJA GAIDEN Sigma PLUS", "NINJA GAIDEN Sigma"]
    assert titles.search_ladder("Persona 4 Golden") == ["Persona 4 Golden"], "nothing to drop, nothing added"
    assert titles.search_ladder("Metal Gear Solid V - The Phantom Pain") == ["Metal Gear Solid V - The Phantom Pain"], (
        "a subtitle is never stripped -- the next game over is not this game"
    )
    assert titles.search_ladder("") == []


def test_sgdb_find_game_walks_the_ladder_until_something_hits(monkeypatch):
    """Every SGDB title search goes through find_game. The first term is the
    faithful one; each retry is only made when the previous returned nothing,
    and the first hit wins -- the NES game must not be reached for a title
    that resolves one rung earlier."""
    from backend import steamgriddb as sgdb

    asked: list[str] = []

    def fake_search(api_key, query):
        asked.append(query)
        return [{"id": 5433, "name": "Ninja Gaiden Sigma"}] if query == "NINJA GAIDEN Sigma" else []

    monkeypatch.setattr(sgdb, "search_games", fake_search)
    hit = sgdb.find_game("key", "NINJA GAIDEN Σ PLUS")
    assert hit == {"id": 5433, "name": "Ninja Gaiden Sigma"}
    assert asked == ["NINJA GAIDEN Sigma PLUS", "NINJA GAIDEN Sigma"], "faithful term first, one retry, stop"

    asked.clear()
    assert sgdb.find_game("key", "Nothing Anyone Has Heard Of") is None
    assert asked == ["Nothing Anyone Has Heard Of"], "no rungs to try, no extra calls"


def test_sgdb_art_retry_is_about_the_picture_not_the_game(monkeypatch):
    """SGDB FINDS "Ninja Gaiden Sigma Plus" -- it is the top hit -- and has no
    horizontal covers for it. Retrying only when the game search came back
    empty never fired, and the picker said "no candidates for this image type".
    A rung counts only when its game has the picture."""
    from backend import steamgriddb as sgdb

    games = {
        "NINJA GAIDEN Sigma PLUS": {"id": 1, "name": "Ninja Gaiden Sigma Plus"},
        "NINJA GAIDEN Sigma": {"id": 2, "name": "Ninja Gaiden Sigma"},
    }
    art = {2: [{"url": "https://sgdb.example.com/sigma-h.jpg"}]}  # only Sigma has a horizontal cover
    probed: list[tuple[int, int]] = []

    monkeypatch.setattr(sgdb, "search_games", lambda key, q: [games[q]] if q in games else [])

    def fake_images(key, game_id, image_type, page=0):
        probed.append((game_id, page))
        return art.get(game_id, [])

    monkeypatch.setattr(sgdb, "fetch_images_for_game", fake_images)

    game, images = sgdb.find_game_art("key", "NINJA GAIDEN Σ PLUS", "h")
    assert game["id"] == 2, "Sigma Plus was found and skipped; Sigma has the cover"
    assert images == art[2]
    assert probed == [(1, 0), (2, 0)], "one probe per rung, in order"

    # Paging stays on the game page 0 chose -- it must not re-walk and land on
    # a different game for page 2.
    probed.clear()
    game, _ = sgdb.find_game_art("key", "NINJA GAIDEN Σ PLUS", "h", page=1)
    assert game["id"] == 2 and probed == [(1, 0), (2, 0), (2, 1)]


# ─── Trophies (#136) ───────────────────────────────────────────────────────


def _trophy_api(monkeypatch, sets: dict, earned: dict, groups: dict | None = None):
    """Stub auth + the three per-set endpoints. `sets` and `earned` are keyed
    by NPWR id; the stub records every URL hit so a test can count calls."""
    calls: list[str] = []
    monkeypatch.setattr(psn, "_exchange_npsso", lambda npsso: "tok")
    monkeypatch.setattr(psn, "_whoami", lambda tok: ("acct-1", "dude", None))
    monkeypatch.setattr(psn.time, "sleep", lambda s: None)

    def fake_get(token, url, params=None):
        calls.append(f"{url}?npServiceName={(params or {}).get('npServiceName')}")
        npwr = url.split("npCommunicationIds/")[1].split("/")[0]
        if "/users/" in url:
            return {"trophies": earned[npwr]}
        if url.endswith("/trophyGroups"):
            return {"trophyGroups": (groups or {}).get(npwr, [])}
        return sets[npwr]

    monkeypatch.setattr(psn, "_bearer_get", fake_get)
    return calls


def _account_set(db, user, npwr, platform="PS4", *, version="01.00", last_updated="2020-01-01T00:00:00Z", title="Game"):
    """Record a set on the account the way a sync does, from a trophy title."""
    psn.record_trophy_sets(
        db,
        user,
        [
            {
                "npCommunicationId": npwr,
                "trophyTitleName": title,
                "trophyTitlePlatform": platform,
                "trophySetVersion": version,
                "lastUpdatedDateTime": last_updated,
                "definedTrophies": {"platinum": 1, "gold": 0, "silver": 0, "bronze": 1},
                "earnedTrophies": {"platinum": 1, "gold": 0, "silver": 0, "bronze": 0},
                "progress": 50,
            }
        ],
    )
    db.commit()
    return db.query(models.UserAchievementSet).filter_by(user_id=user.id, source="psn", set_id=npwr).one()


def _unlocks(db, user) -> dict[str, models.UserAchievement]:
    """This account's unlock rows, by the achievement's external id."""
    return {a.definition.external_id: a for a in db.query(models.UserAchievement).filter_by(user_id=user.id)}


def _psn_trophy_entry(db, user, npwr, platform="PS4", *, version="01.00", last_updated="2020-01-01T00:00:00Z", title="Game"):
    _account_set(db, user, npwr, platform, version=version, last_updated=last_updated, title=title)
    game = models.Game(title=title)
    db.add(game)
    db.flush()
    release = models.GameRelease(
        game_id=game.id,
        platform=platform,
        source="psn",
        external_id=npwr,
        raw_data={
            "npCommunicationId": npwr,
            "platform": platform,
            "trophySetVersion": version,
            "trophyLastUpdated": last_updated,
        },
    )
    db.add(release)
    db.flush()
    entry = models.UserLibraryEntry(user_id=user.id, release_id=release.id, import_source="psn_import")
    db.add(entry)
    db.commit()
    return entry


def _trophy_user(db):
    user = models.User(name="t", username="t", password_hash="x", api_token="ttok", psn_npsso="n" * 64, psn_online_id="dude")
    db.add(user)
    db.commit()
    return user


_GOW_SET = {
    "trophySetVersion": "01.00",
    "hasTrophyGroups": False,
    "trophies": [
        {
            "trophyId": 0,
            "trophyHidden": False,
            "trophyType": "platinum",
            "trophyName": "King of the Hill",
            "trophyDetail": "Unlock everything",
            "trophyGroupId": "default",
            "trophyIconUrl": "https://x/0.png",
        },
        {
            "trophyId": 1,
            "trophyHidden": True,
            "trophyType": "bronze",
            "trophyName": "Prepare to be a God",
            "trophyDetail": "Kill the Hydra",
            "trophyGroupId": "default",
            "trophyIconUrl": "https://x/1.png",
        },
    ],
}
_GOW_EARNED = [
    {
        "trophyId": 0,
        "earned": True,
        "earnedDateTime": "2010-01-18T04:11:00Z",
        "trophyType": "platinum",
        "trophyRare": 1,
        "trophyEarnedRate": "12.3",
    },
    {"trophyId": 1, "earned": False, "trophyType": "bronze", "trophyRare": 3, "trophyEarnedRate": "88.0"},
]


def test_sync_trophies_writes_definitions_per_set_and_unlocks_per_account(db_session, monkeypatch):
    user = _trophy_user(db_session)
    _psn_trophy_entry(db_session, user, "NPWR00950_00", "PS3", title="God of War")
    calls = _trophy_api(monkeypatch, {"NPWR00950_00": _GOW_SET}, {"NPWR00950_00": _GOW_EARNED})

    out = psn.sync_trophies(db_session, user)

    assert out == {"checked": 1, "fetched": 1, "skipped": 0, "errored": 0, "earned": 1, "sets": 1}
    defs = (
        db_session.query(models.AchievementDefinition)
        .filter_by(set_id="NPWR00950_00")
        .order_by(models.AchievementDefinition.sort_order)
        .all()
    )
    assert [(d.external_id, d.tier, d.name, d.hidden) for d in defs] == [
        ("0", "platinum", "King of the Hill", False),
        ("1", "bronze", "Prepare to be a God", True),
    ]
    assert defs[0].set_id == "NPWR00950_00" and defs[0].group_id == "default"
    # Rarity is reported by the per-user call, stored on the shared definition.
    assert defs[0].rarity_pct == 12.3
    mine = _unlocks(db_session, user)
    assert mine["0"].earned is True
    assert mine["0"].earned_at.isoformat().startswith("2010-01-18T04:11")
    assert mine["1"].earned is False and mine["1"].earned_at is None
    # No groups on this set: definitions + earned, nothing more.
    assert len(calls) == 2 and not any("/trophyGroups?" in c for c in calls)
    assert all(c.endswith("npServiceName=trophy") for c in calls)


def test_sync_trophies_is_current_after_one_pass_and_refetches_on_a_new_earn(db_session, monkeypatch):
    """The gate is Sony's last-earned stamp on the account's set vs the rows
    on file. A quiet re-run spends no calls; a sync that moves the stamp
    forward makes the earned list (and only that) fetch again."""
    user = _trophy_user(db_session)
    _psn_trophy_entry(db_session, user, "NPWR00950_00", "PS3")
    calls = _trophy_api(monkeypatch, {"NPWR00950_00": _GOW_SET}, {"NPWR00950_00": _GOW_EARNED})
    psn.sync_trophies(db_session, user)
    calls.clear()

    out = psn.sync_trophies(db_session, user)
    assert out["skipped"] == 1 and out["fetched"] == 0 and calls == []

    # A later sync reports a newer stamp — the user just earned the bronze.
    _account_set(db_session, user, "NPWR00950_00", "PS3", last_updated="2099-01-01T00:00:00Z")
    _GOW_EARNED[1]["earned"] = True
    _GOW_EARNED[1]["earnedDateTime"] = "2099-01-01T00:00:00Z"
    try:
        out = psn.sync_trophies(db_session, user)
    finally:
        _GOW_EARNED[1]["earned"] = False
        del _GOW_EARNED[1]["earnedDateTime"]
    assert out["fetched"] == 1 and out["earned"] == 2
    assert [c for c in calls if "/users/" in c] and not [c for c in calls if "/users/" not in c], (
        "definitions were current; only the earned list refetched"
    )


def test_sync_trophies_refetches_definitions_when_the_set_version_moves(db_session, monkeypatch):
    user = _trophy_user(db_session)
    _psn_trophy_entry(db_session, user, "NPWR00950_00", "PS3")
    calls = _trophy_api(monkeypatch, {"NPWR00950_00": _GOW_SET}, {"NPWR00950_00": _GOW_EARNED})
    psn.sync_trophies(db_session, user)
    calls.clear()

    _account_set(db_session, user, "NPWR00950_00", "PS3", version="01.10")
    bigger = {
        **_GOW_SET,
        "trophySetVersion": "01.10",
        "trophies": _GOW_SET["trophies"] + [{"trophyId": 2, "trophyType": "silver", "trophyName": "New DLC", "trophyGroupId": "001"}],
    }
    _trophy_api(monkeypatch, {"NPWR00950_00": bigger}, {"NPWR00950_00": _GOW_EARNED + [{"trophyId": 2, "earned": False}]})

    out = psn.sync_trophies(db_session, user)
    assert out["fetched"] == 1
    assert db_session.query(models.AchievementDefinition).filter_by(set_id="NPWR00950_00").count() == 3
    assert len(_unlocks(db_session, user)) == 3
    # And now it is current at the new version.
    assert psn.sync_trophies(db_session, user)["skipped"] == 1


def test_sync_trophies_names_dlc_groups_and_stores_ps5_progress(db_session, monkeypatch):
    user = _trophy_user(db_session)
    _psn_trophy_entry(db_session, user, "NPWR20000_00", "PS5")
    ps5_set = {
        "trophySetVersion": "01.00",
        "hasTrophyGroups": True,
        "trophies": [
            {"trophyId": 5, "trophyType": "gold", "trophyName": "Collector", "trophyGroupId": "001", "trophyProgressTargetValue": "50"},
        ],
    }
    ps5_earned = [{"trophyId": 5, "earned": False, "progress": "32", "progressRate": 64, "trophyEarnedRate": "4.0"}]
    calls = _trophy_api(
        monkeypatch,
        {"NPWR20000_00": ps5_set},
        {"NPWR20000_00": ps5_earned},
        groups={"NPWR20000_00": [{"trophyGroupId": "001", "trophyGroupName": "The Lost Legacy"}]},
    )

    psn.sync_trophies(db_session, user)

    d = db_session.query(models.AchievementDefinition).filter_by(set_id="NPWR20000_00").one()
    assert d.group_id == "001" and d.group_name == "The Lost Legacy"
    a = _unlocks(db_session, user)["5"]
    assert (a.progress_value, a.progress_target) == (32, 50)
    # PS5 sets go to the trophy2 service; the groups call was made.
    assert all(c.endswith("npServiceName=trophy2") for c in calls)
    assert any("/trophyGroups?" in c for c in calls)


def test_trophy_service_is_carried_by_the_crawl_and_derived_for_older_releases():
    assert psn._trophy_service({"npServiceName": "trophy", "platform": "PS5"}) == "trophy"
    assert psn._trophy_service({"platform": "PS5,PSPC"}) == "trophy2"
    assert psn._trophy_service({"platform": "PS3,PSVITA"}) == "trophy"
    merged = psn.merge_library(
        [],
        [
            {
                "npCommunicationId": "NPWR1_00",
                "trophyTitleName": "X",
                "trophyTitlePlatform": "PS5",
                "npServiceName": "trophy2",
                "trophySetVersion": "01.02",
            }
        ],
        [],
    )["merged"]
    assert merged[0]["npServiceName"] == "trophy2" and merged[0]["trophySetVersion"] == "01.02"


def test_sync_trophies_fetches_a_cross_buy_set_once_and_stops_on_auth_loss(db_session, monkeypatch):
    """Cross-buy PS4 and Vita releases share one trophy list, and the list is
    the account's: definitions once, unlocks once, one row per trophy. It used
    to be fetched and stored once per entry (#222)."""
    user = _trophy_user(db_session)
    _psn_trophy_entry(db_session, user, "NPWR00950_00", "PS4", title="Shovel Knight")
    _psn_trophy_entry(db_session, user, "NPWR00950_00", "PSVITA", title="Shovel Knight")
    calls = _trophy_api(monkeypatch, {"NPWR00950_00": _GOW_SET}, {"NPWR00950_00": _GOW_EARNED})

    out = psn.sync_trophies(db_session, user)
    assert out["fetched"] == 1 and out["sets"] == 1
    assert len([c for c in calls if "/users/" not in c]) == 1 and len([c for c in calls if "/users/" in c]) == 1
    assert db_session.query(models.AchievementDefinition).filter_by(set_id="NPWR00950_00").count() == 2
    assert len(_unlocks(db_session, user)) == 2, "one row per trophy, not per copy"

    # A 401 mid-run means every remaining set fails the same way: stop.
    import httpx

    _account_set(db_session, user, "NPWR00001_00", "PS3", title="Third")
    _account_set(db_session, user, "NPWR00002_00", "PS3", title="Fourth")
    calls.clear()

    def unauthorized(token, url, params=None):
        calls.append(url)
        raise httpx.HTTPStatusError("401", request=httpx.Request("GET", url), response=httpx.Response(401))

    monkeypatch.setattr(psn, "_bearer_get", unauthorized)
    out = psn.sync_trophies(db_session, user)
    assert out["skipped"] == 1 and out["errored"] == 1 and out["stopped"] == 401
    assert len(calls) == 1
    assert not db_session.query(models.AchievementDefinition).filter_by(set_id="NPWR00001_00").count()


def test_sync_trophies_fetches_every_set_on_the_account_entry_or_not(db_session, monkeypatch):
    """The work list is the account's sets, not the library. A game still in
    review and a PC copy with no Steam game yet earned their trophies too:
    they get definitions AND unlocks, recorded against the account, and they
    count whether or not a game shows them (#222)."""
    user = _trophy_user(db_session)
    _psn_trophy_entry(db_session, user, "NPWR00950_00", "PS3", title="God of War")
    _account_set(db_session, user, "NPWR00001_00", "PS3", title="GOW2 Trophies")  # in review, no entry
    gow2 = {**_GOW_SET, "trophies": [{"trophyId": 7, "trophyType": "platinum", "trophyName": "God of Gods"}]}
    calls = _trophy_api(
        monkeypatch,
        {"NPWR00950_00": _GOW_SET, "NPWR00001_00": gow2},
        {"NPWR00950_00": _GOW_EARNED, "NPWR00001_00": [{"trophyId": 7, "earned": True, "earnedDateTime": "2011-03-01T00:00:00Z"}]},
    )

    out = psn.sync_trophies(db_session, user)

    assert out["checked"] == 2 and out["sets"] == 2 and out["fetched"] == 2
    assert len([c for c in calls if "/users/" in c]) == 2, "unlocks for the set with no entry as well"
    assert _unlocks(db_session, user)["7"].earned is True
    assert psn.sync_trophies(db_session, user)["skipped"] == 2


def test_trophy_calls_retry_a_server_error_but_not_a_client_one(db_session, monkeypatch):
    import httpx

    user = _trophy_user(db_session)
    _psn_trophy_entry(db_session, user, "NPWR00346_00", "PS3", title="Novastrike")
    calls = _trophy_api(monkeypatch, {"NPWR00346_00": _GOW_SET}, {"NPWR00346_00": _GOW_EARNED})
    stubbed_get = psn._bearer_get
    flaky = {"left": 1}

    def get(token, url, params=None):
        if flaky["left"] and "/users/" not in url:
            flaky["left"] -= 1
            raise httpx.HTTPStatusError("502", request=httpx.Request("GET", url), response=httpx.Response(502))
        return stubbed_get(token, url, params)

    monkeypatch.setattr(psn, "_bearer_get", get)
    out = psn.sync_trophies(db_session, user)
    assert out["fetched"] == 1 and out["errored"] == 0, "one 502 is retried, not counted"
    assert len([c for c in calls if "/users/" not in c]) == 1, "the stub saw the definitions call once; the 502 never reached it"

    # A 4xx is not retried: the run stops on it as before.
    def unauthorized(token, url, params=None):
        calls.append(url)
        raise httpx.HTTPStatusError("401", request=httpx.Request("GET", url), response=httpx.Response(401))

    _psn_trophy_entry(db_session, user, "NPWR00001_00", "PS3", title="Other")
    monkeypatch.setattr(psn, "_bearer_get", unauthorized)
    calls.clear()
    out = psn.sync_trophies(db_session, user)
    assert out["stopped"] == 401 and len(calls) == 1


# ─── The platinum as a third name (#136) ───────────────────────────────────


def test_platinum_game_name_reads_a_title_out_of_the_boilerplate():
    assert psn.platinum_game_name("Unlock all God of War® Trophies") == "God of War"
    assert psn.platinum_game_name("Obtained all Kena: Bridge of Spirits trophies.") == "Kena: Bridge of Spirits"
    assert psn.platinum_game_name("Earn all Trophies in DARIUSBURST Chronicle Saviours. Great work!") == "DARIUSBURST Chronicle Saviours"
    # Boilerplate that never reaches a name.
    for empty in (
        "Collect all trophies",
        "Earn all trophies in the game.",
        "Unlock all other trophies. You've gotta believe!",
        "Congratulations!",
        "************",
        None,
        "",
    ):
        assert psn.platinum_game_name(empty) is None, empty


def test_the_platinum_name_can_win_a_match_but_never_reject_one(db_session):
    """Sony's "God of War" on PS3 matches Ascension as readily as the game
    itself; the platinum says which one it is. Strictly additive -- as a veto
    the same text would reject four correct renames to catch one wrong one."""
    hits = [
        {"id": 1291, "name": "God of War: Ascension", "platform_ids": [9], "released": "2013-03-12", "game_type": 0, "slug": "gow-asc"},
        {"id": 117883, "name": "God of War", "platform_ids": [9], "released": "2009-11-17", "game_type": 9, "slug": "god-of-war--2"},
    ]
    seen = []

    def search(term, ids):
        seen.append(term)
        return hits

    # Sony's name alone already finds it here; the platinum agrees.
    p = psn.build_proposal("God of War", ["PS3"], [9], search, also_known_as="God of War")
    assert p["proposed_igdb_id"] == 117883

    # A name ONLY the platinum knows still wins its exact match, and is searched
    # for when the other names do not find the game.
    seen.clear()
    p = psn.build_proposal(
        "Sly 1",
        ["PS3"],
        [9],
        lambda t, i: [
            {"id": 5, "name": "Sly Cooper and the Thievius Raccoonus", "platform_ids": [9], "game_type": 0, "slug": "sly-1"},
        ],
        also_known_as="Sly Cooper and the Thievius Raccoonus",
    )
    assert p["proposed_igdb_id"] == 5 and p["proposed_title"] == "Sly Cooper and the Thievius Raccoonus"

    # And a platinum whose words are unrelated cannot take a correct rename
    # away: Modern Warfare 2's platinum says the short name, the proposal is
    # IGDB's full one.
    p = psn.build_proposal(
        "Modern Warfare 2",
        ["PS3"],
        [9],
        lambda t, i: [
            {"id": 7, "name": "Call of Duty: Modern Warfare 2", "platform_ids": [9], "game_type": 0, "slug": "cod-mw2"},
        ],
        also_known_as="Modern Warfare 2",
    )
    assert p["proposed_igdb_id"] == 7 and p["proposed_title"] == "Call of Duty: Modern Warfare 2"


def test_the_proposal_keeps_what_igdb_says_for_the_review_card():
    """Year and kind are how you tell an original from its remaster, and the
    slug is what makes the claim checkable instead of asserted."""
    p = psn.build_proposal(
        "God of War",
        ["PS3"],
        [9],
        lambda t, i: [
            {"id": 117883, "name": "God of War", "platform_ids": [9], "released": "2009-11-17", "game_type": 9, "slug": "god-of-war--2"}
        ],
    )
    assert p["meta"] == {
        "year": "2009",
        "released": "2009-11-17",
        "game_type": 9,
        "slug": "god-of-war--2",
        "platform_ids": [9],
    }


def test_a_collapsed_edition_does_not_carry_the_editions_link(db_session):
    """An edition folded onto its parent describes the parent now. Keeping the
    edition's slug would link the card to a record it is not proposing."""
    hit = {
        "id": 99,
        "name": "NieR: Automata - Game of the YoRHa Edition",
        "platform_ids": [48],
        "game_type": 0,
        "slug": "nier-yorha",
        "released": "2019-02-26",
        "version_parent": {"id": 2, "name": "NieR: Automata"},
    }
    p = psn.build_proposal("Game of the YoRHa Edition", ["PS4"], [48], lambda t, i: [hit])
    assert p["proposed_igdb_id"] == 2
    assert p["meta"]["slug"] is None and p["meta"]["year"] is None


def test_sync_passes_the_platinum_name_to_the_matcher(db_session, monkeypatch, tmp_path):
    """The set is on file for rows still in the queue (#136), so the lookup can
    read the platinum before deciding what this row is."""
    plats = _seed_platforms(db_session)
    # The lookup is platform-scoped: PS3 needs its IGDB id to resolve.
    plats["PS3"].igdb_id = 9
    db_session.commit()
    monkeypatch.setattr(psn, "DATA_DIR", str(tmp_path))
    user = models.User(name="p", username="p", password_hash="x", api_token="ptok", psn_npsso="n" * 64, psn_online_id="dude")
    user.twitch_client_id, user.twitch_client_secret = "cid", "sec"
    db_session.add(user)
    db_session.commit()
    db_session.add(
        models.AchievementDefinition(
            source="psn",
            set_id="NPWR00950_00",
            external_id="0",
            name="Trophy of Zeus",
            description="Unlock all God of War® Trophies",
            tier="platinum",
        )
    )
    db_session.commit()
    _stub_crawl(
        monkeypatch,
        titles_=[
            {
                "npCommunicationId": "NPWR00950_00",
                "trophyTitleName": "God of War® Trophies",
                "trophyTitlePlatform": "PS3",
                "progress": 100,
                "lastUpdatedDateTime": "2010-01-18T18:16:17Z",
            }
        ],
    )
    seen = {}

    def fake_search(term, platform_ids):
        seen.setdefault("terms", []).append(term)
        return [
            {
                "id": 117883,
                "name": "God of War",
                "platform_ids": platform_ids,
                "game_type": 9,
                "released": "2009-11-17",
                "slug": "god-of-war--2",
            }
        ]

    orig = psn._igdb_search_adapter
    psn._igdb_search_adapter = lambda *a, **k: fake_search
    try:
        psn.sync_library(db_session, user)
    finally:
        psn._igdb_search_adapter = orig

    cand = db_session.query(models.PsnReviewCandidate).filter_by(external_id="NPWR00950_00").one()
    assert cand.proposed_igdb_id == 117883
    assert (cand.raw_data or {}).get("igdbMeta", {}).get("slug") == "god-of-war--2"
    assert (cand.raw_data or {}).get("proposalVersion") == psn._PROPOSAL_VERSION


def test_review_rows_carry_the_platinum_and_what_igdb_said(db_session):
    """The two pieces of evidence for "which game is this": the platinum's
    description, and IGDB's year/kind/link for the match (#136)."""
    _seed_platforms(db_session)
    user = models.User(name="ev", username="ev", password_hash="x", api_token="evtok", psn_npsso="n" * 64, psn_online_id="dude")
    db_session.add(user)
    db_session.commit()
    _seed_review(
        db_session,
        user,
        [
            {
                "npCommunicationId": "NPWR00950_00",
                "name": "God of War® Trophies",
                "displayName": "God of War",
                "platform": "PS3",
                "sources": ["titles"],
                "igdbMeta": {"year": "2009", "game_type": 9, "slug": "god-of-war--2"},
            }
        ],
    )
    cand = db_session.query(models.PsnReviewCandidate).filter_by(external_id="NPWR00950_00").one()
    cand.proposed_igdb_id = 117883
    db_session.add(
        models.AchievementDefinition(
            source="psn",
            set_id="NPWR00950_00",
            external_id="0",
            name="Trophy of Zeus",
            description="Unlock all God of War® Trophies",
            tier="platinum",
        )
    )
    db_session.commit()

    row = psn.import_review_rows(db_session, user.id)[0]
    assert row["platinum"]["name"] == "Trophy of Zeus"
    assert row["platinum"]["description"] == "Unlock all God of War® Trophies"
    assert row["igdb"] == {
        "year": "2009",
        "type": "Remaster",
        "url": "https://www.igdb.com/games/god-of-war--2",
        "contains": [],
        "contains_label": "",
    }


def test_a_row_without_a_platinum_or_a_match_says_nothing_rather_than_guessing(db_session):
    _seed_platforms(db_session)
    user = models.User(name="ev2", username="ev2", password_hash="x", api_token="ev2tok", psn_npsso="n" * 64, psn_online_id="dude")
    db_session.add(user)
    db_session.commit()
    _seed_review(
        db_session,
        user,
        [{"npCommunicationId": "NPWR00001_00", "name": "Mystery", "displayName": "Mystery", "platform": "PS3", "sources": ["titles"]}],
    )
    row = psn.import_review_rows(db_session, user.id)[0]
    assert row["platinum"] is None and row["igdb"] is None


def test_the_crawl_refresh_keeps_what_igdb_said(db_session):
    """A sync after the title check refreshes every candidate's payload. Losing
    igdbMeta while keeping proposalVersion left rows stamped current with
    nothing to show, and nothing ever fetched it again."""
    user = _trophy_user(db_session)
    item = {"titleId": "CUSA0001_00", "name": "X", "platform": "PS4", "sources": ["purchased"]}
    cand = psn._upsert_review_candidate(db_session, user, item, "title_fix")
    cand.proposed_igdb_id = 5
    cand.raw_data = {**(cand.raw_data or {}), "proposalVersion": psn._PROPOSAL_VERSION, "igdbMeta": {"year": "2018", "slug": "x"}}
    db_session.commit()
    psn._upsert_review_candidate(db_session, user, {**item, "trophyProgress": 10}, "title_fix")
    db_session.commit()
    assert cand.raw_data["igdbMeta"] == {"year": "2018", "slug": "x"}
    assert cand.raw_data["trophyProgress"] == 10, "the crawl data itself still refreshes"


def test_a_match_without_its_facts_is_looked_up_again(db_session, monkeypatch):
    user = _trophy_user(db_session)
    user.twitch_client_id, user.twitch_client_secret = "cid", "sec"
    _seed_platforms(db_session)
    db_session.query(models.Platform).filter_by(name="PS4").one().igdb_id = 48
    cand = psn._upsert_review_candidate(
        db_session, user, {"titleId": "CUSA0002_00", "name": "Y", "platform": "PS4", "sources": ["purchased"]}, "title_fix"
    )
    cand.proposed_igdb_id, cand.proposal_status = 7, "matched"
    cand.raw_data = {**(cand.raw_data or {}), "proposalVersion": psn._PROPOSAL_VERSION}  # current, but no igdbMeta
    db_session.commit()
    hit = [{"id": 7, "name": "Y", "platform_ids": [48], "game_type": 0, "released": "2020-01-01", "slug": "y"}]
    monkeypatch.setattr(psn, "_igdb_search_adapter", lambda *a, **k: lambda t, i: hit)
    out = psn.fill_review_proposals(db_session, user, store_sleep=0)
    assert out["checked"] == 1
    assert cand.raw_data["igdbMeta"]["slug"] == "y"


def test_same_name_different_igdb_ids_are_not_siblings(db_session):
    """ "God of War" (2018) and "God of War" (2009) share a name; IGDB says
    two games. Set n of m must not pair them -- nor "God of War III" with its
    Remastered, which the normaliser folds to the same key."""
    _seed_platforms(db_session)
    user = _trophy_user(db_session)
    _seed_review(
        db_session,
        user,
        [
            {
                "titleId": "CUSA07408_00",
                "npCommunicationId": "NPWR14000_00",
                "name": "God of War",
                "displayName": "God of War",
                "normalizedName": psn._normalized_name("God of War"),
                "platform": "PS4",
                "sources": ["purchased", "titles"],
            },
            {
                "npCommunicationId": "NPWR00950_00",
                "name": "God of War",
                "displayName": "God of War",
                "normalizedName": psn._normalized_name("God of War"),
                "platform": "PS3",
                "sources": ["titles"],
            },
            {
                "npCommunicationId": "NPWR00801_00",
                "name": "God of War III",
                "displayName": "God of War III",
                "normalizedName": psn._normalized_name("God of War III"),
                "platform": "PS3",
                "sources": ["titles"],
            },
            {
                "titleId": "CUSA01623_00",
                "name": "God of War III Remastered",
                "displayName": "God of War III Remastered",
                "normalizedName": psn._normalized_name("God of War III Remastered"),
                "platform": "PS4",
                "sources": ["purchased"],
            },
        ],
    )
    ids = {"CUSA07408_00": 19560, "NPWR00950_00": 117883, "NPWR00801_00": 499, "CUSA01623_00": 19959}
    for c in db_session.query(models.PsnReviewCandidate).all():
        c.proposed_igdb_id = ids[c.external_id]
    db_session.commit()
    rows = {r["key"]: r for r in psn.import_review_rows(db_session, user.id)}
    assert all(r["set_count"] == 1 for r in rows.values()), {k: r["set_count"] for k, r in rows.items()}

    # One of them unidentified: nothing says it is not the other, so it joins
    # the identified one's group (#212) and the two show as one row.
    db_session.query(models.PsnReviewCandidate).filter_by(external_id="NPWR00950_00").one().proposed_igdb_id = None
    db_session.commit()
    rows = {r["key"]: r for r in psn.import_review_rows(db_session, user.id)}
    assert "NPWR00950_00" not in rows and set(rows["CUSA07408_00"]["members"]) == {"CUSA07408_00", "NPWR00950_00"}


def test_set_n_of_m_counts_distinct_trophy_sets_not_records(db_session):
    """Alan Wake Remastered: a PS4 purchase (no trophy set) beside its PS5
    trophy set, already confirmed. The purchase is another RECORD of the game,
    not another set: no chip on it, and the count only sees sets. Two SKUs
    sharing one NPWR are likewise one set."""
    _seed_platforms(db_session)
    user = _trophy_user(db_session)
    _seed_review(
        db_session,
        user,
        [
            {
                "titleId": "PPSA01924_00",
                "npCommunicationId": "NPWR22612_00",
                "name": "Alan Wake Remastered",
                "displayName": "Alan Wake Remastered",
                "normalizedName": psn._normalized_name("Alan Wake Remastered"),
                "platform": "PS5",
                "sources": ["titles"],
            },
            {
                "titleId": "CUSA24652_00",
                "name": "Alan Wake Remastered",
                "displayName": "Alan Wake Remastered",
                "normalizedName": psn._normalized_name("Alan Wake Remastered"),
                "platform": "PS4",
                "sources": ["purchased"],
            },
        ],
    )
    for c in db_session.query(models.PsnReviewCandidate).all():
        c.proposed_igdb_id = 167611
    ps5 = db_session.query(models.PsnReviewCandidate).filter_by(external_id="PPSA01924_00").one()
    ps5.status, ps5.chosen_platforms = "confirmed", ["PS5"]
    db_session.commit()
    (row,) = psn.import_review_rows(db_session, user.id)
    assert row["key"] == "CUSA24652_00"
    assert row["set_index"] == 0, "a store record is not a set and gets no chip"
    assert row["set_count"] == 1, "only the one trophy set is counted"

    # Nioh: two PS4 SKUs on ONE trophy list. One set, no chip.
    _seed_review(
        db_session,
        user,
        [
            {
                "titleId": "CUSA05892_00",
                "npCommunicationId": "NPWR10261_00",
                "name": "Nioh",
                "displayName": "Nioh",
                "normalizedName": psn._normalized_name("Nioh"),
                "platform": "PS4",
                "sources": ["purchased", "titles"],
            },
            {
                "titleId": "CUSA07113_00",
                "npCommunicationId": "NPWR10261_00",
                "name": "Nioh",
                "displayName": "Nioh",
                "normalizedName": psn._normalized_name("Nioh"),
                "platform": "PS4",
                "sources": ["purchased"],
            },
        ],
    )
    rows = {r["key"]: r for r in psn.import_review_rows(db_session, user.id)}
    nioh = next(r for r in rows.values() if r["name"] == "Nioh")
    assert nioh["set_count"] == 1


def test_sync_retires_pending_rows_the_non_game_rule_now_catches(db_session, monkeypatch, tmp_path):
    """A rule added later stops new rows of that kind arriving and does
    nothing about the one already queued. "God of War Digital Comic" sat
    pending for a month after "digital comic" joined the rule."""
    _seed_platforms(db_session)
    monkeypatch.setattr(psn, "DATA_DIR", str(tmp_path))
    user = _trophy_user(db_session)
    _seed_review(
        db_session,
        user,
        [
            {
                "titleId": "CUSA09944_00",
                "name": "God of War Digital Comic - Issue #0",
                "displayName": "God of War Digital Comic - Issue #0",
                "platform": "PS4",
                "sources": ["purchased"],
            }
        ],
    )
    _stub_crawl(monkeypatch)
    result = psn.sync_library(db_session, user)
    assert result["retired_non_game"] == 1
    cand = db_session.query(models.PsnReviewCandidate).filter_by(external_id="CUSA09944_00").one()
    assert cand.status == "dismissed" and cand.reviewed_at is not None


def test_review_art_refetches_when_the_year_was_not_known(db_session):
    """Art picked before IGDB's year was known may be the other "God of War".
    The gap builder hands the year along and treats a mismatch as moved on."""
    user = _trophy_user(db_session)
    cand = psn._upsert_review_candidate(
        db_session, user, {"titleId": "CUSA07408_00", "name": "God of War", "platform": "PS4", "sources": ["purchased"]}, "title_fix"
    )
    cand.thumbnail_url, cand.hero_url = "t.png", "h.png"
    cand.raw_data = {**(cand.raw_data or {}), "artForTitle": "God of War", "igdbMeta": {"year": "2018"}}
    db_session.commit()
    gaps = psn.review_thumbnail_gaps(db_session, user.id)
    assert gaps == [{"external_id": "CUSA07408_00", "title": "God of War", "year": 2018}]

    psn.save_review_thumbnails(db_session, user.id, {"CUSA07408_00": {"thumbnail_url": "t2.png", "hero_url": "h2.png"}})
    assert cand.raw_data["artForYear"] == 2018
    assert psn.review_thumbnail_gaps(db_session, user.id) == [], "fetched for this year: current"


def test_the_concept_path_folds_an_edition_onto_its_game_like_the_search_path(db_session, monkeypatch):
    """A store SKU found by concept id and its trophy set found by search
    must agree on the game, or they cannot group. "Gone Home: Console
    Edition" (a port) stayed 82387 on the concept path while the search path
    collapsed the same hit to Gone Home, 1906 -- two rows for one PS4 game."""
    from backend import igdb

    user = models.User(name="c", username="c", password_hash="x", api_token="ctok", twitch_client_id="cid", twitch_client_secret="sec")
    db_session.add(user)
    db_session.commit()
    port = {
        "id": 82387,
        "name": "Gone Home: Console Edition",
        "slug": "gone-home-console-edition",
        "platform_ids": [48],
        "year": 2016,
        "released": "2016-01-13",
        "game_type": 11,
        "version_parent": {"id": 1906, "name": "Gone Home", "slug": "gone-home", "first_release_date": 1376870400},
    }
    monkeypatch.setattr(igdb, "lookup_by_ps_concept", lambda cid, sec, concept: port)
    p = psn._proposal_by_concept(user, {"name": "Gone Home: Console Edition", "conceptId": 201835}, [48])
    assert p["proposed_igdb_id"] == 1906
    assert p["proposed_title"] == "Gone Home"
    assert p["matched_via"] == {"name": "Gone Home: Console Edition", "igdb_id": 82387}
    assert p["meta"]["slug"] == "gone-home" and p["meta"]["year"] == "2013"


def test_a_store_copy_no_set_covers_is_its_own_row(db_session):
    """Crimsonland: two PS3/Vita/PS4 sets that contest each other, and a PS5
    purchase with no set. The PS5 copy used to ride Set 1's row as if that set
    covered it. A store copy no set covers is a copy whose set has not
    appeared yet: its own row, not contested. Groups with no sets at all (a
    PS+ PS4/PS5 pair) still merge, and a purchase a set DOES cover still joins
    that set's row."""
    _seed_platforms(db_session)
    user = _trophy_user(db_session)
    base = {"name": "Crimsonland", "displayName": "Crimsonland", "normalizedName": psn._normalized_name("Crimsonland")}
    _seed_review(
        db_session,
        user,
        [
            {
                **base,
                "titleId": "CUSA00426_00",
                "npCommunicationId": "NPWR06670_00",
                "platform": "PS3,PSVITA,PS4",
                "sources": ["purchased", "titles"],
            },
            {**base, "npCommunicationId": "NPWR06085_00", "platform": "PS3,PSVITA,PS4", "sources": ["titles"]},
            {**base, "titleId": "PPSA02752_00", "platform": "PS5", "sources": ["purchased"]},
        ],
    )
    for c in db_session.query(models.PsnReviewCandidate).all():
        c.proposed_igdb_id = 7587
    db_session.commit()
    groups = {g["key"]: g for g in psn.group_review_candidates(db_session.query(models.PsnReviewCandidate).all())}
    assert set(groups) == {"CUSA00426_00", "NPWR06085_00", "PPSA02752_00"}, "three rows: one per set, one for the PS5 copy"
    assert groups["CUSA00426_00"]["contested"] and groups["NPWR06085_00"]["contested"]
    assert not groups["PPSA02752_00"]["contested"], "a lone store copy has nothing to contest"
    assert [m.external_id for m in groups["PPSA02752_00"]["members"]] == ["PPSA02752_00"]

    # Runner2: ONE set (Vita) and a bare PS4 purchase. Nothing contests, so
    # the copy joins the game's row and gets its own "--" line beside the
    # set's figures -- one game, the BlazBlue way.
    _seed_review(
        db_session,
        user,
        [
            {
                "npCommunicationId": "NPWR05099_00",
                "name": "Runner2",
                "displayName": "Runner2",
                "normalizedName": "runner2",
                "platform": "PSVITA",
                "sources": ["titles"],
                "trophies": {"bronze": 12, "silver": 3, "gold": 1},
                "earnedTrophies": {"bronze": 10, "silver": 2, "gold": 1},
                "trophyProgress": 61,
            },
            {
                "titleId": "CUSA04816_00",
                "name": "Runner2",
                "displayName": "Runner2",
                "normalizedName": "runner2",
                "platform": "PS4",
                "sources": ["purchased"],
            },
        ],
    )
    db_session.commit()
    (runner,) = [g for g in psn.group_review_candidates(db_session.query(models.PsnReviewCandidate).all()) if g["norm"] == "runner2"]
    assert sorted(m.external_id for m in runner["members"]) == ["CUSA04816_00", "NPWR05099_00"] and not runner["contested"]
    row = next(r for r in psn.import_review_rows(db_session, user.id) if r["key"] == "CUSA04816_00")
    assert [(s["platforms"], s["earned"], s["defined"]) for s in row["sets"]] == [(["PS4"], 0, 0), (["PSVITA"], 13, 16)]

    # A PS+ catalog pair with no sets anywhere stays one row (#212)...
    _seed_review(
        db_session,
        user,
        [
            {
                "titleId": "CUSA47498_00",
                "name": "Balatro",
                "displayName": "Balatro",
                "normalizedName": "balatro",
                "platform": "PS4",
                "sources": ["purchased"],
            },
            {
                "titleId": "PPSA21401_00",
                "name": "Balatro",
                "displayName": "Balatro",
                "normalizedName": "balatro",
                "platform": "PS5",
                "sources": ["purchased"],
            },
        ],
    )
    # ...and a purchase a set covers joins that set's row.
    _seed_review(
        db_session,
        user,
        [
            {
                "titleId": "CUSA0001_00",
                "npCommunicationId": "NPWR0001_00",
                "name": "Covered",
                "displayName": "Covered",
                "normalizedName": "covered",
                "platform": "PS4,PS5",
                "sources": ["titles"],
            },
            {
                "titleId": "PPSA0001_00",
                "name": "Covered",
                "displayName": "Covered",
                "normalizedName": "covered",
                "platform": "PS5",
                "sources": ["purchased"],
            },
        ],
    )
    db_session.commit()
    groups = psn.group_review_candidates(db_session.query(models.PsnReviewCandidate).all())
    by_norm = {}
    for g in groups:
        by_norm.setdefault(g["norm"], []).append(g)
    assert len(by_norm["balatro"]) == 1 and len(by_norm["balatro"][0]["members"]) == 2
    assert len(by_norm["covered"]) == 1 and len(by_norm["covered"][0]["members"]) == 2


def test_search_terms_unglue_a_trailing_number():
    """Sony writes "LittleBigPlanet2"; IGDB finds "LittleBigPlanet 2". Only a
    number at the END of a word -- a digit inside one is part of the name."""
    assert "LittleBigPlanet 2" in psn.search_terms("LittleBigPlanet2")
    assert "Crysis 2" in psn.search_terms("Crysis2")
    assert psn.search_terms("Left4Dead") == ["Left4Dead"], "a digit inside a word is not a sequel number"
    assert psn.search_terms("God of War II") == ["God of War II"], "nothing to unglue, nothing added"
    # The raw title still goes first: an exact hit beats the guess.
    assert psn.search_terms("LittleBigPlanet2")[0] == "LittleBigPlanet2"


def test_an_unidentified_glued_digit_title_is_looked_up_again(db_session, monkeypatch):
    user = _trophy_user(db_session)
    user.twitch_client_id, user.twitch_client_secret = "cid", "sec"
    _seed_platforms(db_session)
    db_session.query(models.Platform).filter_by(name="PS3").one().igdb_id = 9
    cand = psn._upsert_review_candidate(
        db_session,
        user,
        {"npCommunicationId": "NPWR0LBP_00", "name": "LittleBigPlanet2", "platform": "PS3", "sources": ["titles"]},
        "title_fix",
    )
    cand.proposal_status = "none"
    cand.raw_data = {**(cand.raw_data or {}), "proposalVersion": psn._PROPOSAL_VERSION}
    db_session.commit()
    seen = []

    def search(term, ids):
        seen.append(term)
        return (
            [{"id": 2, "name": "LittleBigPlanet 2", "platform_ids": [9], "game_type": 0, "slug": "lbp2"}]
            if term == "LittleBigPlanet 2"
            else []
        )

    monkeypatch.setattr(psn, "_igdb_search_adapter", lambda *a, **k: search)
    psn.fill_review_proposals(db_session, user, store_sleep=0)
    assert "LittleBigPlanet 2" in seen
    assert cand.proposed_igdb_id == 2 and cand.proposed_title == "LittleBigPlanet 2"


def test_the_concept_path_refuses_a_different_game(db_session, monkeypatch):
    """Sony files "Uncharted: The Lost Legacy" under Uncharted 4's store
    concept, and IGDB maps that concept to Uncharted 4. An identity link is
    still not licence to rename one game to another: the hit has to be a
    fuller name for ours, judged by the name it was found under when it was
    folded onto a parent. Otherwise the row falls through to the search."""
    from backend import igdb

    user = models.User(name="u", username="u", password_hash="x", api_token="utok", twitch_client_id="cid", twitch_client_secret="sec")
    db_session.add(user)
    db_session.commit()
    uc4 = {
        "id": 7331,
        "name": "Uncharted 4: A Thief's End",
        "slug": "uncharted-4",
        "platform_ids": [48],
        "game_type": 0,
        "released": "2016-05-10",
    }
    monkeypatch.setattr(igdb, "lookup_by_ps_concept", lambda cid, sec, concept: uc4)
    assert psn._proposal_by_concept(user, {"name": "Uncharted: The Lost Legacy", "conceptId": 205354}, [48]) is None
    # The game itself, under the same concept, still matches outright.
    assert psn._proposal_by_concept(user, {"name": "Uncharted 4: A Thief's End", "conceptId": 205354}, [48])["proposed_igdb_id"] == 7331

    # A bundle folded onto its parent is judged by the bundle's name: Shovel
    # Knight: Treasure Trove IS Shovel Knight, and the shorter name stands.
    trove = {
        "id": 9,
        "name": "Shovel Knight: Treasure Trove",
        "slug": "trove",
        "platform_ids": [48],
        "game_type": 3,
        "version_parent": {"id": 8, "name": "Shovel Knight", "slug": "shovel-knight", "first_release_date": 1403740800},
    }
    monkeypatch.setattr(igdb, "lookup_by_ps_concept", lambda cid, sec, concept: trove)
    p = psn._proposal_by_concept(user, {"name": "Shovel Knight: Treasure Trove", "conceptId": 203974}, [48])
    assert p["proposed_igdb_id"] == 8 and p["proposed_title"] == "Shovel Knight"


def _confirm_with_art(client, db_session, ext_id, name, art_for=None, hero="https://sgdb.example/hero.png"):
    _seed_platforms(db_session)
    token = _signup_and_login(client)
    user = db_session.query(models.User).filter_by(api_token=token).first()
    user.psn_npsso, user.psn_online_id = "n" * 64, "dude"
    db_session.commit()
    item = {"npCommunicationId": ext_id, "name": name, "displayName": name, "platform": "PS4", "sources": ["titles"]}
    _seed_review(db_session, user, [item])
    cand = db_session.query(models.PsnReviewCandidate).filter_by(external_id=ext_id).one()
    cand.thumbnail_url, cand.hero_url, cand.logo_url = "https://sgdb.example/grid.png", hero, "https://sgdb.example/logo.png"
    if art_for:
        cand.raw_data = {**(cand.raw_data or {}), "artForTitle": art_for}
    db_session.commit()
    return user


def _entry_art(db_session, ext_id):
    rel = db_session.query(models.GameRelease).filter_by(source="psn", external_id=ext_id).one()
    entry = db_session.query(models.UserLibraryEntry).filter_by(release_id=rel.id).one()
    db_session.refresh(entry)
    return entry, {ua.artwork_type: ua.url for ua in entry.user_artwork}


def test_psn_confirm_carries_the_review_rows_art_to_the_entry(client, db_session):
    """The review row already shows SGDB art for the game; confirming used to
    drop it, so the entry landed in the library bare until the next sync."""
    _confirm_with_art(client, db_session, "NPWR_ART_00", "Art Game", art_for="Art Game")
    r = client.post("/tools/psn-review/NPWR_ART_00/confirm", data={"platforms": ["PS4"]})
    assert r.status_code == 200
    _entry, art = _entry_art(db_session, "NPWR_ART_00")
    assert art == {
        "cover_h": "https://sgdb.example/grid.png",
        "hero": "https://sgdb.example/hero.png",
        "logo": "https://sgdb.example/logo.png",
    }


def test_psn_confirm_skips_art_fetched_under_another_name(client, db_session):
    """Art found for the row's old name is another game's art."""
    _confirm_with_art(client, db_session, "NPWR_ART_01", "Batman: The Telltale Series", art_for="Batman")
    client.post("/tools/psn-review/NPWR_ART_01/confirm", data={"platforms": ["PS4"]})
    assert _entry_art(db_session, "NPWR_ART_01")[1] == {}


def test_psn_confirm_keeps_a_hero_stand_in_out_of_the_cover(client, db_session):
    """A row with no wide grid uses its hero as the thumbnail; that's not a cover."""
    user = _confirm_with_art(client, db_session, "NPWR_ART_02", "Big Sky", hero="https://sgdb.example/grid.png")
    del user
    client.post("/tools/psn-review/NPWR_ART_02/confirm", data={"platforms": ["PS4"]})
    art = _entry_art(db_session, "NPWR_ART_02")[1]
    assert "cover_h" not in art and art["hero"] == "https://sgdb.example/grid.png"


def test_psn_carry_never_overwrites_art_the_entry_has(db_session):
    from backend.psn import _carry_review_art

    _seed_platforms(db_session)
    user = models.User(name="carry", username="carry", api_token="c" * 20)
    db_session.add(user)
    db_session.flush()
    pid = models.resolve_platform_id(db_session, "PS4")
    assert pid is not None
    game = models.Game(title="Kept")
    db_session.add(game)
    db_session.flush()
    rel = models.GameRelease(game_id=game.id, platform="PS4", platform_id=pid, source="psn", external_id="NPWR_ART_03")
    db_session.add(rel)
    db_session.flush()
    entry = models.UserLibraryEntry(user_id=user.id, release_id=rel.id, import_source="psn")
    db_session.add(entry)
    db_session.flush()
    db_session.add(
        models.UserArtwork(user_id=user.id, entry_id=entry.id, artwork_type="hero", source="sgdb", url="https://picked/hero.png")
    )
    db_session.commit()
    db_session.refresh(entry)

    class Cand:
        raw_data = {}
        thumbnail_url, hero_url, logo_url = "https://r/grid.png", "https://r/hero.png", None

    item = {"npCommunicationId": "NPWR_ART_03", "name": "Kept", "displayName": "Kept"}
    assert _carry_review_art(db_session, user, Cand(), item, pid) == 1
    db_session.commit()
    db_session.refresh(entry)
    assert {ua.artwork_type: ua.url for ua in entry.user_artwork} == {"hero": "https://picked/hero.png", "cover_h": "https://r/grid.png"}


def test_resync_keeps_the_name_confirmed_in_review(client, db_session):
    """A sync re-imports every decided row to refresh it -- and re-derived the
    title from Sony's raw item, so IGDB's name (or a typed one) reverted to
    Sony's on every sync. The entry is still found by id and platform and
    refreshed; only its name is left alone. Sony's name stays in raw_data."""
    _seed_platforms(db_session)
    token = _signup_and_login(client)
    user = db_session.query(models.User).filter_by(api_token=token).first()
    user.psn_npsso, user.psn_online_id = "n" * 64, "dude"
    db_session.commit()
    sony = {"npCommunicationId": "CUSA05332_00", "name": "Batman", "displayName": "Batman", "platform": "PS4", "sources": ["titles"]}
    _seed_review(db_session, user, [sony], kind="title_fix")
    cand = db_session.query(models.PsnReviewCandidate).filter_by(external_id="CUSA05332_00").one()
    cand.proposed_title, cand.proposed_igdb_id, cand.proposal_status = "Batman: The Telltale Series", 14746, "pending"
    db_session.commit()
    assert client.post("/tools/psn-review/CUSA05332_00/confirm", data={"platforms": ["PS4"]}).status_code == 200

    rel = db_session.query(models.GameRelease).filter_by(source="psn", external_id="CUSA05332_00").one()
    assert rel.game.title == "Batman: The Telltale Series"

    psn.import_merged(db_session, user, [{**sony, "playDuration": "PT5H0M0S"}])
    db_session.expire_all()
    rel = db_session.query(models.GameRelease).filter_by(source="psn", external_id="CUSA05332_00").one()
    entry = db_session.query(models.UserLibraryEntry).filter_by(release_id=rel.id).one()
    assert rel.game.title == "Batman: The Telltale Series", "a sync must not put Sony's name back"
    assert entry.playtime_minutes == 300, "but it still refreshes the entry"
    assert rel.raw_data["displayName"] == "Batman", "and Sony's name stays on record"


def test_review_row_labels_media_apps_and_shows_a_members_match(client, db_session):
    """A group with one IGDB-matched record showed the other record's "No
    IGDB match" (THPS 1 + 2: PS5 matched by id, PS4 not), and a media app
    read as a failed match rather than what it is."""
    _seed_platforms(db_session)
    token = _signup_and_login(client)
    user = db_session.query(models.User).filter_by(api_token=token).first()
    user.psn_npsso, user.psn_online_id = "n" * 64, "dude"
    db_session.commit()
    name = "Tony Hawk's Pro Skater 1 + 2"
    ps4 = {
        "titleId": "CUSA17922_00",
        "name": name,
        "displayName": name,
        "platform": "PS4",
        "sources": ["purchased"],
        "normalizedName": "tonyhawksproskater12",
    }
    ps5 = {
        "titleId": "PPSA02176_00",
        "name": name,
        "displayName": name,
        "platform": "PS5",
        "sources": ["purchased"],
        "normalizedName": "tonyhawksproskater12",
    }
    _seed_review(db_session, user, [ps4, ps5], kind="title_fix")
    _seed_review(
        db_session,
        user,
        [
            {
                "titleId": "PPSA01280_00",
                "name": "Share Factory Studio",
                "displayName": "Share Factory Studio",
                "platform": "PS5",
                "sources": ["purchased"],
            }
        ],
        kind="media_app",
    )
    for c in db_session.query(models.PsnReviewCandidate).all():
        c.proposal_status = "none"
    five = db_session.query(models.PsnReviewCandidate).filter_by(external_id="PPSA02176_00").one()
    five.proposal_status, five.proposed_igdb_id = "matched", 133887
    db_session.commit()

    rows = psn.import_review_rows(db_session, user.id)
    thps = [r for r in rows if r["name"] == name]
    assert thps and all(r["proposed_igdb_id"] == 133887 for r in thps), [(r["key"], r.get("proposed_igdb_id")) for r in thps]

    r = client.get("/tools/psn-review", headers={"HX-Request": "true"})
    assert r.status_code == 200
    assert "Media app" in r.text
    share = r.text[r.text.index("Share Factory Studio") :][:1500]
    assert "No IGDB match" not in share


# --- #235: the PSN search profile, bundle purchases, brand prefixes, and a
# confirm that creates nothing -----------------------------------------------


def _bundle_hit(name="Amnesia: Collection", igdb_id=555):
    return {"id": igdb_id, "name": name, "platform_ids": [48], "game_type": 3, "slug": "amnesia-collection", "released": "2016-11-22"}


def test_a_purchase_may_match_a_bundle_but_a_trophy_set_may_not():
    """Sony saying you bought "Amnesia Collection" means the bundle IS the
    match. A trophy set always belongs to one game, so it still refuses."""
    search = lambda t, p: [_bundle_hit()]  # noqa: E731
    got = psn.build_proposal("Amnesia Collection", ["PS4"], [48], search, allow_bundles=True)
    assert got["proposed_igdb_id"] == 555 and got["exact"]
    assert psn.build_proposal("Amnesia Collection", ["PS4"], [48], search) is None


def test_a_full_page_with_nothing_usable_asks_for_the_next_one():
    """Cities: Skylines on PS4: the window filled with things that aren't the
    game, and the edition that is sat just past it."""
    asked = []
    noise = [{"id": i, "name": f"Unrelated Thing {i}", "platform_ids": [48], "game_type": 0} for i in range(10)]
    edition = {"id": 9066, "name": "Cities: Skylines", "platform_ids": [48], "game_type": 0}

    def search(term, ids, page=0):
        asked.append((term, page))
        return noise if page == 0 else [edition]

    got = psn.build_proposal("Cities: Skylines", ["PS4"], [48], search, page_size=10)
    assert got["proposed_igdb_id"] == 9066
    assert ("Cities: Skylines", 1) in asked
    # Without a page size (the default) nobody asks for a second page.
    asked.clear()
    assert psn.build_proposal("Cities: Skylines", ["PS4"], [48], search) is None
    assert all(page == 0 for _t, page in asked)
    # A page that held something usable is enough: no second page.
    asked.clear()
    psn.build_proposal("Cities: Skylines", ["PS4"], [48], lambda t, i, page=0: asked.append(page) or [edition], page_size=10)
    assert 1 not in asked


def test_a_leading_brand_is_dropped_only_when_it_is_the_one_difference():
    """ "Disney Epic Mickey: Rebrushed" is "Epic Mickey: Rebrushed" on IGDB."""
    rebrushed = {"id": 1, "name": "Epic Mickey: Rebrushed", "platform_ids": [48], "game_type": 8}

    def search(term, ids):
        return [rebrushed] if term == "Epic Mickey: Rebrushed" else []

    got = psn.build_proposal("Disney Epic Mickey: Rebrushed", ["PS4"], [48], search)
    assert got["proposed_title"] == "Epic Mickey: Rebrushed" and got["proposed_igdb_id"] == 1
    # A different game under the remainder is not accepted.
    other = {"id": 2, "name": "Epic Mickey 2: The Power of Two", "platform_ids": [48], "game_type": 0}
    assert psn.build_proposal("Disney Epic Mickey: Rebrushed", ["PS4"], [48], lambda t, i: [other] if t.startswith("Epic") else []) is None
    # No brand, no retry.
    assert psn.build_proposal("Epic Mickey: Rebrushed", ["PS4"], [48], lambda t, i: []) is None
    for name, rest in [
        ("Marvel's Spider-Man", "Spider-Man"),
        ("Tom Clancy's The Division", "The Division"),
        ("Sid Meier's Civilization VI", "Civilization VI"),
        ("Disney•Pixar Cars", "Cars"),
    ]:
        m = psn._BRAND_PREFIX_RE.match(name)
        assert m and name[m.end() :] == rest, name
    assert psn._BRAND_PREFIX_RE.match("Disneyland Adventures") is None


def test_a_former_title_igdb_records_matches_and_proposes_the_current_name():
    """IGDB renamed "Fall Guys: Ultimate Knockout" to "Fall Guys" and keeps the
    old name as an alternative; Sony still sells it under the old one."""
    alt_names = ["Fall Guys: Ultimate Knockout", "糖豆人"]
    fall_guys = {"id": 7, "name": "Fall Guys", "platform_ids": [48], "game_type": 0, "alt_names": alt_names}
    got = psn.build_proposal("Fall Guys: Ultimate Knockout", ["PS4"], [48], lambda t, i: [fall_guys])
    assert got and got["proposed_igdb_id"] == 7 and got["proposed_title"] == "Fall Guys" and got["exact"]
    # Without the alternative the shorter name is still refused, as before.
    plain = {k: v for k, v in fall_guys.items() if k != "alt_names"}
    assert psn.build_proposal("Fall Guys: Ultimate Knockout", ["PS4"], [48], lambda t, i: [plain]) is None
    # A game matching under its real name beats another game's alias, in
    # either order.
    real = {"id": 1, "name": "Batman", "platform_ids": [9], "game_type": 0}
    alias = {"id": 2, "name": "Batman: Arkham Asylum", "platform_ids": [9], "game_type": 0, "alt_names": ["Batman"]}
    for hits in ([alias, real], [real, alias]):
        assert psn.build_proposal("Batman", ["PS3"], [9], lambda t, i, h=hits: h)["proposed_igdb_id"] == 1


def test_the_psn_search_asks_igdb_for_alternative_names(monkeypatch):
    from backend import igdb

    sent = []

    class _Resp:
        def raise_for_status(self):
            pass

        def json(self):
            alias = {"id": 1, "name": "Fall Guys: Ultimate Knockout"}
            return [{"id": 7, "name": "Fall Guys", "platforms": [48], "alternative_names": [alias]}]

    monkeypatch.setattr(igdb, "get_token", lambda *a: "t")
    monkeypatch.setattr(igdb.httpx, "post", lambda url, **k: sent.append(k["content"]) or _Resp())
    hits = psn._igdb_search_adapter("cid", "sec")("Fall Guys: Ultimate Knockout", [48])
    assert "alternative_names.name" in sent[0]
    assert hits[0]["alt_names"] == ["Fall Guys: Ultimate Knockout"]


def test_the_psn_search_leaves_out_dlc_types_and_can_page(monkeypatch):
    from backend import igdb

    sent = []

    class _Resp:
        def raise_for_status(self):
            pass

        def json(self):
            return []

    monkeypatch.setattr(igdb, "get_token", lambda *a: "t")
    monkeypatch.setattr(igdb.httpx, "post", lambda url, **k: sent.append(k["content"]) or _Resp())
    search = psn._igdb_search_adapter("cid", "sec")
    search("Cities: Skylines", [48])
    search("Cities: Skylines", [48], page=1)
    assert "where platforms=(48) & game_type != (1,2,5,7,14);" in sent[0]
    assert "limit 10;" in sent[0] and "offset" not in sent[0]
    assert sent[1].endswith("limit 10; offset 10;")


def test_unmatched_rows_are_looked_up_again_once_and_a_bundle_lists_its_games(db_session, monkeypatch):
    user = _prop_user(db_session, "u-bundle")
    db_session.add(models.Platform(name="PlayStation 4", display_name="PS4", igdb_id=48))
    stamped = {"platform": "PS4", "proposalVersion": psn._PROPOSAL_VERSION}
    purchase = _cand(db_session, user, "CUSA05882_00", "Amnesia Collection", proposal_status="none", platform="PS4")
    purchase.raw_data = {**stamped, "storeTitle": "Amnesia: Collection"}
    trophies = _cand(db_session, user, "NPWR99999_00", "Amnesia Collection", proposal_status="none", platform="PS4")
    trophies.raw_data = dict(stamped)
    db_session.commit()

    monkeypatch.setattr(psn, "_PAGE_SLEEP_S", 0)
    monkeypatch.setattr(psn, "_igdb_search_adapter", lambda *a: lambda t, p, page=0: [_bundle_hit()])
    monkeypatch.setattr(psn, "_bundle_contents", lambda u, bid: ["Amnesia: The Dark Descent", "Amnesia: A Machine for Pigs"])
    out = psn.fill_review_proposals(db_session, user, store_sleep=0)
    assert out["checked"] == 2

    db_session.refresh(purchase)
    db_session.refresh(trophies)
    assert purchase.proposed_igdb_id == 555
    assert purchase.raw_data["igdbMeta"]["contains"] == ["Amnesia: The Dark Descent", "Amnesia: A Machine for Pigs"]
    # The trophy set still refuses the bundle.
    assert trophies.proposal_status == "none" and trophies.proposed_igdb_id is None
    assert trophies.raw_data["searchProfile"] == psn._SEARCH_PROFILE
    # Once: the next sync spends nothing on the row that still has no match.
    assert psn.fill_review_proposals(db_session, user, store_sleep=0)["checked"] == 0
    facts = psn._igdb_facts(purchase.raw_data or {})
    assert facts["type"] == "Bundle" and facts["contains"][0]["name"] == "Amnesia: The Dark Descent"
    # Bare names, as rows matched before the type was fetched stored them,
    # all count as games.
    assert facts["contains_label"] == "2 games"


def test_a_bundles_dlc_hang_under_their_game_and_are_counted_apart():
    """IGDB counts DLC as games: the Handsome Collection came back as "14
    games". Each DLC goes under its own game without that game's prefix, and
    the count splits them."""
    bl2, tps = 1, 2
    contains = [
        {"id": bl2, "name": "Borderlands 2", "game_type": 0},
        {"id": 10, "name": "Borderlands 2: Captain Scarlett and Her Pirate's Booty", "game_type": 1, "parent": bl2},
        {"id": 11, "name": "Borderlands 2: Tiny Tina's Assault on Dragon Keep", "game_type": 2, "parent": bl2},
        {"id": tps, "name": "Borderlands: The Pre-Sequel", "game_type": 0},
        {"id": 12, "name": "Borderlands: The Pre-Sequel - Claptastic Voyage", "game_type": 1, "parent": tps},
        {"id": 13, "name": "Some Other Game: Lone Pack", "game_type": 1, "parent": 999},
    ]
    tree = psn._bundle_tree(contains)
    assert tree["contains_label"] == "2 games + 4 DLC"
    names = [(g["name"], g["dlc"], g["addon"]) for g in tree["contains"]]
    assert names == [
        ("Borderlands 2", ["Captain Scarlett and Her Pirate's Booty", "Tiny Tina's Assault on Dragon Keep"], False),
        ("Borderlands: The Pre-Sequel", ["Claptastic Voyage"], False),
        # Its game isn't in the bundle: kept at the top, flagged, name whole.
        ("Some Other Game: Lone Pack", [], True),
    ]


def test_a_matched_bundle_stored_as_bare_names_has_its_list_refetched_once(db_session, monkeypatch):
    """Rows matched before the type was fetched would show their DLC as games
    until re-proposed, which nothing does for a settled row. The re-check
    refreshes just the list, once."""
    user = _prop_user(db_session, "u-bundle-refresh")
    row = _cand(db_session, user, "CUSA02077_00", "Borderlands: The Handsome Collection", proposal_status="accepted", platform="PS4")
    row.proposed_igdb_id = 777
    row.raw_data = {
        "platform": "PS4",
        "proposalVersion": psn._PROPOSAL_VERSION,
        "searchProfile": psn._SEARCH_PROFILE,
        "igdbMeta": {"slug": "bl-hc", "year": "2015", "game_type": 3, "contains": ["Borderlands 2", "Borderlands 2: Some DLC"]},
    }
    db_session.commit()

    calls = []
    fresh = [
        {"id": 1, "name": "Borderlands 2", "game_type": 0, "parent": None},
        {"id": 2, "name": "Borderlands 2: Some DLC", "game_type": 1, "parent": 1},
    ]
    monkeypatch.setattr(psn, "_PAGE_SLEEP_S", 0)
    monkeypatch.setattr(psn, "_igdb_search_adapter", lambda *a: lambda t, p, page=0: [])
    monkeypatch.setattr(psn, "_bundle_contents", lambda u, bid: calls.append(bid) or fresh)

    out = psn.fill_review_proposals(db_session, user, store_sleep=0)
    assert out["checked"] == 0 and out["bundles_refreshed"] == 1 and calls == [777]
    db_session.refresh(row)
    assert row.raw_data["igdbMeta"]["contains"] == fresh
    assert row.raw_data["igdbMeta"]["slug"] == "bl-hc", "only the list changes"
    assert psn._igdb_facts(row.raw_data or {})["contains_label"] == "1 game + 1 DLC"
    # Once: the list is no longer bare names.
    assert psn.fill_review_proposals(db_session, user, store_sleep=0)["bundles_refreshed"] == 0
    assert calls == [777]


def test_a_bundle_row_nests_its_dlc_and_counts_them_apart(client, db_session):
    _seed_platforms(db_session)
    token = _signup_and_login(client)
    user = db_session.query(models.User).filter_by(api_token=token).first()
    db_session.add(
        models.PsnReviewCandidate(
            user_id=user.id,
            external_id="CUSA02077_00",
            title="Borderlands: The Handsome Collection",
            kind="title_fix",
            status="pending",
            raw_data={
                "platform": "PS4",
                "igdbMeta": {
                    "year": "2015",
                    "game_type": 3,
                    "contains": [
                        {"id": 1, "name": "Borderlands 2", "game_type": 0},
                        {"id": 10, "name": "Borderlands 2: Mr. Torgue's Campaign of Carnage", "game_type": 1, "parent": 1},
                    ],
                },
            },
            proposed_igdb_id=777,
            proposal_status="accepted",
        )
    )
    db_session.commit()

    body = client.get("/tools/psn-review", headers={"HX-Request": "true"}).text
    assert "1 game + 1 DLC" in body
    assert '<ul class="cgt-psn-contains"><li>Mr. Torgue&#39;s Campaign of Carnage</li></ul>' in body


def test_a_bundle_row_lists_its_games_behind_an_igdb_pill_and_its_playstation_name_on_hover(client, db_session):
    _seed_platforms(db_session)
    token = _signup_and_login(client)
    user = db_session.query(models.User).filter_by(api_token=token).first()
    db_session.add(
        models.PsnReviewCandidate(
            user_id=user.id,
            external_id="CUSA05882_00",
            title="Amnesia Collection",
            kind="title_fix",
            status="pending",
            raw_data={
                "platform": "PS4",
                "igdbMeta": {"year": "2015", "game_type": 3, "contains": ["Amnesia: The Dark Descent", "Amnesia: Justine"]},
            },
            proposed_title="Amnesia: Collection",
            proposed_igdb_id=555,
            proposal_status="pending",
        )
    )
    db_session.commit()

    body = client.get("/tools/psn-review", headers={"HX-Request": "true"}).text
    # The count is a pill in the IGDB chip's colour, the list under it.
    assert 'class="cgt-expander tag-igdb"' in body
    assert "2 games" in body and "<li>Amnesia: Justine</li>" in body
    # A Renamed chip right after the IGDB chip carries PlayStation's name in
    # its hover box; the title itself is IGDB's, plain, and nothing is struck
    # through on the meta line.
    title = body[body.index('class="cgt-psn-row-title"') :]
    title = title[: title.index("cgt-psn-row-meta")]
    assert title.index("tag-igdb") < title.index("tag-renamed")
    assert "PlayStation name</span>Amnesia Collection" in title
    assert '<span class="cgt-import-title">Amnesia: Collection</span>' in title
    assert "cgt-psn-proposed" not in body
    assert "line-through" not in body


def test_confirming_a_bundle_match_creates_a_collection(db_session):
    _seed_platforms(db_session)
    user = _user(db_session, "bundle")
    name = "Overcooked! All You Can Eat"
    item = {"titleId": "PPSA01529_00", "name": name, "displayName": name, "platform": "PS5", "sources": ["purchased"]}
    _seed_review(db_session, user, [item], kind="title_fix")
    cand = db_session.query(models.PsnReviewCandidate).filter_by(external_id="PPSA01529_00").one()
    cand.proposal_status, cand.proposed_igdb_id = "matched", 555
    cand.raw_data = {**(cand.raw_data or {}), "igdbMeta": {"game_type": 3}}
    db_session.commit()

    assert psn.confirm_entry_decision(db_session, user, "PPSA01529_00", ["PS5"])["created"] == 1
    game = db_session.query(models.Game).filter_by(igdb_id=555).one()
    assert game.is_collection


@pytest.mark.parametrize("by_hand", [True, False])
def test_a_bundle_match_keeps_a_collection_flag_set_by_hand(db_session, by_hand):
    _seed_platforms(db_session)
    user = _user(db_session, "bundle-hand")
    game = models.Game(title="Overcooked!", igdb_id=555, is_collection=False, is_collection_user_set=by_hand)
    db_session.add(game)
    db_session.commit()
    ps5 = models.resolve_platform_id(db_session, "PS5")
    assert ps5 is not None
    item = {"titleId": "PPSA01529_00", "name": "Overcooked!", "displayName": "Overcooked!", "platform": "PS5"}
    assert psn._import_one(db_session, user, {**item, "igdbId": 555, "igdbBundle": True}, ps5) == "added"
    assert game.is_collection is not by_hand


def test_a_confirm_that_creates_nothing_leaves_the_row_in_the_queue(client, db_session):
    """Sam & Max: every episode set resolves to the season's IGDB id. Once one
    has PS3, the next creates nothing -- and was marked confirmed anyway."""
    from backend.test_pages import _signup_and_login

    _seed_platforms(db_session)
    token = _signup_and_login(client)
    user = db_session.query(models.User).filter_by(api_token=token).first()
    ps3 = models.resolve_platform_id(db_session, "PS3")
    assert ps3 is not None
    season = {"npCommunicationId": "NPWR01104_00", "name": "Season", "displayName": "Season", "platform": "PS3", "igdbId": 9534}
    assert psn._import_one(db_session, user, season, ps3) == "added"
    db_session.commit()
    episode: dict = {"npCommunicationId": "NPWR01220_00", "name": "Episode 2", "displayName": "Episode 2", "platform": "PS3"}
    episode["sources"] = ["titles"]
    _seed_review(db_session, user, [episode])
    cand = db_session.query(models.PsnReviewCandidate).filter_by(external_id="NPWR01220_00").one()
    cand.proposal_status, cand.proposed_igdb_id = "matched", 9534
    db_session.commit()

    with pytest.raises(psn.ConfirmCreatedNothing):
        psn.confirm_entry_decision(db_session, user, "NPWR01220_00", ["PS3"])
    db_session.refresh(cand)
    assert cand.status == "pending"

    r = client.post("/tools/psn-review/NPWR01220_00/confirm", data={"platforms": ["PS3"]})
    assert r.status_code == 409 and "stays in the queue" in r.text
    db_session.refresh(cand)
    assert cand.status == "pending"


# ─── a trophy list shared by two games (#242) ───────────────────────────────

_CROWN_SET = {
    "npCommunicationId": "NPWR03852_00",
    "trophyTitleName": "Dragon's Crown",
    "trophyTitlePlatform": "PS3,PSVITA,PS4",
    "npServiceName": "trophy",
    "progress": 100,
    "definedTrophies": {"bronze": 38, "silver": 7, "gold": 3, "platinum": 1},
    "earnedTrophies": {"bronze": 38, "silver": 7, "gold": 3, "platinum": 1},
    "lastUpdatedDateTime": "2013-10-04T08:50:12Z",
}
_CROWN_PRO = {"titleId": "CUSA10454_00", "name": "Dragon's Crown Pro", "platform": "PS4"}
_CROWN_PRO_PLAYED = {"titleId": "CUSA10454_00", "name": "Dragon's Crown Pro", "category": "ps4_game", "playDuration": "PT3M54S"}


def test_title_sets_are_asked_for_in_fives_and_a_refused_batch_one_by_one(monkeypatch):
    """One ID Sony doesn't know refuses its whole batch; the rest still count."""
    monkeypatch.setattr(psn, "_PAGE_SLEEP_S", 0)
    asked = []

    def fake(token, url, params=None):
        ids = (params or {})["npTitleIds"].split(",")
        asked.append(ids)
        if "T6" in ids:
            raise httpx.HTTPStatusError("no", request=httpx.Request("GET", url), response=httpx.Response(404))
        return {"titles": [{"npTitleId": t, "trophyTitles": [] if t == "T2" else [{"npCommunicationId": f"NPWR_{t}"}]} for t in ids]}

    monkeypatch.setattr(psn, "_bearer_get", fake)
    got = psn._fetch_title_sets("tok", "acct", [f"T{i}" for i in range(1, 9)])
    assert asked == [["T1", "T2", "T3", "T4", "T5"], ["T6", "T7", "T8"], ["T6"], ["T7"], ["T8"]]
    # T2 has no set, T6 isn't known: both simply absent.
    assert sorted(got) == ["T1", "T3", "T4", "T5", "T7", "T8"] and got["T7"] == "NPWR_T7"
    assert psn._fetch_title_sets("tok", "acct", []) == {}


def test_a_rate_limited_title_set_lookup_stops_and_keeps_what_it_has(monkeypatch):
    monkeypatch.setattr(psn, "_PAGE_SLEEP_S", 0)
    calls = []

    def fake(token, url, params=None):
        calls.append(params)
        if len(calls) > 1:
            raise httpx.HTTPStatusError("slow down", request=httpx.Request("GET", url), response=httpx.Response(429))
        return {"titles": [{"npTitleId": "T1", "trophyTitles": [{"npCommunicationId": "NPWR1"}]}]}

    monkeypatch.setattr(psn, "_bearer_get", fake)
    assert psn._fetch_title_sets("tok", "acct", [f"T{i}" for i in range(1, 16)]) == {"T1": "NPWR1"}
    assert len(calls) == 2


def test_a_rerelease_on_the_originals_trophy_list_shows_its_trophies_too(db_session, monkeypatch, tmp_path):
    """Dragon's Crown Pro earns on "Dragon's Crown", so a join by name left it
    showing "—" beside a platinum. Sony's own title lookup links them: two
    games, two entries, one set, and an entry imported before the link is
    repaired by the next sync."""
    from backend import achievements

    _seed_platforms(db_session)
    monkeypatch.setattr(psn, "DATA_DIR", str(tmp_path))
    user = _trophy_user(db_session)
    _stub_crawl(monkeypatch, purchased=[dict(_CROWN_PRO)], titles_=[_CROWN_SET], played=[dict(_CROWN_PRO_PLAYED)])
    asked = []
    answer: dict[str, str] = {}
    monkeypatch.setattr(psn, "_fetch_title_sets", lambda tok, acct, ids: asked.append(ids) or dict(answer))

    # Before the link: Pro is imported bare, the set confirmed as the original.
    psn.sync_library(db_session, user)
    psn.confirm_entry_decision(db_session, user, "NPWR03852_00", ["PS3"])
    pro = db_session.query(models.GameRelease).filter_by(external_id="CUSA10454_00").one()
    original = db_session.query(models.GameRelease).filter_by(external_id="NPWR03852_00").one()
    assert asked == [["CUSA10454_00"]] and achievements.sets_of(pro) == []

    answer["CUSA10454_00"] = "NPWR03852_00"
    psn.sync_library(db_session, user)
    db_session.expire_all()
    key = ("psn", "NPWR03852_00")
    assert achievements.sets_of(pro) == achievements.sets_of(original) == [key]
    assert achievements.trophy_item_of(pro)["earnedTrophies"]["platinum"] == 1
    # Still two games, and the account still has the one set.
    assert pro.game_id != original.game_id and not (pro.raw_data or {}).get("npCommunicationId")
    assert db_session.query(models.UserAchievementSet).filter_by(user_id=user.id).count() == 1
    # A recent unlock links to the game the set is named for.
    assert [e.release_id for e in achievements.owners(db_session, user.id, {key})[key]] == [original.id, pro.id]

    # A later sync whose lookup got no answer doesn't take the link away.
    answer.clear()
    psn.sync_library(db_session, user)
    db_session.expire_all()
    assert achievements.sets_of(pro) == [key]


def test_a_review_row_shows_the_trophies_of_the_list_it_shares(db_session):
    """The row that started it: "—" on a game whose list is platinumed. The
    two stay separate rows, since one list doesn't make them one game."""
    _seed_platforms(db_session)
    user = _user(db_session, "shared")
    merged = psn.merge_library([dict(_CROWN_PRO)], [_CROWN_SET], [dict(_CROWN_PRO_PLAYED)])["merged"]
    assert psn.link_shared_sets(merged, {"CUSA10454_00": "NPWR03852_00"}, [_CROWN_SET]) == 1
    _seed_review(db_session, user, merged)

    rows = {r["key"]: r for r in psn.import_review_rows(db_session, user.id)}
    assert set(rows) == {"CUSA10454_00", "NPWR03852_00"}
    pro = rows["CUSA10454_00"]
    assert (pro["trophy_earned"], pro["trophy_defined"], pro["trophy_progress"]) == (49, 49, 100)
    assert pro["trophy_tiers"][0] == {"tier": "platinum", "earned": 1, "defined": 1}
    assert {i["key"]: i["progress"] for i in psn.review_row_index(db_session, user.id)}["CUSA10454_00"] == 100

    # A refresh without the lookup's answer keeps it.
    psn._upsert_review_candidate(db_session, user, {k: v for k, v in merged[0].items() if k != psn.PC_SET_KEY}, "title_fix")
    db_session.commit()
    assert {r["key"]: r["trophy_earned"] for r in psn.import_review_rows(db_session, user.id)}["CUSA10454_00"] == 49


def test_only_launched_games_without_a_set_are_looked_up():
    """Sony only answers for games the account has launched, so the hundreds
    of unplayed purchases aren't worth asking about."""
    merged = [
        {"titleId": "CUSA_PLAYED_00"},
        {"titleId": "CUSA_UNPLAYED_00"},
        {"titleId": "CUSA_HAS_SET_00", "npCommunicationId": "NPWR1"},
        {"npCommunicationId": "NPWR2"},
    ]
    played = [{"titleId": "CUSA_PLAYED_00"}, {"titleId": "CUSA_HAS_SET_00"}, {"titleId": None}]
    assert psn._titles_missing_a_set(merged, played) == ["CUSA_PLAYED_00"]
