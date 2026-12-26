# pyright: reportOptionalSubscript=false, reportOptionalMemberAccess=false
import datetime
from unittest.mock import MagicMock, patch

import httpx
import pytest

from backend import models, steam


def _signup_and_login(client, username="testuser", password="testpass"):
    client.post("/signup", data={"username": username, "password": password, "password_confirm": password})
    r = client.post("/login", data={"username": username, "password": password}, follow_redirects=False)
    client.cookies.set("session", r.cookies["session"])
    return r.cookies["session"]


def _setup_steam_connected(client, db_session, api_key="FAKEKEY", steam_id="76561197960287930"):
    """Test helper: sign up + log in + set Steam credentials and identity to a
    "fully connected" state. SteamID is set directly on the User row because
    after the OpenID rework, the credentials form doesn't accept it."""
    _signup_and_login(client)
    client.post("/integrations/steam/credentials", data={"steam_api_key": api_key})
    user = db_session.query(models.User).first()
    user.steam_id64 = steam_id
    db_session.commit()
    return user


def test_integrations_hub_redirects_to_tools(client):
    """The old hub's action cards moved to /tools; the URL redirects there."""
    _signup_and_login(client)
    r = client.get("/integrations", follow_redirects=False)
    assert r.status_code == 302
    assert r.headers["location"] == "/tools"


def test_tools_page_loads(client):
    _signup_and_login(client)
    r = client.get("/tools")
    assert r.status_code == 200
    assert b"Steam sync" in r.content
    assert b"Match review" in r.content
    assert b"Spreadsheet import" in r.content


def test_steam_page_loads(client):
    _signup_and_login(client)
    r = client.get("/integrations/steam")
    assert r.status_code == 200
    assert b"Steam API Key" in r.content


def test_save_steam_credentials(client, db_session):
    """Credentials form persists API key + cookies. SteamID is owned by the
    OpenID flow and is no longer accepted via this endpoint."""
    token = _signup_and_login(client)
    r = client.post(
        "/integrations/steam/credentials",
        data={"steam_api_key": "TESTAPIKEY123"},
    )
    assert r.status_code == 200
    assert b"saved" in r.content.lower()

    user = db_session.query(models.User).filter_by(api_token=token).first()
    db_session.refresh(user)
    assert user.steam_api_key == "TESTAPIKEY123"


def test_save_steam_credentials_clears_on_empty(client, db_session):
    """Saving empty values clears API key + cookies. SteamID survives —
    use the openid/forget endpoint to drop the sign-in itself."""
    token = _signup_and_login(client)
    # Pretend OpenID already populated SteamID — should survive a credentials clear.
    user = db_session.query(models.User).filter_by(api_token=token).first()
    user.steam_id64 = "76561197960287930"
    user.steam_api_key = "KEY"
    user.steam_session_id = "sess"
    user.steam_login_secure = "login"
    db_session.commit()

    client.post(
        "/integrations/steam/credentials",
        data={"steam_api_key": "", "steam_session_id": "", "steam_login_secure": ""},
    )
    db_session.refresh(user)
    assert user.steam_api_key is None
    assert user.steam_session_id is None
    assert user.steam_login_secure is None
    # SteamID untouched — only the openid/forget endpoint can drop it.
    assert user.steam_id64 == "76561197960287930"


def test_cookies_only_endpoint_saves_cookies_but_not_api_key(client, db_session):
    """POST /integrations/steam/cookies (desktop auto-recovery) updates the two
    cookie columns and must leave the API key alone — the recovery JS runs from
    whatever page the failure toast landed on and has no form to read it from."""
    token = _signup_and_login(client)
    user = db_session.query(models.User).filter_by(api_token=token).first()
    user.steam_api_key = "KEEP-ME"
    user.steam_session_id = "stale-sess"
    user.steam_login_secure = "stale-login"
    db_session.commit()

    r = client.post(
        "/integrations/steam/cookies",
        data={"steam_session_id": "fresh-sess", "steam_login_secure": "fresh-login"},
    )
    assert r.status_code == 200
    db_session.refresh(user)
    assert user.steam_session_id == "fresh-sess"
    assert user.steam_login_secure == "fresh-login"
    assert user.steam_api_key == "KEEP-ME"

    # Blank values are rejected rather than silently clearing credentials.
    r = client.post(
        "/integrations/steam/cookies",
        data={"steam_session_id": "  ", "steam_login_secure": ""},
    )
    assert r.status_code == 422
    db_session.refresh(user)
    assert user.steam_session_id == "fresh-sess"


def test_cookie_expiry_failure_tags_error_code_and_poll_carries_retry_metadata(client, db_session, monkeypatch):
    """A sync failing with SteamCookiesExpiredError must (1) tag the job with
    the machine-readable error_code and (2) surface data-error-code +
    data-retry-url on the poll's failure toast — the hooks the desktop shell's
    auto-recovery loop keys on. Plain ValueError failures must carry neither."""
    import asyncio

    from backend import jobs, steam
    from backend.integrations import _run_sync_job

    jobs.clear_all()
    _setup_steam_connected(client, db_session)
    user = db_session.query(models.User).first()
    user.steam_session_id = "sess"
    user.steam_login_secure = "login"
    db_session.commit()

    # _run_sync_job opens its own SessionLocal (bound to the real DB URL, not
    # the test engine) — patch it to the test session, and stop the runner's
    # finally-close from killing that session (same dance as the sync tests).
    db_session.close = lambda: None

    def _expired(db, u):
        raise steam.SteamCookiesExpiredError("Steam session cookies have expired — retry.")

    monkeypatch.setattr(steam, "sync_full_library", _expired)
    job = jobs.create(user_id=user.id, kind="steam_sync_full", label="Sync")
    with patch("backend.integrations.SessionLocal", return_value=db_session):
        asyncio.run(_run_sync_job(job.id, user.id, "steam_sync_full"))
    assert jobs.get(job.id).status == jobs.JobStatus.FAILED
    assert jobs.get(job.id).error_code == "steam_cookies_expired"

    r = client.get("/integrations/jobs/poll")
    assert r.status_code == 200
    assert 'data-error-code="steam_cookies_expired"' in r.text
    assert 'data-retry-url="/integrations/steam/sync-all"' in r.text

    # Generic failures don't grow recovery attributes.
    def _other(db, u):
        raise ValueError("something else broke")

    monkeypatch.setattr(steam, "sync_full_library", _other)
    job2 = jobs.create(user_id=user.id, kind="steam_sync_full", label="Sync")
    with patch("backend.integrations.SessionLocal", return_value=db_session):
        asyncio.run(_run_sync_job(job2.id, user.id, "steam_sync_full"))
    assert jobs.get(job2.id).error_code is None
    r2 = client.get("/integrations/jobs/poll")
    assert "something else broke" in r2.text
    assert "data-error-code" not in r2.text


def test_psn_page_loads(client):
    _signup_and_login(client)
    r = client.get("/integrations/psn")
    assert r.status_code == 200
    assert b"PlayStation Network" in r.content
    assert b"Sign in to PlayStation" in r.content, "not signed in: the one action is the desktop sign-in"


def test_save_psn_credentials_sets_captured_at_only_on_token_change(client, db_session):
    token = _signup_and_login(client)
    r = client.post(
        "/integrations/psn/credentials",
        data={"psn_online_id": "corrosivefrost", "psn_npsso": "a" * 64},
    )
    assert r.status_code == 200
    user = db_session.query(models.User).filter_by(api_token=token).first()
    db_session.refresh(user)
    assert user.psn_online_id == "corrosivefrost"
    assert user.psn_npsso == "a" * 64
    first_captured = user.psn_npsso_captured_at
    assert first_captured is not None

    # Re-saving the same token (e.g. editing only the online id) must not
    # move the captured_at freshness signal.
    client.post(
        "/integrations/psn/credentials",
        data={"psn_online_id": "newname", "psn_npsso": "a" * 64},
    )
    db_session.refresh(user)
    assert user.psn_online_id == "newname"
    assert user.psn_npsso_captured_at == first_captured

    # Clearing wipes token + timestamp.
    client.post("/integrations/psn/credentials", data={"psn_online_id": "", "psn_npsso": ""})
    db_session.refresh(user)
    assert user.psn_npsso is None
    assert user.psn_npsso_captured_at is None
    assert user.psn_online_id is None


def test_psn_test_token_paths(client, db_session):
    """No token → error; valid token → full exchange refreshes avatar (HX-Refresh);
    dead token → invalid/expired."""
    from backend import psn

    token = _signup_and_login(client)
    r = client.post("/integrations/psn/test-token")
    assert b"No NPSSO token saved" in r.content

    user = db_session.query(models.User).filter_by(api_token=token).first()
    user.psn_npsso = "x" * 64
    user.psn_online_id = "dude"
    db_session.commit()

    with patch("backend.psn._exchange_npsso", return_value="tok"), patch("backend.psn._whoami", return_value=("9", "dude", "a.png")):
        r = client.post("/integrations/psn/test-token")
    assert b"valid" in r.content
    assert r.headers.get("HX-Refresh") == "true"

    with patch("backend.psn._exchange_npsso", side_effect=psn.PsnNpssoExpiredError("dead")):
        r = client.post("/integrations/psn/test-token")
    assert b"invalid or expired" in r.content


def test_openid_forget_clears_identity_but_not_credentials(client, db_session):
    token = _signup_and_login(client)
    user = db_session.query(models.User).filter_by(api_token=token).first()
    user.steam_id64 = "76561197960287930"
    user.steam_persona_name = "corrosivefrost"
    user.steam_avatar_url = "https://avatars.example/x.jpg"
    user.steam_api_key = "KEEP-ME"
    db_session.commit()

    r = client.post("/integrations/steam/openid/forget")
    assert r.status_code == 200

    db_session.refresh(user)
    assert user.steam_id64 is None
    assert user.steam_persona_name is None
    assert user.steam_avatar_url is None
    # Credentials untouched
    assert user.steam_api_key == "KEEP-ME"


def test_sync_requires_credentials(client):
    _signup_and_login(client)
    r = client.post("/integrations/steam/sync")
    assert r.status_code == 422
    assert b"required" in r.content.lower()


def test_sync_kickoff_returns_started_toast_and_creates_job(client, db_session):
    """The POST returns immediately with a 'started' toast and a Job is registered.
    The actual sync mechanics are covered by test_run_sync_job_full below."""
    from backend import jobs

    jobs.clear_all()

    _setup_steam_connected(client, db_session)

    # Patch the sync function so even if the background task starts running, it doesn't
    # try to hit Steam. We're testing the kickoff response, not the sync itself.
    empty = {"checked": 0, "fetched": 0, "skipped": 0, "errored": 0, "earned": 0, "sets": 0, "no_achievements": 0}
    with (
        patch("backend.steam.sync_steam_library", return_value={"added": 0, "updated": 0, "total": 0}),
        patch("backend.steam_achievements.sync_achievements", return_value=empty),
    ):
        r = client.post("/integrations/steam/sync")

    assert r.status_code == 200
    assert b"started" in r.content.lower()

    # A job for this user should exist (may already have completed in the
    # background), and once the games sync has run, the achievement pass and
    # the import queue re-check it chains are jobs of their own (#136, #226).
    user = db_session.query(models.User).first()
    all_jobs = [j for j in jobs._jobs.values() if j.user_id == user.id]
    assert [j.kind for j in all_jobs][:1] == ["steam_sync_games"]
    assert {j.kind for j in all_jobs} <= {"steam_sync_games", "steam_achievements", "import_recheck"}


def test_sync_kickoff_rejects_concurrent_run(client, db_session):
    """If a sync is already active for the user, kickoff returns 409."""
    from backend import jobs

    jobs.clear_all()

    user = _setup_steam_connected(client, db_session)
    # Pretend a sync is already running
    jobs.create(user_id=user.id, kind="steam_sync_games")
    jobs.update(list(jobs._jobs.keys())[0], status=jobs.JobStatus.RUNNING)

    r = client.post("/integrations/steam/sync")
    assert r.status_code == 409
    assert b"already running" in r.content.lower()


def test_run_sync_job_full_imports_games_and_dlc(db_session):
    """End-to-end test of the background runner: mocks Steam, runs the async
    job directly, verifies the DB state and job completion message."""
    import asyncio

    from backend import jobs
    from backend.integrations import _run_sync_job

    jobs.clear_all()

    user = models.User(
        name="t",
        username="t",
        password_hash="x",
        api_token="tok",
        steam_api_key="FAKEKEY",
        steam_id64="76561197960287930",
        steam_session_id="sess",
        steam_login_secure="login",
    )
    db_session.add(user)
    db_session.commit()

    fake_games = [
        {"appid": 100, "name": "Game One", "playtime_forever": 0, "rtime_last_played": 0},
        {"appid": 200, "name": "Game Two", "playtime_forever": 60, "rtime_last_played": 0},
    ]
    fake_userdata = MagicMock()
    fake_userdata.json.return_value = {"rgOwnedApps": [100, 200, 300, 400]}
    fake_userdata.raise_for_status.return_value = None
    fake_app_names = {100: "Game One", 200: "Game Two", 300: "Game One - DLC", 400: "Game Two - DLC"}

    job = jobs.create(user_id=user.id, kind="steam_sync_full")

    with (
        patch("backend.steam.get_owned_games", return_value=fake_games),
        patch("backend.steam.httpx.get", return_value=fake_userdata),
        patch("backend.steam.get_app_list", return_value=fake_app_names),
        patch("backend.integrations.SessionLocal", return_value=db_session),
    ):
        # Stop SessionLocal-as-context-manager from closing our test session
        db_session.close = lambda: None
        asyncio.run(_run_sync_job(job.id, user.id, "steam_sync_full"))

    final = jobs.get(job.id)
    assert final.status == jobs.JobStatus.DONE
    # New format: "Steam sync complete\n+2 games · +2 DLC\n2 games · 2 DLC total"
    assert "Steam sync complete" in (final.message or "")
    assert "+2 games" in (final.message or "")
    assert "+2 DLC" in (final.message or "")

    # 2 games + 2 DLC = 4 library entries
    db_session.expire_all()
    assert db_session.query(models.UserLibraryEntry).count() == 4
    assert db_session.query(models.Game).filter_by(is_dlc=True).count() == 2


def test_run_sync_job_dlc_only(db_session):
    """DLC-only sync uses already-synced games as the baseline (no GetOwnedGames call)."""
    import asyncio

    from backend import jobs
    from backend.integrations import _run_sync_job

    jobs.clear_all()

    user = models.User(
        name="t",
        username="t",
        password_hash="x",
        api_token="tok-dlc",
        steam_api_key="FAKEKEY",
        steam_id64="76561197960287930",
        steam_session_id="sess",
        steam_login_secure="login",
    )
    db_session.add(user)
    db_session.flush()

    # Seed a game so it gets excluded from the DLC set
    game = models.Game(title="Existing Game", is_dlc=False)
    db_session.add(game)
    db_session.flush()
    release = models.GameRelease(game_id=game.id, platform="Steam", source="steam", external_id="100")
    db_session.add(release)
    db_session.flush()
    db_session.add(models.UserLibraryEntry(user_id=user.id, release_id=release.id, import_source="steam_import"))
    db_session.commit()

    fake_userdata = MagicMock()
    fake_userdata.json.return_value = {"rgOwnedApps": [100, 500, 600]}
    fake_userdata.raise_for_status.return_value = None
    fake_app_names = {100: "Existing Game", 500: "DLC A", 600: "DLC B"}

    job = jobs.create(user_id=user.id, kind="steam_sync_dlc")

    with (
        patch("backend.steam.httpx.get", return_value=fake_userdata),
        patch("backend.steam.get_app_list", return_value=fake_app_names),
        patch("backend.integrations.SessionLocal", return_value=db_session),
    ):
        db_session.close = lambda: None
        asyncio.run(_run_sync_job(job.id, user.id, "steam_sync_dlc"))

    final = jobs.get(job.id)
    assert final.status == jobs.JobStatus.DONE
    assert "DLC sync complete" in (final.message or "")
    # 1 existing game + 2 new DLC = 3 library entries
    db_session.expire_all()
    assert db_session.query(models.UserLibraryEntry).count() == 3
    assert db_session.query(models.Game).filter_by(is_dlc=True).count() == 2


def test_run_sync_job_refresh_catalog(db_session):
    """Catalog refresh invalidates caches and re-fetches; toast reports count."""
    import asyncio

    from backend import jobs
    from backend.integrations import _run_sync_job

    jobs.clear_all()

    user = models.User(
        name="t",
        username="t",
        password_hash="x",
        api_token="tok-cat",
        steam_api_key="FAKEKEY",
        steam_id64="76561197960287930",
    )
    db_session.add(user)
    db_session.commit()

    job = jobs.create(user_id=user.id, kind="steam_refresh_catalog")

    with (
        patch("backend.steam.get_app_list", return_value={1: "A", 2: "B", 3: "C"}),
        patch("backend.integrations.SessionLocal", return_value=db_session),
    ):
        db_session.close = lambda: None
        asyncio.run(_run_sync_job(job.id, user.id, "steam_refresh_catalog"))

    final = jobs.get(job.id)
    assert final.status == jobs.JobStatus.DONE
    assert "catalog refreshed" in (final.message or "")
    assert "3" in (final.message or "")


def test_run_sync_job_unknown_kind_marks_failed(db_session):
    import asyncio

    from backend import jobs
    from backend.integrations import _run_sync_job

    jobs.clear_all()

    user = models.User(name="t", username="t", password_hash="x", api_token="tok-bad")
    db_session.add(user)
    db_session.commit()

    job = jobs.create(user_id=user.id, kind="steam_bogus")
    asyncio.run(_run_sync_job(job.id, user.id, "steam_bogus"))

    final = jobs.get(job.id)
    assert final.status == jobs.JobStatus.FAILED
    assert "Unknown" in (final.error or "")


def test_sync_kickoff_concurrent_runs_blocked_across_kinds(client, db_session):
    """Catalog refresh and library sync share the same active-job lock."""
    from backend import jobs

    jobs.clear_all()

    user = _setup_steam_connected(client, db_session, api_key="K", steam_id="1")
    # Pretend a catalog refresh is in progress
    j = jobs.create(user_id=user.id, kind="steam_refresh_catalog")
    jobs.update(j.id, status=jobs.JobStatus.RUNNING)

    r = client.post("/integrations/steam/sync")
    assert r.status_code == 409


def test_jobs_poll_returns_completed_toasts_once(client, db_session):
    """A completed job appears in the next poll, then is suppressed on
    subsequent polls (notified flag prevents repeat toasts)."""
    from backend import jobs

    jobs.clear_all()

    _signup_and_login(client)
    user = db_session.query(models.User).first()
    job = jobs.create(user_id=user.id, kind="steam_sync_games")
    jobs.mark_done(job.id, "Games sync complete — 3 added.")

    r = client.get("/integrations/jobs/poll")
    assert r.status_code == 200
    assert b"3 added" in r.content
    # The poller element comes back so polling continues
    assert b'id="job-poller"' in r.content

    # Second poll: notification was consumed, no toast this time
    r2 = client.get("/integrations/jobs/poll")
    assert r2.status_code == 200
    assert b"3 added" not in r2.content
    assert b'id="job-poller"' in r2.content


def test_jobs_poll_failure_toast_is_danger(client, db_session):
    from backend import jobs

    jobs.clear_all()

    _signup_and_login(client)
    user = db_session.query(models.User).first()
    job = jobs.create(user_id=user.id, kind="steam_sync_games")
    jobs.mark_failed(job.id, "Sync failed: connection refused.")

    r = client.get("/integrations/jobs/poll")
    assert r.status_code == 200
    assert b"toast-danger" in r.content
    assert b"connection refused" in r.content


def test_enrichment_status_empty_when_nothing_pending(client, db_session):
    """When pending==0, the partial renders nothing (no 'X enriched' line) —
    cleaner hub card. The endpoint still returns 200 so the polling HTMX
    swap doesn't error; the body is just whitespace."""
    _signup_and_login(client)
    r = client.get("/integrations/steam/enrichment-status")
    assert r.status_code == 200
    # Nothing pending → no status line; should not surface the old
    # "Metadata up to date — X enriched" wording.
    assert b"enriched" not in r.content
    assert b"Enriching" not in r.content


def test_enrichment_refresh_nulls_timestamps(client, db_session):
    """The bug we just fixed: this endpoint used to 500 on a join+update."""
    from backend import steam

    user = _setup_steam_connected(client, db_session)
    fake_games = [{"appid": 100, "name": "G", "playtime_forever": 0, "rtime_last_played": 0}]
    # Seed a Steam release directly (used to go through the HTTP sync endpoint,
    # but that's now async and the import happens in a background task)
    with patch("backend.steam.get_owned_games", return_value=fake_games):
        steam.sync_steam_library(db_session, user)

    # Pretend the worker has enriched it
    import datetime

    release = db_session.query(models.GameRelease).first()
    release.metadata_fetched_at = datetime.datetime.now(datetime.UTC)
    db_session.commit()

    r = client.post("/integrations/steam/enrichment-refresh")
    assert r.status_code == 200
    assert b"Queued 1 entries" in r.content

    db_session.expire_all()
    release = db_session.query(models.GameRelease).first()
    assert release.metadata_fetched_at is None


def test_enrichment_transient_failure_leaves_entry_unstamped(db_session):
    """Network errors must NOT mark entries as enriched — they have to be retried."""
    from backend import steam

    user = models.User(name="t", username="t", password_hash="x", api_token="tok")
    db_session.add(user)
    db_session.flush()
    game = models.Game(title="G")
    db_session.add(game)
    db_session.flush()
    release = models.GameRelease(game_id=game.id, platform="Steam", source="steam", external_id="999")
    db_session.add(release)
    db_session.flush()
    db_session.add(models.UserLibraryEntry(user_id=user.id, release_id=release.id, import_source="steam_import"))
    db_session.commit()

    with (
        patch("backend.steam._fetch_appdetails", side_effect=Exception("network down")),
        patch("backend.steam.time.sleep", return_value=None),
    ):
        steam.enrich_next_batch(db_session, batch_size=5)

    db_session.expire_all()
    release = db_session.query(models.GameRelease).first()
    # Transient failure: must remain unstamped so the worker retries
    assert release.metadata_fetched_at is None


def test_enrichment_permanent_failure_stamps_entry(db_session):
    """Steam-confirmed unavailable (success=false) should stamp so we stop retrying."""
    from backend import steam

    user = models.User(name="t", username="t", password_hash="x", api_token="tok2")
    db_session.add(user)
    db_session.flush()
    game = models.Game(title="G")
    db_session.add(game)
    db_session.flush()
    release = models.GameRelease(game_id=game.id, platform="Steam", source="steam", external_id="999")
    db_session.add(release)
    db_session.flush()
    db_session.add(models.UserLibraryEntry(user_id=user.id, release_id=release.id, import_source="steam_import"))
    db_session.commit()

    with patch("backend.steam._fetch_appdetails", return_value=None), patch("backend.steam.time.sleep", return_value=None):
        steam.enrich_next_batch(db_session, batch_size=5)

    db_session.expire_all()
    release = db_session.query(models.GameRelease).first()
    assert release.metadata_fetched_at is not None


def test_enrichment_429_triggers_backoff_and_unstamps(db_session):
    """A 429 from Steam must trigger long backoff AND not stamp the entry as done."""
    import httpx

    from backend import steam

    user = models.User(name="t", username="t", password_hash="x", api_token="tok429")
    db_session.add(user)
    db_session.flush()
    game = models.Game(title="G")
    db_session.add(game)
    db_session.flush()
    release = models.GameRelease(game_id=game.id, platform="Steam", source="steam", external_id="999")
    db_session.add(release)
    db_session.flush()
    db_session.add(models.UserLibraryEntry(user_id=user.id, release_id=release.id, import_source="steam_import"))
    db_session.commit()

    fake_resp = MagicMock(status_code=429)
    err = httpx.HTTPStatusError("429", request=MagicMock(), response=fake_resp)
    sleep_mock = MagicMock()

    with patch("backend.steam._fetch_appdetails", side_effect=err), patch("backend.steam.time.sleep", sleep_mock):
        steam.enrich_next_batch(db_session, batch_size=5)

    db_session.expire_all()
    release = db_session.query(models.GameRelease).first()
    # 429 must NOT stamp — Steam was rate-limiting, not confirming the app is gone
    assert release.metadata_fetched_at is None
    # And we should have slept at least once for the long backoff window
    assert any(call.args[0] >= 30 for call in sleep_mock.call_args_list), (
        f"Expected a >=30s backoff sleep, got: {[c.args[0] for c in sleep_mock.call_args_list]}"
    )


def test_get_app_list_paginates(monkeypatch, tmp_path):
    """GetAppList uses cursor-style pagination via last_appid — verify we walk all pages."""
    from backend import steam

    # Use an isolated cache file so we don't poison the real one
    monkeypatch.setattr(steam, "_APP_LIST_CACHE_PATH", str(tmp_path / "applist.json"))
    monkeypatch.setattr(steam, "_app_list_memory", {})
    monkeypatch.setattr(steam, "_app_list_cached_at", None)

    page1 = MagicMock()
    page1.json.return_value = {
        "response": {
            "apps": [{"appid": 1, "name": "A"}, {"appid": 2, "name": "B"}],
            "have_more_results": True,
            "last_appid": 2,
        }
    }
    page1.raise_for_status.return_value = None
    page2 = MagicMock()
    page2.json.return_value = {
        "response": {
            "apps": [{"appid": 3, "name": "C"}],
            "have_more_results": False,
        }
    }
    page2.raise_for_status.return_value = None

    with patch("backend.steam.httpx.get", side_effect=[page1, page2]) as get_mock:
        result = steam.get_app_list("FAKEKEY")

    assert result == {1: "A", 2: "B", 3: "C"}
    # Two calls: first with no last_appid, second with last_appid=2
    assert get_mock.call_count == 2
    second_params = get_mock.call_args_list[1].kwargs["params"]
    assert second_params["last_appid"] == 2
    assert second_params["key"] == "FAKEKEY"


def test_sync_updates_playtime_on_resync(client, db_session):
    """Tests the steam.sync_steam_library logic directly (the HTTP endpoint now
    queues a background task; the underlying sync function is what actually
    upserts the data)."""
    from backend import steam

    user = _setup_steam_connected(client, db_session)

    game_v1 = [{"appid": 1245620, "name": "Elden Ring", "playtime_forever": 100, "rtime_last_played": 0}]
    game_v2 = [{"appid": 1245620, "name": "Elden Ring", "playtime_forever": 250, "rtime_last_played": 0}]

    with patch("backend.steam.get_owned_games", return_value=game_v1):
        steam.sync_steam_library(db_session, user)
    with patch("backend.steam.get_owned_games", return_value=game_v2):
        steam.sync_steam_library(db_session, user)

    entries = db_session.query(models.UserLibraryEntry).all()
    assert len(entries) == 1
    db_session.refresh(entries[0])
    assert entries[0].playtime_minutes == 250


# ─── Heuristic / user-override tests ─────────────────────────────────────────


def test_clean_title_strips_trademark_symbols():
    from backend.steam import _clean_title

    # Trademark/copyright glyphs stripped; casing preserved as-is.
    assert _clean_title("ELDEN RING™") == "ELDEN RING"
    assert _clean_title("Halo®: Combat Evolved") == "Halo: Combat Evolved"


def test_clean_title_preserves_casing():
    """We used to title-case loud ALL-CAPS titles. Decision: leave Steam's
    casing alone — the heuristic was inconsistent (only fired on whole-string
    ALL CAPS, missed mixed-case DLC names) and the edit modal lets users
    override display_name when they don't like a shouting title."""
    from backend.steam import _clean_title

    assert _clean_title("ELDEN RING") == "ELDEN RING"
    assert _clean_title("ELDEN RING NIGHTREIGN The Forsaken Hollows") == "ELDEN RING NIGHTREIGN The Forsaken Hollows"
    assert _clean_title("DOOM Eternal") == "DOOM Eternal"
    assert _clean_title("Halo: Combat Evolved") == "Halo: Combat Evolved"


def test_clean_title_collapses_embedded_newlines():
    """Sony's feed puts a bare newline where a subtitle separator belongs. Both
    of these are real PSN titles. We collapse to a single space rather than
    inventing a colon: Totori would read well with one, but Dark Witch's
    -Chronicle 2D ACT- would not, so a space is the only rule that fits both.

    The raw string is untouched in Game.title — this only feeds display_name."""
    from backend.steam import _clean_title

    assert _clean_title("Atelier Totori\nThe Adventurer of Arland") == "Atelier Totori The Adventurer of Arland"
    assert _clean_title("The Legend of Dark Witch\n-Chronicle 2D ACT-") == "The Legend of Dark Witch -Chronicle 2D ACT-"
    # tabs and doubled spaces normalise too, and no colon is ever synthesised
    assert _clean_title("Ys\tOrigin") == "Ys Origin"
    assert _clean_title("Gravity  Rush") == "Gravity Rush"


def test_clean_title_is_idempotent():
    from backend.steam import _clean_title

    # Running on already-cleaned title is a no-op.
    assert _clean_title("Elden Ring") == "Elden Ring"
    assert _clean_title("ELDEN RING") == "ELDEN RING"


def test_clean_title_unescapes_html_entities():
    from backend.steam import _clean_title

    assert _clean_title("Fish &amp; Chips") == "Fish & Chips"
    assert _clean_title("Game &quot;Subtitle&quot;") == 'Game "Subtitle"'
    assert _clean_title("A&amp;B") == "A&B"
    # Combined with trademark stripping
    assert _clean_title("Game™ &amp; DLC") == "Game & DLC"


def test_infer_is_collection_regex():
    from backend.steam import _infer_is_collection

    # Should match — real multi-game sets
    assert _infer_is_collection("The Bioshock Collection") is True
    assert _infer_is_collection("Mass Effect Legendary Edition Trilogy") is True
    assert _infer_is_collection("Metal Gear Solid: Master Collection Vol.1") is True
    assert _infer_is_collection("Metal Gear Solid: Master Collection Vol. 2") is True
    assert _infer_is_collection("The Dark Knight Trilogy") is True
    assert _infer_is_collection("Games Compilation") is True
    assert _infer_is_collection("Game Complete Pack") is True

    # Should NOT match — false positives removed from keyword list
    assert _infer_is_collection("Castlevania Anthology") is False  # "anthology" removed — series name, not a set
    assert _infer_is_collection("Mass Effect Complete Edition") is False  # "complete edition" removed — bundling, not a set
    assert _infer_is_collection("Dark Pictures Anthology: House of Ashes") is False
    assert _infer_is_collection("Dirt 3 Complete Edition") is False
    assert _infer_is_collection("Elven Legacy") is False
    assert _infer_is_collection("Assassin's Creed Origins") is False
    assert _infer_is_collection("Lost Chronicles of Zerzura") is False
    assert _infer_is_collection("Bundle of Joy") is False
    assert _infer_is_collection("Archives of the Deep") is False
    assert _infer_is_collection("Recollection") is False  # sub-word of "collection"

    # DLC is never a collection regardless of title
    assert _infer_is_collection("Cepheus Protocol Post Modern Collection", is_dlc=True) is False
    assert _infer_is_collection("The Bioshock Collection", is_dlc=True) is False

    # "collection" must be at/near end of title — "Bonus Content" after kills it
    assert _infer_is_collection("Metal Gear Solid: Master Collection Vol.1 Bonus Content") is False


def test_should_auto_hide_only_fires_for_dlc():
    """Auto-hide uses a two-tier check.

    Tier 1 (gate-free): music/video/episode type, beta type, beta in title,
    demo type + demo in title.  These fire regardless of is_dlc.

    Tier 2 (DLC-only): soundtracks, artbooks, cosmetic packs, passes, bonus
    content, deluxe upgrades.  These require is_dlc=True.
    """
    from backend.steam import _should_auto_hide

    # --- Tier 2 (DLC-only): title patterns ---
    assert _should_auto_hide("Elden Ring - Soundtrack", None, is_dlc=True) is True
    assert _should_auto_hide("Game OST", None, is_dlc=True) is True
    assert _should_auto_hide("Game Artbook", None, is_dlc=True) is True
    assert _should_auto_hide("Cosmetic Pack", None, is_dlc=True) is True
    assert _should_auto_hide("Wallpaper Set", None, is_dlc=True) is True
    assert _should_auto_hide("TEKKEN 8 - Season 1 Character Pass", None, is_dlc=True) is True
    assert _should_auto_hide("TEKKEN 8 - Season 2 Character & Stage Pass", None, is_dlc=True) is True
    assert _should_auto_hide("Street Fighter 6 - Year 1 Ultimate Pass", None, is_dlc=True) is True
    assert _should_auto_hide("Mortal Kombat 11 Klassic Skin Pack", None, is_dlc=True) is True
    assert _should_auto_hide("Mortal Kombat 11 Cinematic Pack", None, is_dlc=True) is True
    assert _should_auto_hide("MK11 Ultimate Add-On Bundle", None, is_dlc=True) is True
    assert _should_auto_hide("Blaster Master Zero 2 - DLC Playable Character: Copen", None, is_dlc=True) is True
    assert _should_auto_hide("TEKKEN 8 - Avatar Skin: Tetsujin", None, is_dlc=True) is True
    assert _should_auto_hide("Game - Digital Deluxe Edition Upgrade", None, is_dlc=True) is True
    # "Bonus Content" DLC purchase wrapper
    assert _should_auto_hide("Metal Gear Solid: Master Collection Vol.1 Bonus Content", None, is_dlc=True) is True
    # Standalone costume / skin / outfit
    assert _should_auto_hide("Castlevania: Lords of Shadow 2 - Armored Dracula Costume", None, is_dlc=True) is True
    assert _should_auto_hide("Castlevania: Lords of Shadow 2 - Dark Dracula Costume", None, is_dlc=True) is True
    assert _should_auto_hide("Some Game - Legendary Outfit", None, is_dlc=True) is True
    assert _should_auto_hide("Some Game - Hero Skin", None, is_dlc=True) is True
    # Standalone pack / pass
    assert _should_auto_hide("Castlevania: Lords of Shadow 2 - Relic Rune Pack", None, is_dlc=True) is True
    assert _should_auto_hide("Some Game - Starter Pack", None, is_dlc=True) is True
    assert _should_auto_hide("DOOM Eternal Year One Pass", None, is_dlc=True) is True
    assert _should_auto_hide("Some Game - Annual Pass", None, is_dlc=True) is True
    assert _should_auto_hide("Some Game - Battle Pass Season 3", None, is_dlc=True) is True

    # --- Tier 2 DLC-only: NOT hidden when is_dlc=False ---
    assert _should_auto_hide("Elden Ring - Soundtrack", None, is_dlc=False) is False
    assert _should_auto_hide("Cosmetic Pack", None, is_dlc=False) is False

    # --- Tier 1 (gate-free): music / video / episode types ---
    assert _should_auto_hide("Some Soundtrack App", {"type": "music"}, is_dlc=False) is True
    assert _should_auto_hide("Some Soundtrack App", {"type": "music"}, is_dlc=True) is True
    assert _should_auto_hide("Amnesia Fortnight 2017", {"type": "video"}, is_dlc=False) is True
    assert _should_auto_hide("Some Series Episode 1", {"type": "episode"}, is_dlc=False) is True
    assert _should_auto_hide("Documentary", {"type": "video"}, is_dlc=True) is True

    # --- Tier 1: beta type ---
    assert _should_auto_hide("Some Game Beta", {"type": "beta"}, is_dlc=False) is True
    assert _should_auto_hide("Some Game Beta", {"type": "beta"}, is_dlc=True) is True

    # --- Tier 1: "beta" in title (catches network tests mislabelled type=game) ---
    assert _should_auto_hide("Elden Ring NIGHTREIGN Network Test Beta", None, is_dlc=False) is True
    assert _should_auto_hide("Some Game - Open Beta", {"type": "game"}, is_dlc=False) is True
    # No word boundary → should NOT match
    assert _should_auto_hide("Roberta Williams Collection", None, is_dlc=False) is False

    # --- Tier 1: "public test" in title ---
    assert _should_auto_hide("For Honor - Public Test", None, is_dlc=False) is True
    assert _should_auto_hide("Some MMO Public Test Server", {"type": "game"}, is_dlc=False) is True

    # --- Tier 1: demo type + "demo" in title ---
    assert _should_auto_hide("DOOM Eternal Demo", {"type": "demo"}, is_dlc=False) is True
    # demo type but no "demo" in title → keep visible (RE7: Beginning Hour etc.)
    assert _should_auto_hide("RE7: Beginning Hour", {"type": "demo"}, is_dlc=False) is False

    # --- Real content DLC should NOT be hidden by tier-2 patterns ---
    assert _should_auto_hide("Castlevania: Lords of Shadow 2 - Revelations", None, is_dlc=True) is False
    assert _should_auto_hide("DOOM Eternal: The Ancient Gods - Part One", None, is_dlc=True) is False

    # Real games shouldn't match (even when is_dlc=True, no pattern word)
    assert _should_auto_hide("Elden Ring", None, is_dlc=True) is False
    assert _should_auto_hide("Doom Eternal", None, is_dlc=True) is False


def test_enrichment_demotes_is_dlc_when_appdetails_says_game(db_session):
    """rgOwnedApps subtraction can misclassify; when appdetails explicitly says
    'game' and the user hasn't overridden, demote is_dlc to False."""
    from unittest.mock import patch

    from backend import steam

    user = models.User(name="t", username="t", password_hash="x", api_token="tok-demote")
    db_session.add(user)
    db_session.flush()
    game = models.Game(title="1 Screen Platformer", is_dlc=True)  # imported as DLC, wrongly
    db_session.add(game)
    db_session.flush()
    release = models.GameRelease(game_id=game.id, platform="Steam", source="steam", external_id="791180")
    db_session.add(release)
    db_session.flush()
    db_session.add(models.UserLibraryEntry(user_id=user.id, release_id=release.id, import_source="steam_import"))
    db_session.commit()

    # Steam says it's a game. We should demote.
    with patch("backend.steam._fetch_appdetails", return_value={"type": "game"}), patch("backend.steam.time.sleep", return_value=None):
        steam.enrich_next_batch(db_session, batch_size=5)

    db_session.expire_all()
    assert db_session.query(models.Game).first().is_dlc is False


def test_enrichment_does_not_demote_season_pass_mislabeled_as_game(db_session):
    """Steam sometimes tags season passes / bundle wrappers as type=game.
    We should not demote is_dlc to False when the title matches auto-hide
    patterns — keep it as DLC so auto-hide can fire."""
    from unittest.mock import patch

    from backend import steam

    user = models.User(name="t", username="t", password_hash="x", api_token="tok-pass-guard")
    db_session.add(user)
    db_session.flush()
    game = models.Game(title="DOOM Eternal Year One Pass", is_dlc=True)
    db_session.add(game)
    db_session.flush()
    release = models.GameRelease(game_id=game.id, platform="Steam", source="steam", external_id="1098291")
    db_session.add(release)
    db_session.flush()
    entry = models.UserLibraryEntry(user_id=user.id, release_id=release.id, import_source="steam_import")
    db_session.add(entry)
    db_session.commit()

    # Steam says type=game (its mislabelling), no fullgame field.
    with (
        patch("backend.steam._fetch_appdetails", return_value={"type": "game", "name": "DOOM Eternal Year One Pass"}),
        patch("backend.steam.time.sleep", return_value=None),
    ):
        steam.enrich_next_batch(db_session, batch_size=5)

    db_session.expire_all()
    game = db_session.query(models.Game).filter_by(title="DOOM Eternal Year One Pass").first()
    entry = db_session.query(models.UserLibraryEntry).first()
    assert game.is_dlc is True  # not demoted
    assert entry.is_hidden is True  # and auto-hidden


def test_enrichment_repromotes_previously_demoted_season_pass(db_session):
    """Entries that were already demoted to is_dlc=False before the guard
    existed should be re-promoted when refreshed if their title matches
    auto-hide patterns."""
    from unittest.mock import patch

    from backend import steam

    user = models.User(name="t", username="t", password_hash="x", api_token="tok-repromote")
    db_session.add(user)
    db_session.flush()
    # Simulates an entry that was already demoted by a previous enrichment run.
    game = models.Game(title="DOOM Eternal Year One Pass", is_dlc=False)
    db_session.add(game)
    db_session.flush()
    release = models.GameRelease(game_id=game.id, platform="Steam", source="steam", external_id="1098292")
    db_session.add(release)
    db_session.flush()
    entry = models.UserLibraryEntry(user_id=user.id, release_id=release.id, import_source="steam_import")
    db_session.add(entry)
    db_session.commit()

    with (
        patch("backend.steam._fetch_appdetails", return_value={"type": "game", "name": "DOOM Eternal Year One Pass"}),
        patch("backend.steam.time.sleep", return_value=None),
    ):
        steam.enrich_next_batch(db_session, batch_size=5)

    db_session.expire_all()
    game = db_session.query(models.Game).filter_by(title="DOOM Eternal Year One Pass").first()
    entry = db_session.query(models.UserLibraryEntry).first()
    assert game.is_dlc is True  # re-promoted
    assert entry.is_hidden is True  # and auto-hidden


def test_enrichment_demotion_respects_user_override(db_session):
    """Even if appdetails says 'game', a user who manually marked is_dlc=True
    sticks — their is_dlc_user_set flag blocks the demotion."""
    from unittest.mock import patch

    from backend import steam

    user = models.User(name="t", username="t", password_hash="x", api_token="tok-demote-block")
    db_session.add(user)
    db_session.flush()
    # User has explicitly said "this IS DLC" — for some reason
    game = models.Game(title="Weirdo Entry", is_dlc=True, is_dlc_user_set=True)
    db_session.add(game)
    db_session.flush()
    release = models.GameRelease(game_id=game.id, platform="Steam", source="steam", external_id="999")
    db_session.add(release)
    db_session.flush()
    db_session.add(models.UserLibraryEntry(user_id=user.id, release_id=release.id, import_source="steam_import"))
    db_session.commit()

    with patch("backend.steam._fetch_appdetails", return_value={"type": "game"}), patch("backend.steam.time.sleep", return_value=None):
        steam.enrich_next_batch(db_session, batch_size=5)

    db_session.expire_all()
    # User's True wins.
    assert db_session.query(models.Game).first().is_dlc is True


def test_enrichment_respects_is_dlc_user_set(db_session):
    """If the user has manually marked a game as not-DLC, the worker must
    not re-promote it to DLC on enrichment."""
    from unittest.mock import patch

    from backend import steam

    user = models.User(name="t", username="t", password_hash="x", api_token="tok-user-set")
    db_session.add(user)
    db_session.flush()
    # User has explicitly said "this is NOT DLC" (e.g., for a base game Steam
    # incorrectly tagged as DLC)
    game = models.Game(title="G", is_dlc=False, is_dlc_user_set=True)
    db_session.add(game)
    db_session.flush()
    release = models.GameRelease(game_id=game.id, platform="Steam", source="steam", external_id="500")
    db_session.add(release)
    db_session.flush()
    db_session.add(models.UserLibraryEntry(user_id=user.id, release_id=release.id, import_source="steam_import"))
    db_session.commit()

    # Steam says this is DLC. User says no. User wins.
    with patch("backend.steam._fetch_appdetails", return_value={"type": "dlc"}), patch("backend.steam.time.sleep", return_value=None):
        steam.enrich_next_batch(db_session, batch_size=5)

    db_session.expire_all()
    assert db_session.query(models.Game).first().is_dlc is False


def test_enrichment_auto_hides_soundtrack_but_respects_user_unhide(db_session):
    from unittest.mock import patch

    from backend import steam

    user = models.User(name="t", username="t", password_hash="x", api_token="tok-hide")
    db_session.add(user)
    db_session.flush()
    # is_dlc=True because soundtracks come in as DLC from the rgOwnedApps
    # subtraction during sync. Auto-hide is gated on is_dlc=True.
    game = models.Game(title="Elden Ring Soundtrack", is_dlc=True)
    db_session.add(game)
    db_session.flush()
    release = models.GameRelease(game_id=game.id, platform="Steam", source="steam", external_id="700")
    db_session.add(release)
    db_session.flush()
    # User has explicitly UNHID this (they actually want the soundtrack visible)
    entry = models.UserLibraryEntry(
        user_id=user.id,
        release_id=release.id,
        import_source="steam_import",
        is_hidden=False,
        is_hidden_user_set=True,
    )
    db_session.add(entry)
    db_session.commit()

    with patch("backend.steam._fetch_appdetails", return_value={"type": "music"}), patch("backend.steam.time.sleep", return_value=None):
        steam.enrich_next_batch(db_session, batch_size=5)

    db_session.expire_all()
    # User's unhide stands — auto-hide heuristic skipped this entry.
    assert db_session.query(models.UserLibraryEntry).first().is_hidden is False


def test_backfill_hidden_endpoint(client, db_session):
    """The one-shot backfill applies the auto-hide heuristic across existing
    library entries, skipping user_set ones."""
    from backend.test_pages import _add_game, _signup_and_login

    token = _signup_and_login(client)
    user = db_session.query(models.User).filter_by(api_token=token).first()
    # Soundtrack — should get auto-hidden (is_dlc=True is required for the
    # heuristic gate; in real sync, soundtracks land in is_dlc=True naturally)
    s = _add_game(db_session, user, title="Game OST")
    s.release.game.is_dlc = True
    # Regular game — should NOT auto-hide even if its title happened to match
    g = _add_game(db_session, user, title="Elden Ring")
    # Soundtrack the user explicitly unhid — should be left alone
    user_set = _add_game(db_session, user, title="Cool Game Soundtrack")
    user_set.release.game.is_dlc = True
    user_set.is_hidden_user_set = True
    db_session.commit()

    r = client.post("/library/backfill-hidden")
    assert r.status_code == 200
    assert b"1 entries hidden" in r.content

    db_session.expire_all()
    assert db_session.query(models.UserLibraryEntry).filter_by(id=s.id).first().is_hidden is True
    assert db_session.query(models.UserLibraryEntry).filter_by(id=g.id).first().is_hidden is False
    assert db_session.query(models.UserLibraryEntry).filter_by(id=user_set.id).first().is_hidden is False


def test_enrichment_syncs_header_url_from_appdetails(db_session):
    """When appdetails returns header_image, store it as the release's header
    artwork. Newer DLC assets live on hashed paths our legacy constructed CDN
    URL doesn't match — using the appdetails URL fixes this."""
    from unittest.mock import patch

    from backend import steam

    user = models.User(name="t", username="t", password_hash="x", api_token="tok-hdr")
    db_session.add(user)
    db_session.flush()
    game = models.Game(title="Test DLC", is_dlc=True)
    db_session.add(game)
    db_session.flush()
    release = models.GameRelease(game_id=game.id, platform="Steam", source="steam", external_id="3531720")
    db_session.add(release)
    db_session.flush()
    # Pre-existing artwork with the old legacy CDN URL (as sync would create it)
    db_session.add(
        models.GameArtwork(
            release_id=release.id,
            artwork_type="cover_h",
            source="steam",
            url="https://cdn.akamai.steamstatic.com/steam/apps/3531720/header.jpg",
        )
    )
    db_session.add(models.UserLibraryEntry(user_id=user.id, release_id=release.id, import_source="steam_import"))
    db_session.commit()

    new_url = "https://shared.fastly.steamstatic.com/store_item_assets/steam/apps/3531720/HASH/header.jpg"
    with (
        patch("backend.steam._fetch_appdetails", return_value={"type": "dlc", "header_image": new_url}),
        patch("backend.steam.time.sleep", return_value=None),
    ):
        steam.enrich_next_batch(db_session, batch_size=5)

    db_session.expire_all()
    art = db_session.query(models.GameArtwork).filter_by(release_id=release.id, artwork_type="cover_h").first()
    assert art is not None
    assert art.url == new_url


def test_enrichment_creates_header_artwork_if_missing(db_session):
    """Entry imported without a header GameArtwork row gets one created from
    appdetails on first enrichment."""
    from unittest.mock import patch

    from backend import steam

    user = models.User(name="t", username="t", password_hash="x", api_token="tok-hdr2")
    db_session.add(user)
    db_session.flush()
    game = models.Game(title="No Art Yet", is_dlc=True)
    db_session.add(game)
    db_session.flush()
    release = models.GameRelease(game_id=game.id, platform="Steam", source="steam", external_id="999")
    db_session.add(release)
    db_session.flush()
    # Intentionally NO header artwork yet
    db_session.add(models.UserLibraryEntry(user_id=user.id, release_id=release.id, import_source="steam_import"))
    db_session.commit()

    url = "https://shared.fastly.steamstatic.com/store_item_assets/steam/apps/999/HASH/header.jpg"
    with (
        patch("backend.steam._fetch_appdetails", return_value={"type": "dlc", "header_image": url}),
        patch("backend.steam.time.sleep", return_value=None),
    ):
        steam.enrich_next_batch(db_session, batch_size=5)

    db_session.expire_all()
    art = db_session.query(models.GameArtwork).filter_by(release_id=release.id, artwork_type="cover_h").first()
    assert art is not None
    assert art.url == url


def test_enrichment_promotes_dlc_children_via_parent_dlc_array(db_session):
    """When a parent game's appdetails includes a dlc[] list, any of those
    appids we own should be marked is_dlc=True and linked to the parent —
    even if the child's own appdetails returns type=game (e.g. DOOM Eternal:
    The Ancient Gods standalone expansions)."""
    from unittest.mock import patch

    from backend import steam

    user = models.User(name="t", username="t", password_hash="x", api_token="tok-dlcpush")
    db_session.add(user)
    db_session.flush()

    # Parent game
    parent_game = models.Game(title="DOOM Eternal", is_dlc=False)
    db_session.add(parent_game)
    db_session.flush()
    parent_release = models.GameRelease(game_id=parent_game.id, platform="Steam", source="steam", external_id="782330")
    db_session.add(parent_release)
    db_session.flush()
    db_session.add(models.UserLibraryEntry(user_id=user.id, release_id=parent_release.id, import_source="steam_import"))

    # Child entries — both is_dlc=False because Steam returned type=game on them
    child_game1 = models.Game(title="DOOM Eternal: The Ancient Gods - Part One", is_dlc=False)
    child_game2 = models.Game(title="DOOM Eternal: The Ancient Gods - Part Two", is_dlc=False)
    db_session.add_all([child_game1, child_game2])
    db_session.flush()
    child_release1 = models.GameRelease(
        game_id=child_game1.id,
        platform="Steam",
        source="steam",
        external_id="1098292",
        metadata_fetched_at=__import__("datetime").datetime.now(__import__("datetime").UTC),
    )
    child_release2 = models.GameRelease(
        game_id=child_game2.id,
        platform="Steam",
        source="steam",
        external_id="1098293",
        metadata_fetched_at=__import__("datetime").datetime.now(__import__("datetime").UTC),
    )
    db_session.add_all([child_release1, child_release2])
    db_session.flush()
    db_session.add(models.UserLibraryEntry(user_id=user.id, release_id=child_release1.id, import_source="steam_import"))
    db_session.add(models.UserLibraryEntry(user_id=user.id, release_id=child_release2.id, import_source="steam_import"))
    db_session.commit()

    parent_details = {
        "type": "game",
        "name": "DOOM Eternal",
        "dlc": [1098292, 1098293],
    }
    with (
        patch("backend.steam._fetch_appdetails", return_value=parent_details),
        patch("backend.steam.time.sleep", return_value=None),
    ):
        steam.enrich_next_batch(db_session, batch_size=5)

    db_session.expire_all()
    child1 = db_session.query(models.Game).filter_by(title="DOOM Eternal: The Ancient Gods - Part One").first()
    child2 = db_session.query(models.Game).filter_by(title="DOOM Eternal: The Ancient Gods - Part Two").first()
    assert child1.is_dlc is True, "Part One should be promoted to DLC via parent dlc[] array"
    assert child1.parent_id == parent_game.id
    assert child2.is_dlc is True, "Part Two should be promoted to DLC via parent dlc[] array"
    assert child2.parent_id == parent_game.id


def _steam_entry(db, user, appid, title, *, listed, details=None, hidden=False, **game_fields):
    """An owned Steam app. `listed` = it came from GetOwnedGames (has playtime)."""
    game = models.Game(title=title, **game_fields)
    db.add(game)
    db.flush()
    raw: dict = {"playtime_forever": 0} if listed else {}
    if details:
        raw["appdetails"] = details
    release = models.GameRelease(game_id=game.id, platform="Steam", source="steam", external_id=str(appid), raw_data=raw)
    db.add(release)
    db.flush()
    entry = models.UserLibraryEntry(user_id=user.id, release_id=release.id, import_source="steam_import", is_hidden=hidden)
    db.add(entry)
    db.commit()
    return entry


def _dlc_rule_user(db):
    user = models.User(name="t", username="t", password_hash="x", api_token="tok-dlc-rule")
    db.add(user)
    db.commit()
    return user


def _state(entry):
    return entry.release.game.is_dlc, entry.is_hidden


def test_a_game_in_steams_list_is_not_dlc_for_its_title(db_session):
    """ "Costume", "Pass" and "Pack" are just words when Steam lists the app as
    a game. DLC is never believed to be one, and a beta still hides."""
    from backend import steam

    user = _dlc_rule_user(db_session)
    expected = {}
    for i, (title, listed, details, want) in enumerate(
        [
            ("Costume Quest", True, {"type": "game"}, (False, False)),
            ("Snake Pass", True, {"type": "game"}, (False, False)),
            ("The Jackbox Party Pack 3", True, {"type": "game"}, (False, False)),
            # Not in the list: the words still count.
            ("DOOM Eternal Year One Pass", False, {"type": "game"}, (True, True)),
            # Listed, but Steam ties it to another game or types it as DLC.
            ("Some Game - Season Pass", True, {"type": "game", "fullgame": {"appid": "1"}}, (True, True)),
            ("Some Game - Hero Costume", True, {"type": "dlc"}, (True, True)),
            ("The Dark Pictures - Friend's Pass", True, {"type": "game"}, (True, True)),
            ("Some Game Closed Beta", True, {"type": "game"}, (True, True)),
        ]
    ):
        # Every one starts as the DLC an earlier import took it for.
        entry = _steam_entry(db_session, user, 100 + i, title, listed=listed, is_dlc=True)
        steam.apply_appdetails(db_session, entry.release, details)
        expected[title] = (_state(entry), want)
    assert {t: got for t, (got, _) in expected.items()} == {t: want for t, (_, want) in expected.items()}


def test_a_pass_enriched_before_its_parent_is_hidden_once_the_parent_claims_it(db_session):
    from backend import steam

    user = _dlc_rule_user(db_session)
    season = _steam_entry(db_session, user, 201, "Some Game Season Pass", listed=True)
    parent = _steam_entry(db_session, user, 200, "Some Game", listed=True)
    steam.apply_appdetails(db_session, season.release, {"type": "game"})
    assert _state(season) == (False, False)
    steam.apply_appdetails(db_session, parent.release, {"type": "game", "dlc": [201]})
    assert _state(season) == (True, True)
    assert season.release.game.parent_id == parent.release.game_id


def test_the_next_sync_repairs_games_hidden_for_their_title(db_session):
    """Enrichment never returns to an app it has done, so the sync itself puts
    right what the title match got wrong, and leaves hand edits alone."""
    from backend import steam

    user = _dlc_rule_user(db_session)
    game = {"type": "game"}
    wrong = _steam_entry(db_session, user, 1, "Snake Pass", listed=True, details=game, hidden=True, is_dlc=True)
    # Costume Quest: DLC already unticked by hand, still hidden by the rule.
    unticked = _steam_entry(db_session, user, 2, "Costume Quest", listed=True, details=game, hidden=True, is_dlc_user_set=True)
    hidden_by_hand = _steam_entry(db_session, user, 3, "Tribal Pass", listed=True, details=game, hidden=True, is_dlc=True)
    hidden_by_hand.is_hidden_user_set = True
    dlc_by_hand = _steam_entry(db_session, user, 4, "Bonus Pack", listed=True, details=game, hidden=True, is_dlc=True, is_dlc_user_set=True)
    real_dlc = _steam_entry(db_session, user, 5, "Hero Costume", listed=True, details={"type": "dlc"}, hidden=True, is_dlc=True)
    db_session.commit()

    entries = [wrong, unticked, hidden_by_hand, dlc_by_hand, real_dlc]
    steam._import_owned_games(
        db_session,
        user,
        [{"appid": int(e.release.external_id or 0), "name": e.release.game.title, "playtime_forever": 0} for e in entries],
    )
    db_session.commit()
    db_session.expire_all()
    assert [_state(e) for e in entries] == [(False, False), (False, False), (False, True), (True, True), (True, True)]


def test_dlc_import_keeps_a_hand_unticked_flag(db_session):
    from backend import steam

    user = _dlc_rule_user(db_session)
    by_hand = _steam_entry(db_session, user, 10, "Standalone Thing", listed=False, is_dlc=False, is_dlc_user_set=True)
    untouched = _steam_entry(db_session, user, 11, "Other Thing", listed=False, is_dlc=False)
    result = steam._import_dlc(db_session, user, {10, 11}, {})
    assert by_hand.release.game.is_dlc is False
    assert untouched.release.game.is_dlc is True
    assert result["dlc_marked"] == 1


# ─── Steam OpenID ─────────────────────────────────────────────────────────


def test_openid_start_redirects_to_steam(client):
    _signup_and_login(client)
    r = client.get("/integrations/steam/openid/start", follow_redirects=False)
    assert r.status_code == 302
    location = r.headers["location"]
    assert location.startswith("https://steamcommunity.com/openid/login?")
    # Required OpenID params
    assert "openid.mode=checkid_setup" in location
    assert "openid.identity=http%3A%2F%2Fspecs.openid.net%2Fauth%2F2.0%2Fidentifier_select" in location
    # Our callback URL is in there
    assert "openid.return_to=" in location
    assert "%2Fintegrations%2Fsteam%2Fopenid%2Freturn" in location


def test_openid_return_persists_steam_id_on_valid_signature(client, db_session):
    """Valid signature: Steam responds 'is_valid:true', we parse SteamID from
    claimed_id and save it. No persona name lookup if no API key is set."""
    from unittest.mock import patch

    _signup_and_login(client)
    user = db_session.query(models.User).first()
    assert user.steam_id64 is None

    fake_verify = MagicMock()
    fake_verify.text = "ns:http://specs.openid.net/auth/2.0\nis_valid:true\n"
    fake_verify.raise_for_status.return_value = None

    with patch("backend.integrations._httpx.post", return_value=fake_verify):
        r = client.get(
            "/integrations/steam/openid/return",
            params={
                "openid.claimed_id": "https://steamcommunity.com/openid/id/76561197960287930",
                "openid.identity": "https://steamcommunity.com/openid/id/76561197960287930",
                "openid.mode": "id_res",
                "openid.sig": "fake-signature",
                "openid.signed": "signed,op_endpoint,claimed_id,identity,return_to,response_nonce,assoc_handle",
                "openid.response_nonce": "fake-nonce",
                "openid.assoc_handle": "fake-handle",
                "openid.return_to": "http://testserver/integrations/steam/openid/return",
                "openid.op_endpoint": "https://steamcommunity.com/openid/login",
            },
            follow_redirects=False,
        )
    assert r.status_code == 302
    assert "openid=ok" in r.headers["location"]

    db_session.refresh(user)
    assert user.steam_id64 == "76561197960287930"


def test_openid_return_rejects_bad_claimed_id(client, db_session):
    """Garbage claimed_id → redirect with error flag, no DB writes."""
    _signup_and_login(client)
    user = db_session.query(models.User).first()

    r = client.get(
        "/integrations/steam/openid/return",
        params={"openid.claimed_id": "https://evil.example.com/openid/id/123"},
        follow_redirects=False,
    )
    assert r.status_code == 302
    assert "openid=bad_claim" in r.headers["location"]
    db_session.refresh(user)
    assert user.steam_id64 is None


def test_openid_return_rejects_invalid_signature(client, db_session):
    """Steam responds is_valid:false → don't save anything."""
    from unittest.mock import patch

    _signup_and_login(client)
    user = db_session.query(models.User).first()

    fake_verify = MagicMock()
    fake_verify.text = "ns:http://specs.openid.net/auth/2.0\nis_valid:false\n"
    fake_verify.raise_for_status.return_value = None

    with patch("backend.integrations._httpx.post", return_value=fake_verify):
        r = client.get(
            "/integrations/steam/openid/return",
            params={
                "openid.claimed_id": "https://steamcommunity.com/openid/id/76561197960287930",
                "openid.mode": "id_res",
                "openid.sig": "tampered-sig",
            },
            follow_redirects=False,
        )
    assert r.status_code == 302
    assert "openid=invalid_sig" in r.headers["location"]
    db_session.refresh(user)
    assert user.steam_id64 is None


def test_openid_return_fetches_persona_when_api_key_set(client, db_session):
    """If the user has an API key on file, the return handler also fetches
    their Steam persona name and stores it for the UI."""
    from unittest.mock import patch

    _signup_and_login(client)
    # Pre-set an API key
    client.post(
        "/integrations/steam/credentials",
        data={"steam_api_key": "FAKEKEY", "steam_id64": ""},
    )

    fake_verify = MagicMock()
    fake_verify.text = "is_valid:true\n"
    fake_verify.raise_for_status.return_value = None

    fake_personas = MagicMock()
    fake_personas.json.return_value = {"response": {"players": [{"personaname": "corrosivefrost"}]}}
    fake_personas.raise_for_status.return_value = None

    with (
        patch("backend.integrations._httpx.post", return_value=fake_verify),
        patch("backend.integrations._httpx.get", return_value=fake_personas),
    ):
        r = client.get(
            "/integrations/steam/openid/return",
            params={
                "openid.claimed_id": "https://steamcommunity.com/openid/id/76561197960287930",
                "openid.mode": "id_res",
                "openid.sig": "ok",
            },
            follow_redirects=False,
        )
    assert r.status_code == 302
    user = db_session.query(models.User).first()
    db_session.refresh(user)
    assert user.steam_persona_name == "corrosivefrost"
    assert user.steam_id64 == "76561197960287930"


# ─── SteamGridDB ──────────────────────────────────────────────────────────


def test_sgdb_credentials_save_and_clear(client, db_session):
    _signup_and_login(client)
    r = client.post("/integrations/steamgriddb/credentials", data={"steamgriddb_api_key": "sgdb-key-123"})
    assert r.status_code == 200
    user = db_session.query(models.User).first()
    db_session.refresh(user)
    assert user.steamgriddb_api_key == "sgdb-key-123"

    # Clear
    client.post("/integrations/steamgriddb/credentials", data={"steamgriddb_api_key": ""})
    db_session.refresh(user)
    assert user.steamgriddb_api_key is None


def test_sgdb_search_requires_api_key(client, db_session):
    """No SGDB key set → returns an error message via the partial, not a 401."""
    from unittest.mock import patch

    _signup_and_login(client)
    user = db_session.query(models.User).first()
    game = models.Game(title="G")
    db_session.add(game)
    db_session.flush()
    release = models.GameRelease(game_id=game.id, platform="Steam", source="steam", external_id="42")
    db_session.add(release)
    db_session.flush()
    entry = models.UserLibraryEntry(user_id=user.id, release_id=release.id, import_source="manual")
    db_session.add(entry)
    db_session.commit()

    with patch("backend.steamgriddb.lookup_by_steam_appid") as m:
        r = client.get(f"/integrations/steamgriddb/search?entry_id={entry.id}&image_type=v")
        assert r.status_code == 200
        assert "SteamGridDB API key" in r.text
        m.assert_not_called()


def test_sgdb_search_uses_steam_appid_when_available(client, db_session):
    from unittest.mock import patch

    _signup_and_login(client)
    user = db_session.query(models.User).first()
    user.steamgriddb_api_key = "sgdb-key"
    game = models.Game(title="Half-Life 2")
    db_session.add(game)
    db_session.flush()
    release = models.GameRelease(game_id=game.id, platform="Steam", source="steam", external_id="220")
    db_session.add(release)
    db_session.flush()
    entry = models.UserLibraryEntry(user_id=user.id, release_id=release.id, import_source="steam_import")
    db_session.add(entry)
    db_session.commit()

    with (
        patch("backend.steamgriddb.lookup_by_steam_appid", return_value={"id": 999}) as m_lookup,
        patch(
            "backend.steamgriddb.get_grids_for_game",
            return_value=[{"url": "https://cdn.sgdb/full.png", "thumb": "https://cdn.sgdb/t.png", "id": 1}],
        ) as m_grids,
    ):
        r = client.get(f"/integrations/steamgriddb/search?entry_id={entry.id}&image_type=v")
    assert r.status_code == 200
    m_lookup.assert_called_once_with("sgdb-key", "220")
    m_grids.assert_called_once_with("sgdb-key", 999, "v", page=0)
    assert "https://cdn.sgdb/t.png" in r.text


def test_sgdb_search_falls_back_to_title_for_non_steam(client, db_session):
    from unittest.mock import patch

    _signup_and_login(client)
    user = db_session.query(models.User).first()
    user.steamgriddb_api_key = "sgdb-key"
    game = models.Game(title="Bloodborne")
    db_session.add(game)
    db_session.flush()
    release = models.GameRelease(game_id=game.id, platform="PS4", source="manual", external_id=None)
    db_session.add(release)
    db_session.flush()
    entry = models.UserLibraryEntry(user_id=user.id, release_id=release.id, import_source="manual")
    db_session.add(entry)
    db_session.commit()

    with (
        patch("backend.steamgriddb.lookup_by_steam_appid") as m_lookup,
        patch("backend.steamgriddb.search_games", return_value=[{"id": 555, "name": "Bloodborne"}]) as m_search,
        patch("backend.steamgriddb.get_grids_for_game", return_value=[]) as m_grids,
    ):
        r = client.get(f"/integrations/steamgriddb/search?entry_id={entry.id}&image_type=h")
    assert r.status_code == 200
    m_lookup.assert_not_called()
    m_search.assert_called_once_with("sgdb-key", "Bloodborne")
    m_grids.assert_called_once_with("sgdb-key", 555, "h", page=0)


def test_set_cover_override_applies_to_correct_orientation(client, db_session):
    _signup_and_login(client)
    user = db_session.query(models.User).first()
    game = models.Game(title="G")
    db_session.add(game)
    db_session.flush()
    release = models.GameRelease(game_id=game.id, platform="Steam", source="steam", external_id="1")
    db_session.add(release)
    db_session.flush()
    entry = models.UserLibraryEntry(user_id=user.id, release_id=release.id, import_source="manual")
    db_session.add(entry)
    db_session.commit()

    r = client.post(
        f"/library/entries/{entry.id}/cover-override",
        data={"image_type": "v", "url": "https://cdn.sgdb/cover-v.png"},
    )
    assert r.status_code == 200
    ua_v = db_session.query(models.UserArtwork).filter_by(entry_id=entry.id, artwork_type="cover_v").first()
    assert ua_v is not None
    assert ua_v.url == "https://cdn.sgdb/cover-v.png"
    ua_h = db_session.query(models.UserArtwork).filter_by(entry_id=entry.id, artwork_type="cover_h").first()
    assert ua_h is None

    r = client.post(
        f"/library/entries/{entry.id}/cover-override",
        data={"image_type": "h", "url": "https://cdn.sgdb/cover-h.png"},
    )
    assert r.status_code == 200
    ua_h = db_session.query(models.UserArtwork).filter_by(entry_id=entry.id, artwork_type="cover_h").first()
    assert ua_h is not None
    assert ua_h.url == "https://cdn.sgdb/cover-h.png"


def test_set_cover_override_rejects_bad_orientation(client, db_session):
    _signup_and_login(client)
    user = db_session.query(models.User).first()
    game = models.Game(title="G")
    db_session.add(game)
    db_session.flush()
    release = models.GameRelease(game_id=game.id, platform="Steam", source="steam", external_id="1")
    db_session.add(release)
    db_session.flush()
    entry = models.UserLibraryEntry(user_id=user.id, release_id=release.id, import_source="manual")
    db_session.add(entry)
    db_session.commit()

    r = client.post(
        f"/library/entries/{entry.id}/cover-override",
        data={"image_type": "diagonal", "url": "https://x/y.png"},
    )
    assert r.status_code == 400


def test_sgdb_bulk_fill_skips_entries_with_existing_artwork(db_session):
    """An entry with a valid release-level GameArtwork cover_v row should be
    skipped — we don't want to stomp Steam CDN art that works."""
    from backend import steamgriddb

    user = models.User(name="t", username="t", password_hash="x", api_token="tok", steamgriddb_api_key="sgdb-key")
    db_session.add(user)
    db_session.flush()
    game = models.Game(title="Half-Life 2")
    db_session.add(game)
    db_session.flush()
    release = models.GameRelease(game_id=game.id, platform="Steam", source="steam", external_id="220")
    db_session.add(release)
    db_session.flush()
    db_session.add(models.GameArtwork(release_id=release.id, artwork_type="cover_v", source="steam", url="https://steam/cover.jpg"))
    entry = models.UserLibraryEntry(user_id=user.id, release_id=release.id, import_source="steam_import")
    db_session.add(entry)
    db_session.commit()

    result = steamgriddb.bulk_fill_missing(db_session, user, "v")
    assert result == {"filled": 0, "no_candidate": 0, "skipped": 1, "errored": 0}
    ua = db_session.query(models.UserArtwork).filter_by(entry_id=entry.id).first()
    assert ua is None


def test_sgdb_bulk_fill_applies_top_candidate(db_session, monkeypatch):
    from backend import steamgriddb

    user = models.User(name="t", username="t", password_hash="x", api_token="tok", steamgriddb_api_key="sgdb-key")
    db_session.add(user)
    db_session.flush()
    game = models.Game(title="Bloodborne")
    db_session.add(game)
    db_session.flush()
    # Manual entry, no artwork → eligible for fill
    release = models.GameRelease(game_id=game.id, platform="PS4", source="manual", external_id=None)
    db_session.add(release)
    db_session.flush()
    entry = models.UserLibraryEntry(user_id=user.id, release_id=release.id, import_source="manual")
    db_session.add(entry)
    db_session.commit()

    monkeypatch.setattr(steamgriddb, "search_games", lambda k, q: [{"id": 555, "name": "Bloodborne"}])
    monkeypatch.setattr(
        steamgriddb,
        "get_grids_for_game",
        lambda k, gid, o, page=0: [{"url": "https://sgdb/top.png", "thumb": "https://sgdb/t.png"}],
    )

    result = steamgriddb.bulk_fill_missing(db_session, user, "v")
    assert result["filled"] == 1
    ua = db_session.query(models.UserArtwork).filter_by(entry_id=entry.id, artwork_type="cover_v").first()
    assert ua is not None
    assert ua.url == "https://sgdb/top.png"


def test_sgdb_bulk_fill_counts_no_candidate(db_session, monkeypatch):
    from backend import steamgriddb

    user = models.User(name="t", username="t", password_hash="x", api_token="tok", steamgriddb_api_key="sgdb-key")
    db_session.add(user)
    db_session.flush()
    game = models.Game(title="ObscureUnknownGame")
    db_session.add(game)
    db_session.flush()
    release = models.GameRelease(game_id=game.id, platform="Steam", source="steam", external_id="99999999")
    db_session.add(release)
    db_session.flush()
    entry = models.UserLibraryEntry(user_id=user.id, release_id=release.id, import_source="steam_import")
    db_session.add(entry)
    db_session.commit()

    monkeypatch.setattr(steamgriddb, "lookup_by_steam_appid", lambda k, a: None)
    monkeypatch.setattr(steamgriddb, "search_games", lambda k, q: [])

    result = steamgriddb.bulk_fill_missing(db_session, user, "v")
    assert result["no_candidate"] == 1
    assert result["filled"] == 0


def test_sgdb_bulk_fill_one_error_doesnt_abort_run(db_session, monkeypatch):
    """If SGDB blows up on one entry, the rest of the library should still
    get processed."""
    from backend import steamgriddb

    user = models.User(name="t", username="t", password_hash="x", api_token="tok", steamgriddb_api_key="sgdb-key")
    db_session.add(user)
    db_session.flush()
    games = [models.Game(title=f"G{i}") for i in range(3)]
    for g in games:
        db_session.add(g)
    db_session.flush()
    entries = []
    for i, g in enumerate(games):
        r = models.GameRelease(game_id=g.id, platform="Steam", source="steam", external_id=str(100 + i))
        db_session.add(r)
        db_session.flush()
        e = models.UserLibraryEntry(user_id=user.id, release_id=r.id, import_source="steam_import")
        db_session.add(e)
        entries.append(e)
    db_session.commit()

    calls = {"n": 0}

    def lookup(api_key, appid):
        calls["n"] += 1
        if calls["n"] == 2:
            raise RuntimeError("SGDB 500")
        return {"id": int(appid) * 10}

    monkeypatch.setattr(steamgriddb, "lookup_by_steam_appid", lookup)
    monkeypatch.setattr(steamgriddb, "get_grids_for_game", lambda k, gid, o, page=0: [{"url": f"https://sgdb/{gid}.png"}])

    result = steamgriddb.bulk_fill_missing(db_session, user, "v")
    assert result["filled"] == 2
    assert result["errored"] == 1


def test_sgdb_bulk_fill_skips_hidden_entries(db_session, monkeypatch):
    from backend import steamgriddb

    user = models.User(name="t", username="t", password_hash="x", api_token="tok", steamgriddb_api_key="sgdb-key")
    db_session.add(user)
    db_session.flush()
    game = models.Game(title="HiddenGame")
    db_session.add(game)
    db_session.flush()
    release = models.GameRelease(game_id=game.id, platform="Steam", source="steam", external_id="42")
    db_session.add(release)
    db_session.flush()
    entry = models.UserLibraryEntry(user_id=user.id, release_id=release.id, import_source="steam_import", is_hidden=True)
    db_session.add(entry)
    db_session.commit()

    called = {"yes": False}

    def lookup(api_key, appid):
        called["yes"] = True
        return {"id": 1}

    monkeypatch.setattr(steamgriddb, "lookup_by_steam_appid", lookup)

    result = steamgriddb.bulk_fill_missing(db_session, user, "v")
    assert called["yes"] is False
    assert result == {"filled": 0, "no_candidate": 0, "skipped": 0, "errored": 0}


def test_sgdb_fill_missing_endpoint_kicks_off_job(client, db_session, monkeypatch):
    """The endpoint should create a job and return a progress div — it
    shouldn't run the fill synchronously."""
    import asyncio

    _signup_and_login(client)
    user = db_session.query(models.User).first()
    user.steamgriddb_api_key = "sgdb-key"
    db_session.commit()

    created_tasks = []

    def fake_create_task(coro):
        # Don't actually run the background coroutine in the test — we just
        # care that the endpoint queued one. Close it to suppress the
        # "coroutine was never awaited" warning.
        coro.close()
        created_tasks.append(True)
        return None

    monkeypatch.setattr(asyncio, "create_task", fake_create_task)

    r = client.post("/integrations/steamgriddb/fill-missing", data={"image_type": "v"})
    assert r.status_code == 200
    assert "sgdb-fill-status" in r.text  # progress div rendered
    assert created_tasks == [True]


def test_sgdb_fill_missing_endpoint_requires_api_key(client, db_session):
    _signup_and_login(client)
    r = client.post("/integrations/steamgriddb/fill-missing", data={"image_type": "v"})
    assert r.status_code == 422
    assert "API key" in r.text


def test_fetch_owned_appids_raises_on_empty_result(db_session, monkeypatch):
    """Steam returns HTTP 200 with well-formed but empty rgOwnedApps when the
    session cookies are stale/expired, instead of an auth error — must be
    treated as a failure, not "0 apps owned", or DLC sync silently no-ops."""
    from backend import steam

    user = models.User(
        name="t",
        username="t",
        password_hash="x",
        api_token="tok",
        steam_session_id="sess",
        steam_login_secure="login",
    )
    fake_userdata = MagicMock()
    fake_userdata.json.return_value = {"rgOwnedApps": []}
    fake_userdata.raise_for_status.return_value = None
    monkeypatch.setattr(steam.httpx, "get", lambda *a, **k: fake_userdata)

    with pytest.raises(ValueError, match="expired"):
        steam._fetch_owned_appids(user)


# ─── Steam session renewal ──────────────────────────────────────────────────
# The refresh token captured in #208 was stored and never used: every sync a
# day after a capture opened the sign-in window, and Steam asked for the QR
# code again. These pin the trade a browser makes daily -- refresh token in,
# fresh steamLoginSecure out -- and where in a sync it happens.


def _steam_jwt(steamid: str = "76561198000000000", **claims) -> str:
    import base64
    import json

    payload = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
    return f"{steamid}%7C%7Cheader.{payload}.sig"


def _steam_user(**kw) -> "models.User":
    return models.User(name="t", username="t", password_hash="x", api_token="tok", steam_id64="76561198000000000", **kw)


def _in(**delta) -> int:
    import datetime

    return int((datetime.datetime.now(datetime.UTC) + datetime.timedelta(**delta)).timestamp())


def _fake_response(status=200, json_body=None, set_cookies=()):
    import httpx

    headers = [("set-cookie", c) for c in set_cookies]
    if json_body is not None:
        headers.append(("content-type", "application/json; charset=utf-8"))
    return httpx.Response(status, json=json_body, headers=headers, request=httpx.Request("POST", "https://x"))


def test_jwt_claims_reads_prefixed_and_bare_tokens():
    from backend import steam

    assert steam._jwt_claims(_steam_jwt(exp=5))["exp"] == 5
    assert steam._jwt_claims(_steam_jwt(exp=5).replace("%7C%7C", "||"))["exp"] == 5
    assert steam._jwt_claims(_steam_jwt(exp=5).split("%7C%7C")[1])["exp"] == 5
    assert steam._jwt_claims("not-a-jwt") == {}
    assert steam._jwt_claims(None) == {}


def test_access_token_stale_reads_the_exp_claim_with_a_margin():
    """A sync that starts with an hour of validity can outlive it, so the
    token is stale short of its actual expiry; a cookie that does not parse
    falls back to the capture date, and one with neither is not stale (the
    empty-result retry covers it)."""
    import datetime

    from backend import steam

    assert steam.access_token_stale(_steam_user(steam_login_secure=_steam_jwt(exp=_in(hours=1))))
    assert steam.access_token_stale(_steam_user(steam_login_secure=_steam_jwt(exp=_in(hours=-3))))
    assert not steam.access_token_stale(_steam_user(steam_login_secure=_steam_jwt(exp=_in(hours=10))))
    assert steam.access_token_stale(_steam_user(steam_login_secure=None))

    now = datetime.datetime.now(datetime.UTC)
    hours = datetime.timedelta
    assert steam.access_token_stale(_steam_user(steam_login_secure="opaque", steam_cookies_captured_at=now - hours(hours=23)))
    assert not steam.access_token_stale(_steam_user(steam_login_secure="opaque", steam_cookies_captured_at=now - hours(hours=1)))
    assert not steam.access_token_stale(_steam_user(steam_login_secure="opaque"))


def test_renew_session_mints_the_store_cookie_from_the_refresh_token(monkeypatch):
    """finalizelogin with the refresh token as the nonce answers with one
    settoken URL per Steam domain; POSTing the store one sets the new
    steamLoginSecure. The sessionid stays (it is the CSRF cookie the store
    already knows), the capture date moves, and rt_exp is re-read."""
    from backend import steam

    user = _steam_user(steam_session_id="sess", steam_login_secure="old", steam_refresh_token="76561198000000000%7C%7Crefresh.jwt.sig")
    new_secure = _steam_jwt(exp=_in(hours=24), rt_exp=_in(days=150))
    calls = []

    def fake_post(url, files=None, headers=None, timeout=None):
        calls.append((url, {k: v[1] for k, v in files.items()}))
        if url == steam._FINALIZE_LOGIN_URL:
            return _fake_response(
                json_body={
                    "steamID": "76561198000000000",
                    "transfer_info": [
                        {"url": "https://steamcommunity.com/login/settoken", "params": {"nonce": "n1", "auth": "a1"}},
                        {"url": "https://store.steampowered.com/login/settoken", "params": {"nonce": "n2", "auth": "a2"}},
                    ],
                }
            )
        return _fake_response(json_body={"result": 1}, set_cookies=[f"steamLoginSecure={new_secure}; Path=/; Secure; HttpOnly"])

    monkeypatch.setattr(steam.httpx, "post", fake_post)
    steam.renew_session(user)

    assert calls[0][1] == {"nonce": "refresh.jwt.sig", "sessionid": "sess", "redir": "https://steamcommunity.com/login/home/?goto="}
    assert [u for u, _ in calls[1:]] == ["https://store.steampowered.com/login/settoken"], "only the store cookie is used"
    assert calls[1][1] == {"steamID": "76561198000000000", "nonce": "n2", "auth": "a2"}
    assert user.steam_login_secure == new_secure
    assert user.steam_session_id == "sess"
    assert user.steam_cookies_captured_at is not None
    assert user.steam_refresh_expires_at is not None


def test_renew_session_refused_token_is_the_sign_in_again_case(monkeypatch):
    """Only a refresh token Steam refuses should open the sign-in window, so
    that failure keeps the steam_cookies_expired code (via the parent
    class); a network failure or a changed response is not a sign-in
    problem and stays the exception it is."""
    import pytest

    from backend import steam

    user = _steam_user(steam_session_id="sess", steam_login_secure="old", steam_refresh_token="refresh")
    monkeypatch.setattr(steam.httpx, "post", lambda *a, **k: _fake_response(json_body={"error": 15}))
    with pytest.raises(steam.SteamRefreshTokenExpiredError) as exc:
        steam.renew_session(user)
    assert isinstance(exc.value, steam.SteamCookiesExpiredError)
    assert user.steam_login_secure == "old", "nothing is overwritten on refusal"

    community_only = {"transfer_info": [{"url": "https://steamcommunity.com/login/settoken", "params": {}}]}
    monkeypatch.setattr(steam.httpx, "post", lambda *a, **k: _fake_response(json_body=community_only))
    with pytest.raises(RuntimeError, match="store.steampowered.com"):
        steam.renew_session(user)


def test_renew_session_needs_a_refresh_token_that_is_not_already_expired():
    import datetime

    import pytest

    from backend import steam

    with pytest.raises(steam.SteamCookiesExpiredError, match="no sign-in token"):
        steam.renew_session(_steam_user(steam_login_secure="old"))
    gone = datetime.datetime.now(datetime.UTC) - datetime.timedelta(days=1)
    with pytest.raises(steam.SteamRefreshTokenExpiredError):
        steam.renew_session(_steam_user(steam_login_secure="old", steam_refresh_token="r", steam_refresh_expires_at=gone))


def test_owned_appids_renews_a_stale_token_before_the_fetch(db_session, monkeypatch):
    from backend import steam

    user = _steam_user(steam_session_id="sess", steam_login_secure=_steam_jwt(exp=_in(hours=1)), steam_refresh_token="r")
    db_session.add(user)
    db_session.commit()
    seen = []

    def fake_renew(u):
        u.steam_login_secure = "fresh"

    def fake_get(url, cookies=None, headers=None, timeout=None):
        seen.append(cookies["steamLoginSecure"])
        return _fake_response(json_body={"rgOwnedApps": [10, 20]})

    monkeypatch.setattr(steam, "renew_session", fake_renew)
    monkeypatch.setattr(steam.httpx, "get", fake_get)
    assert steam._owned_appids(db_session, user) == {10, 20}
    assert seen == ["fresh"], "the fetch used the renewed cookie"
    db_session.expire(user)
    assert user.steam_login_secure == "fresh", "committed straight away"


def test_owned_appids_retries_once_after_an_empty_library(db_session, monkeypatch):
    """A token that looks fine but is not gets one renewal and one retry;
    a second empty answer is the real failure."""
    import pytest

    from backend import steam

    user = _steam_user(steam_session_id="sess", steam_login_secure=_steam_jwt(exp=_in(hours=10)), steam_refresh_token="r")
    db_session.add(user)
    db_session.commit()
    renewals = []
    answers = [[], [10]]

    def fake_renew(u):
        renewals.append(1)
        u.steam_login_secure = "fresh"

    monkeypatch.setattr(steam, "renew_session", fake_renew)
    monkeypatch.setattr(steam.httpx, "get", lambda *a, **k: _fake_response(json_body={"rgOwnedApps": answers.pop(0)}))
    assert steam._owned_appids(db_session, user) == {10}
    assert renewals == [1]

    answers[:] = [[], []]
    renewals.clear()
    with pytest.raises(steam.SteamCookiesExpiredError):
        steam._owned_appids(db_session, user)
    assert renewals == [1], "renewed once, not in a loop"


def test_owned_appids_without_a_refresh_token_is_the_old_behaviour(db_session, monkeypatch):
    import pytest

    from backend import steam

    user = _steam_user(steam_session_id="sess", steam_login_secure="opaque")
    db_session.add(user)
    db_session.commit()
    monkeypatch.setattr(steam, "renew_session", lambda u: pytest.fail("no refresh token, nothing to renew with"))
    monkeypatch.setattr(steam.httpx, "get", lambda *a, **k: _fake_response(json_body={"rgOwnedApps": []}))
    with pytest.raises(steam.SteamCookiesExpiredError):
        steam._owned_appids(db_session, user)


def test_test_cookies_endpoint_reports_a_renewal(client, db_session, monkeypatch):
    from backend import steam

    token = _signup_and_login(client)
    user = db_session.query(models.User).filter_by(api_token=token).first()
    user.steam_session_id = "sess"
    user.steam_login_secure = "old"
    user.steam_refresh_token = "r"
    db_session.commit()

    def fake_owned(db, u):
        u.steam_login_secure = "fresh"
        return {1, 2, 3}

    monkeypatch.setattr(steam, "_owned_appids", fake_owned)
    r = client.post("/integrations/steam/test-cookies")
    assert r.status_code == 200
    assert "Session valid" in r.text and "3 owned apps" in r.text and "renewed" in r.text

    def refused(db, u):
        raise steam.SteamRefreshTokenExpiredError("The Steam sign-in token was refused — sign in to Steam again, then retry.")

    monkeypatch.setattr(steam, "_owned_appids", refused)
    assert "sign in to Steam again" in client.post("/integrations/steam/test-cookies").text


def test_fill_import_candidate_thumbnails_applies_top_result(db_session, monkeypatch):
    from backend import steamgriddb

    user = models.User(name="t", username="t", password_hash="x", api_token="tok", steamgriddb_api_key="sgdb-key")
    db_session.add(user)
    db_session.flush()
    candidate = models.ImportCandidate(
        user_id=user.id,
        raw_title="Castlevania 3",
        raw_platform="NES",
        status="pending",
        proposed_action="create_new",
    )
    db_session.add(candidate)
    db_session.commit()

    monkeypatch.setattr(steamgriddb, "search_games", lambda k, q: [{"id": 555, "name": "Castlevania III"}])
    monkeypatch.setattr(steamgriddb, "get_grids_for_game", lambda k, gid, orientation, page=0: [{"url": "https://sgdb/top.png"}])

    result = steamgriddb.fill_import_candidate_thumbnails(db_session, user)
    assert result == {"filled": 1, "no_candidate": 0, "errored": 0}
    db_session.refresh(candidate)
    assert candidate.thumbnail_url == "https://sgdb/top.png"


def test_fill_import_candidate_thumbnails_skips_already_filled_and_confirmed(db_session, monkeypatch):
    from backend import steamgriddb

    user = models.User(name="t", username="t", password_hash="x", api_token="tok", steamgriddb_api_key="sgdb-key")
    db_session.add(user)
    db_session.flush()
    already_filled = models.ImportCandidate(
        user_id=user.id,
        raw_title="Already filled",
        raw_platform="NES",
        status="pending",
        proposed_action="create_new",
        thumbnail_url="https://sgdb/existing.png",
    )
    confirmed = models.ImportCandidate(
        user_id=user.id,
        raw_title="Confirmed entry",
        raw_platform="NES",
        status="confirmed",
        proposed_action="create_new",
    )
    matched = models.ImportCandidate(
        user_id=user.id,
        raw_title="Already matched",
        raw_platform="NES",
        status="pending",
        proposed_action="add_to_existing",
    )
    db_session.add_all([already_filled, confirmed, matched])
    db_session.commit()

    calls = []
    monkeypatch.setattr(steamgriddb, "search_games", lambda k, q: calls.append(q) or [])

    result = steamgriddb.fill_import_candidate_thumbnails(db_session, user)
    assert result == {"filled": 0, "no_candidate": 0, "errored": 0}
    assert calls == []


def test_fill_import_candidate_thumbnails_counts_no_candidate(db_session, monkeypatch):
    from backend import steamgriddb

    user = models.User(name="t", username="t", password_hash="x", api_token="tok", steamgriddb_api_key="sgdb-key")
    db_session.add(user)
    db_session.flush()
    candidate = models.ImportCandidate(
        user_id=user.id,
        raw_title="Totally Obscure Game",
        raw_platform="NES",
        status="pending",
        proposed_action="needs_review",
    )
    db_session.add(candidate)
    db_session.commit()

    monkeypatch.setattr(steamgriddb, "search_games", lambda k, q: [])

    result = steamgriddb.fill_import_candidate_thumbnails(db_session, user)
    assert result == {"filled": 0, "no_candidate": 1, "errored": 0}
    db_session.refresh(candidate)
    assert candidate.thumbnail_url is None


def test_sgdb_bulk_fill_all_resolves_game_once_and_fills_every_type(db_session, monkeypatch):
    from backend import steamgriddb

    user = models.User(name="t", username="t", password_hash="x", api_token="tok", steamgriddb_api_key="sgdb-key")
    db_session.add(user)
    db_session.flush()
    game = models.Game(title="Bloodborne")
    db_session.add(game)
    db_session.flush()
    release = models.GameRelease(game_id=game.id, platform="PS4", source="manual", external_id=None)
    db_session.add(release)
    db_session.flush()
    entry = models.UserLibraryEntry(user_id=user.id, release_id=release.id, import_source="manual")
    db_session.add(entry)
    db_session.commit()

    calls = {"search": 0}

    def fake_search(k, q):
        calls["search"] += 1
        return [{"id": 555, "name": "Bloodborne"}]

    monkeypatch.setattr(steamgriddb, "search_games", fake_search)
    monkeypatch.setattr(steamgriddb, "get_grids_for_game", lambda k, gid, o, page=0: [{"url": f"https://sgdb/{o}.png"}])
    monkeypatch.setattr(steamgriddb, "get_heroes_for_game", lambda k, gid, page=0: [{"url": "https://sgdb/hero.png"}])
    monkeypatch.setattr(steamgriddb, "get_logos_for_game", lambda k, gid, page=0: [{"url": "https://sgdb/logo.png"}])

    result = steamgriddb.bulk_fill_all_missing(db_session, user)
    assert result["filled"] == 4
    # The SGDB game is resolved ONCE per entry, not once per type.
    assert calls["search"] == 1
    for at in ("cover_v", "cover_h", "hero", "logo"):
        assert db_session.query(models.UserArtwork).filter_by(entry_id=entry.id, artwork_type=at).count() == 1
    assert all(result["per_type"][t]["filled"] == 1 for t in steamgriddb.IMAGE_TYPES)


def test_search_games_encodes_colon_titles(monkeypatch):
    """Titles whose pre-colon segment parses as a URL scheme (no space) used to
    be mangled: 'BioShock: The Collection' searched for ' The Collection'. The
    whole title must be percent-encoded into one path segment instead."""
    from backend import steamgriddb

    captured = {}

    class _Resp:
        def raise_for_status(self):
            return None

        def json(self):
            return {"data": []}

    def fake_get(url, **kwargs):
        captured["url"] = url
        return _Resp()

    monkeypatch.setattr(steamgriddb.httpx, "get", fake_get)
    steamgriddb.search_games("key", "BioShock: The Collection")
    # The full title survives, encoded — not truncated to " The Collection".
    assert captured["url"].endswith("/search/autocomplete/BioShock%3A%20The%20Collection")


def test_bulk_fill_all_missing_scopes_to_sources(db_session, monkeypatch):
    """sources={'psn'} must fill only PSN-source entries and leave a Steam
    entry (also missing art) untouched — the post-import auto-fill scope."""
    from backend import steamgriddb

    user = models.User(name="t", username="t", password_hash="x", api_token="tok", steamgriddb_api_key="sgdb-key")
    db_session.add(user)
    db_session.flush()

    psn_game = models.Game(title="Bloodborne")
    steam_game = models.Game(title="Half-Life 2")
    db_session.add_all([psn_game, steam_game])
    db_session.flush()
    psn_rel = models.GameRelease(game_id=psn_game.id, platform="PS4", source="psn", external_id="CUSA00900")
    steam_rel = models.GameRelease(game_id=steam_game.id, platform="Steam", source="steam", external_id="220")
    db_session.add_all([psn_rel, steam_rel])
    db_session.flush()
    psn_entry = models.UserLibraryEntry(user_id=user.id, release_id=psn_rel.id, import_source="psn_import")
    steam_entry = models.UserLibraryEntry(user_id=user.id, release_id=steam_rel.id, import_source="steam_import")
    db_session.add_all([psn_entry, steam_entry])
    db_session.commit()

    searched = []
    monkeypatch.setattr(steamgriddb, "search_games", lambda k, q: searched.append(q) or [{"id": 1, "name": q}])
    monkeypatch.setattr(steamgriddb, "get_grids_for_game", lambda k, gid, o, page=0: [{"url": f"https://sgdb/{o}.png"}])
    monkeypatch.setattr(steamgriddb, "get_heroes_for_game", lambda k, gid, page=0: [{"url": "https://sgdb/hero.png"}])
    monkeypatch.setattr(steamgriddb, "get_logos_for_game", lambda k, gid, page=0: [{"url": "https://sgdb/logo.png"}])

    result = steamgriddb.bulk_fill_all_missing(db_session, user, sources={"psn"})

    # Only the PSN entry was looked up and filled.
    assert searched == ["Bloodborne"]
    assert result["filled"] == 4
    assert db_session.query(models.UserArtwork).filter_by(entry_id=psn_entry.id).count() == 4
    assert db_session.query(models.UserArtwork).filter_by(entry_id=steam_entry.id).count() == 0


def test_sgdb_fill_all_endpoint_requires_key(client, db_session, monkeypatch):
    # The endpoint create_task()s the runner, which opens its own real
    # SessionLocal — stub it so the test doesn't fire a real fill.
    from backend import integrations, jobs

    jobs.clear_all()  # module-level registry persists across tests (same user id=1)

    async def _noop(job_id, user_id):
        return None

    monkeypatch.setattr(integrations, "_run_sgdb_fill_all_job", _noop)

    token = _signup_and_login(client)
    r = client.post("/integrations/steamgriddb/fill-all")
    assert r.status_code == 422
    assert b"API key" in r.content

    user = db_session.query(models.User).filter_by(api_token=token).first()
    user.steamgriddb_api_key = "k"
    db_session.commit()
    r = client.post("/integrations/steamgriddb/fill-all")
    assert r.status_code == 200


def test_enrichment_pause_is_refcounted_not_a_flag(monkeypatch):
    """A PSN sync chains follow-up jobs that deliberately overlap. With a plain
    bool, the FIRST to finish resumed the enrichment and artwork-verification
    workers while the others were still writing — three writers on one SQLite
    connection, which is the contention behind the post-import freeze."""
    from backend import worker_state

    monkeypatch.setattr(worker_state, "_pause_depth", 0)
    assert worker_state.is_paused() is False

    worker_state.pause_enrichment()  # sync starts
    worker_state.pause_enrichment()  # chained artwork fill starts
    assert worker_state.is_paused() is True

    worker_state.resume_enrichment()  # the fast one finishes first
    assert worker_state.is_paused() is True, "still paused while the other job writes"

    worker_state.resume_enrichment()  # last one finishes
    assert worker_state.is_paused() is False


def test_resume_cannot_drive_the_counter_negative(monkeypatch):
    """An unbalanced resume must not leave the worker permanently paused."""
    from backend import worker_state

    monkeypatch.setattr(worker_state, "_pause_depth", 0)
    worker_state.resume_enrichment()
    worker_state.resume_enrichment()
    worker_state.pause_enrichment()
    assert worker_state.is_paused() is True
    worker_state.resume_enrichment()
    assert worker_state.is_paused() is False


def test_sync_kickoff_reports_as_a_toast(client, db_session):
    """The Tools cards post with hx-swap="none" and no target, so an inline
    flash body had nowhere to land — pressing Sync during another sync did
    nothing visible. Kickoff answers with an OOB toast instead."""
    from backend import jobs, models

    token = _signup_and_login(client)
    user = db_session.query(models.User).filter_by(api_token=token).first()
    user.psn_npsso, user.psn_online_id = "n" * 64, "dude"
    db_session.commit()
    jobs.clear_all()

    # Something already running -> 409, and the reason arrives as a toast.
    jobs.update(jobs.create(user_id=user.id, kind="steam_sync_full", label="Steam sync").id, status=jobs.JobStatus.RUNNING)
    r = client.post("/integrations/psn/sync")
    assert r.status_code == 409
    assert b'hx-swap-oob="beforeend:#toast-container"' in r.content
    # Warning, not danger: nothing broke, it just didn't happen.
    assert b"toast-warning" in r.content
    assert b"Steam sync is already running" in r.content
    jobs.clear_all()


def test_htmx_is_told_to_deliver_those_error_toasts():
    """htmx drops non-2xx responses by default, OOB content included — so the
    toast above would never render without an explicit beforeSwap allowance."""
    js = open("frontend/static/js/app.js").read()
    assert "htmx:beforeSwap" in js
    seg = js[js.index("htmx:beforeSwap") : js.index("function cgtToast(")]
    assert "409" in seg and "422" in seg
    assert "shouldSwap = true" in seg


def test_kickoff_and_completion_use_distinct_toast_kinds(client, db_session, monkeypatch):
    """Starting a sync is information, not success — nothing has finished yet.
    Being turned away is a warning, not a failure.

    The kickoff is stubbed rather than really launched: a live background task
    races the assertions (it can finish, or die on no network, before the second
    request lands) and outlives the test database."""
    from backend import integrations, jobs, models

    token = _signup_and_login(client)
    user = db_session.query(models.User).filter_by(api_token=token).first()
    user.psn_npsso, user.psn_online_id = "n" * 64, "dude"
    db_session.commit()
    jobs.clear_all()

    async def _noop(job_id, user_id, kind):
        return None

    monkeypatch.setattr(integrations, "_run_sync_job", _noop)

    started = client.post("/integrations/psn/sync")
    assert started.status_code == 200
    assert b"toast-info" in started.content
    assert b"toast-success" not in started.content

    # That job is still pending, so a second request is turned away.
    jobs.update(jobs.active_jobs_for(user.id)[0].id, status=jobs.JobStatus.RUNNING)
    rejected = client.post("/integrations/psn/sync")
    assert rejected.status_code == 409
    assert b"toast-warning" in rejected.content
    jobs.clear_all()


def test_unhandled_job_kind_never_claims_to_be_steam(db_session):
    """The fallback used to read "Steam job complete" for ANY unmapped kind, so
    psn_review_art — chained off a PSN sync — announced itself as a finished
    Steam sync with Steam totals attached."""
    from backend import integrations, models

    user = db_session.query(models.User).first() or models.User(name="f", username="f", password_hash="x", api_token="ftok")
    if user.id is None:
        db_session.add(user)
        db_session.commit()

    msg = integrations._format_sync_result(db_session, user, "psn_review_art", {"filled": 3, "no_candidate": 1})
    assert msg.startswith("PSN review artwork complete")
    assert "Steam" not in msg

    unknown = integrations._format_sync_result(db_session, user, "brand_new_kind", {})
    assert "Steam" not in unknown
    assert "complete" in unknown


def test_js_toast_supports_the_same_kinds_as_the_server():
    """Both builders must agree, or a JS-raised warning silently renders as a
    success — which is how the transparent-green toast happened."""
    js = open("frontend/static/js/app.js").read()
    fn = js[js.index("function cgtToast(") : js.index("function _initToast(")]
    for kind in ("danger", "warning", "info"):
        assert f"'{kind}'" in fn, kind
    css = open("frontend/static/css/theme.css").read()
    for kind in ("success", "danger", "warning", "info"):
        assert f".toast.toast-{kind}" in css, kind


def test_chained_enrichment_does_not_block_a_sync(client, db_session, monkeypatch):
    """A PSN sync chains artwork, store metadata and review art. Store metadata
    is rate-limited to ~1s per release, so on a real library that is many
    minutes during which a Steam sync was simply refused — by a job the user
    never started and, worse, couldn't see."""
    from backend import integrations, jobs, models

    token = _signup_and_login(client)
    user = db_session.query(models.User).filter_by(api_token=token).first()
    user.psn_npsso, user.psn_online_id = "n" * 64, "dude"
    db_session.commit()

    async def _noop(job_id, user_id, kind):
        return None

    monkeypatch.setattr(integrations, "_run_sync_job", _noop)

    for kind, label in (("sgdb_fill_all", "Artwork fill"), ("psn_store_refresh", "Store metadata"), ("psn_review_art", "Review artwork")):
        jobs.clear_all()
        jobs.update(jobs.create(user_id=user.id, kind=kind, label=label).id, status=jobs.JobStatus.RUNNING)
        r = client.post("/integrations/psn/sync")
        assert r.status_code == 200, f"{kind} should not block a crawl"
    jobs.clear_all()


def test_another_crawl_still_blocks(client, db_session, monkeypatch):
    """Two crawls at once is the case the guard exists for."""
    from backend import integrations, jobs, models

    token = _signup_and_login(client)
    user = db_session.query(models.User).filter_by(api_token=token).first()
    user.psn_npsso, user.psn_online_id = "n" * 64, "dude"
    db_session.commit()

    async def _noop(job_id, user_id, kind):
        return None

    monkeypatch.setattr(integrations, "_run_sync_job", _noop)
    jobs.clear_all()
    jobs.update(jobs.create(user_id=user.id, kind="steam_sync_full", label="Steam sync").id, status=jobs.JobStatus.RUNNING)
    r = client.post("/integrations/psn/sync")
    assert r.status_code == 409
    assert b"Steam sync is already running" in r.content
    jobs.clear_all()


def test_every_job_service_has_somewhere_to_report(client, db_session):
    """The poller emits one OOB target per service. A service with no landing
    element on the page is a job that runs invisibly — which is how the chained
    artwork fill ended up blocking a button with nothing on screen to explain
    it."""
    import re

    from backend import models

    token = _signup_and_login(client)
    user = db_session.query(models.User).filter_by(api_token=token).first()
    # Both cards must be in their connected branch — that's where the
    # per-service indicators live, and it's the only state where those jobs run.
    user.steam_id64, user.steam_api_key = "7656119", "k" * 32
    user.psn_npsso, user.psn_online_id = "n" * 64, "dude"
    db_session.commit()
    poller = client.get("/integrations/jobs/poll").text
    emitted = set(re.findall(r'id="sync-indicator-(\w+)"', poller))
    tools = set(re.findall(r'id="sync-indicator-(\w+)"', client.get("/tools").text))
    assert emitted <= tools, f"no landing element for: {sorted(emitted - tools)}"


def test_steam_capture_stores_the_refresh_token_and_its_expiry(client, db_session):
    """steamLoginSecure is a 24-hour access token — its own claims say so, and
    they carry rt_exp naming the refresh token's expiry months out. Capturing
    only the access token is why the desktop app wanted a Steam sign-in daily
    while a browser went 89 days without one (#208).

    The refresh token lives on login.steampowered.com, not on store. or
    community., which is why capturing the store cookies never picked it up.
    """
    import base64
    import datetime
    import json

    token = _signup_and_login(client)
    user = db_session.query(models.User).filter_by(api_token=token).first()

    rt_exp = int((datetime.datetime.now(datetime.UTC) + datetime.timedelta(days=120)).timestamp())
    claims = {"aud": ["web:store"], "exp": 1, "iat": 0, "rt_exp": rt_exp}
    payload = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
    login_secure = f"76561198000000000||header.{payload}.sig"

    resp = client.post(
        "/integrations/steam/cookies",
        data={"steam_session_id": "abc123", "steam_login_secure": login_secure, "steam_refresh": "refresh-token-value"},
    )
    assert resp.status_code == 200

    db_session.refresh(user)
    assert user.steam_refresh_token == "refresh-token-value", "the long-lived half must be stored"
    assert user.steam_cookies_captured_at is not None, "PSN tracks this; Steam had no equivalent"
    assert user.steam_refresh_expires_at is not None, "rt_exp must be read off the access token"
    # Read from the token rather than guessed — roughly 120 days out.
    days = (user.steam_refresh_expires_at.replace(tzinfo=datetime.UTC) - datetime.datetime.now(datetime.UTC)).days
    assert 118 <= days <= 121, f"expiry should come from rt_exp, got {days} days"


def test_steam_capture_survives_a_token_it_cannot_read(client, db_session):
    """The token's shape is Steam's to change. An unreadable one must still save
    the session — worst case the app knows less about when it dies, which is
    exactly where it was before (#208)."""
    token = _signup_and_login(client)
    user = db_session.query(models.User).filter_by(api_token=token).first()

    resp = client.post(
        "/integrations/steam/cookies",
        data={"steam_session_id": "abc123", "steam_login_secure": "not-a-jwt-at-all", "steam_refresh": "still-stored"},
    )
    assert resp.status_code == 200

    db_session.refresh(user)
    assert user.steam_login_secure == "not-a-jwt-at-all", "the session still saves"
    assert user.steam_refresh_token == "still-stored"
    assert user.steam_refresh_expires_at is None, "unknown expiry, not an error"


def test_clearing_steam_credentials_drops_the_refresh_token_too(client, db_session):
    """ "Clear credentials" has to mean it. The refresh token is the credential
    that outlives everything else, so leaving it behind would keep a working
    Steam session for an account the user just disconnected (#208)."""
    import datetime

    token = _signup_and_login(client)
    user = db_session.query(models.User).filter_by(api_token=token).first()
    user.steam_api_key = "KEY"
    user.steam_session_id = "sess"
    user.steam_login_secure = "login"
    user.steam_refresh_token = "the-long-lived-one"
    user.steam_refresh_expires_at = datetime.datetime.now() + datetime.timedelta(days=100)
    user.steam_cookies_captured_at = datetime.datetime.now()
    db_session.commit()

    client.post(
        "/integrations/steam/credentials",
        data={"steam_api_key": "", "steam_session_id": "", "steam_login_secure": ""},
    )

    db_session.refresh(user)
    assert user.steam_refresh_token is None
    assert user.steam_refresh_expires_at is None
    assert user.steam_cookies_captured_at is None


def test_saving_the_api_key_does_not_restamp_the_capture_date(client, db_session):
    """The form re-posts the session cookies whenever anything in it is saved.
    Re-recording them would push "Captured <date>" forward without a capture
    having happened, making the session look fresher than it is."""
    import datetime

    token = _signup_and_login(client)
    user = db_session.query(models.User).filter_by(api_token=token).first()
    captured = datetime.datetime.now() - datetime.timedelta(days=3)
    user.steam_session_id = "sess"
    user.steam_login_secure = "login"
    user.steam_cookies_captured_at = captured
    db_session.commit()

    client.post(
        "/integrations/steam/credentials",
        data={"steam_api_key": "NEWKEY", "steam_session_id": "sess", "steam_login_secure": "login"},
    )

    db_session.refresh(user)
    assert user.steam_api_key == "NEWKEY"
    assert user.steam_cookies_captured_at == captured, "unchanged cookies must not restamp the date"


def test_sgdb_prefers_the_result_whose_year_matches_igdb(monkeypatch):
    """SGDB returns two "God of War" games, 2005 and 2018, both named exactly
    that. The title cannot choose between them; IGDB's year can (#215)."""
    import datetime

    from backend import steamgriddb as sgdb

    def ts(y, m, d):
        return int(datetime.datetime(y, m, d, tzinfo=datetime.UTC).timestamp())

    results = [
        {"id": 36454, "name": "God of War", "release_date": ts(2005, 3, 22)},
        {"id": 5254321, "name": "God of War", "release_date": ts(2018, 4, 20)},
    ]
    monkeypatch.setattr(sgdb, "search_games", lambda key, term: results)
    monkeypatch.setattr(sgdb, "fetch_images_for_game", lambda key, gid, t, page=0: [{"url": f"art-{gid}"}])

    game, _ = sgdb.find_game_art("k", "God of War", "h", year=2018)
    assert game["id"] == 5254321
    # The 2009 HD remaster is nearer the 2005 original than the 2018 game.
    game, _ = sgdb.find_game_art("k", "God of War", "h", year=2009)
    assert game["id"] == 36454
    # No year known: SGDB's order stands, as before.
    game, _ = sgdb.find_game_art("k", "God of War", "h")
    assert game["id"] == 36454
    # Results without a date cannot compete and do not break the choice.
    monkeypatch.setattr(sgdb, "search_games", lambda key, term: [{"id": 1, "name": "God of War"}] + results)
    game, _ = sgdb.find_game_art("k", "God of War", "h", year=2018)
    assert game["id"] == 5254321
    # The year decides ONLY among same-named results. A different title with
    # a nearer year never beats the exact one.
    monkeypatch.setattr(
        sgdb,
        "search_games",
        lambda key, term: [
            {"id": 10, "name": "Alan Wake Remastered", "release_date": ts(2021, 10, 5)},
            {"id": 11, "name": "Alan Wake II", "release_date": ts(2023, 10, 27)},
        ],
    )
    game, _ = sgdb.find_game_art("k", "Alan Wake Remastered", "h", year=2023)
    assert game["id"] == 10


# --- base games from Steam's app records ---


def _steam_dlc(db, appid, title, *, is_dlc=True, fetched=True, **game):
    row = models.Game(title=title, is_dlc=is_dlc, **game)
    db.add(row)
    db.flush()
    stamp = datetime.datetime.now(datetime.UTC) if fetched else None
    release = models.GameRelease(game_id=row.id, platform="Steam", source="steam", external_id=str(appid), metadata_fetched_at=stamp)
    if not is_dlc:
        release.raw_data = {"playtime_forever": 0}  # in Steam's games list
    db.add(release)
    db.commit()
    return release


def _app_info(monkeypatch, answers):
    asked = []

    def fetch(appid):
        asked.append(appid)
        return answers.get(appid, {"type": "", "parent": ""})

    monkeypatch.setattr(steam, "_fetch_app_info", fetch)
    monkeypatch.setattr(steam.time, "sleep", lambda s: None)
    return asked


def test_delisted_dlc_gets_its_base_game_from_app_records(db_session, monkeypatch):
    base = _steam_dlc(db_session, 829110, "LEGO DC Super-Villains", is_dlc=False)
    pack = _steam_dlc(db_session, 870274, "LEGO Aquaman Movie Level Pack 1")
    asked = _app_info(monkeypatch, {870274: {"type": "DLC", "parent": "829110"}})
    assert steam.link_dlc_parents(db_session) == 0
    assert pack.game.parent_id == base.game_id
    steam.link_dlc_parents(db_session)
    assert asked == [870274]


def test_app_records_are_asked_once_even_with_no_answer(db_session, monkeypatch):
    unowned = _steam_dlc(db_session, 1, "Pack For A Game You Don't Have")
    _steam_dlc(db_session, 2, "Forgotten Pack")
    asked = _app_info(monkeypatch, {1: {"type": "DLC", "parent": "999"}})
    assert steam.link_dlc_parents(db_session) == 0
    assert steam.link_dlc_parents(db_session) == 0
    assert sorted(asked) == [1, 2]
    assert unowned.game.parent_id is None and unowned.raw_data["app_info"]["parent"] == "999"


def test_app_records_only_asked_where_the_store_left_a_gap(db_session, monkeypatch):
    base = _steam_dlc(db_session, 10, "Base", is_dlc=False)
    _steam_dlc(db_session, 11, "Linked Pack", parent_id=base.game_id)
    _steam_dlc(db_session, 12, "Unlinked By Hand", parent_id_user_set=True)
    _steam_dlc(db_session, 13, "Store Not Asked Yet", fetched=False)
    asked = _app_info(monkeypatch, {})
    assert steam.link_dlc_parents(db_session) == 0
    assert asked == []


def test_app_records_never_link_a_full_game(db_session, monkeypatch):
    _steam_dlc(db_session, 20, "Dead Island", is_dlc=False)
    game = _steam_dlc(db_session, 21, "Dead Inside")
    _app_info(monkeypatch, {21: {"type": "Game", "parent": "20"}})
    steam.link_dlc_parents(db_session)
    assert game.game.parent_id is None and game.game.is_dlc is False


def test_app_records_outage_leaves_dlc_to_ask_again(db_session, monkeypatch):
    pack = _steam_dlc(db_session, 30, "Pack")

    def down(appid):
        raise httpx.ConnectError("down")

    monkeypatch.setattr(steam, "_fetch_app_info", down)
    with pytest.raises(httpx.ConnectError):
        steam.link_dlc_parents(db_session)
    db_session.rollback()
    assert pack.raw_data is None and steam._without_base_game(db_session).count() == 1


def test_app_info_request_says_nothing_about_the_user(monkeypatch):
    sent = {}

    def get(url, **kw):
        sent.update(url=url, **kw)
        body = {"status": "success", "data": {"870274": {"common": {"type": "DLC"}, "extended": {"dlcforappid": "829110"}}}}
        return httpx.Response(200, json=body, request=httpx.Request("GET", url))

    monkeypatch.setattr(steam.httpx, "get", get)
    assert steam._fetch_app_info(870274) == {"name": "", "type": "DLC", "parent": "829110"}
    assert sent == {"url": "https://api.steamcmd.net/v1/info/870274", "timeout": 20}


def test_base_game_picked_by_hand_mid_lookup_wins(db_session, monkeypatch):
    _steam_dlc(db_session, 40, "Steam's Answer", is_dlc=False)
    mine = _steam_dlc(db_session, 41, "My Answer", is_dlc=False)
    pack = _steam_dlc(db_session, 42, "Pack")

    def fetch(appid):
        db_session.query(models.Game).filter_by(id=pack.game_id).update(
            {"parent_id": mine.game_id, "parent_id_user_set": True}, synchronize_session=False
        )
        db_session.commit()
        return {"type": "DLC", "parent": "40"}

    monkeypatch.setattr(steam, "_fetch_app_info", fetch)
    monkeypatch.setattr(steam.time, "sleep", lambda s: None)
    steam.link_dlc_parents(db_session)
    assert pack.game.parent_id == mine.game_id


def test_full_sync_does_not_turn_a_steam_game_back_into_dlc(db_session):
    """BRINK: owned, but missing from GetOwnedGames, so every full sync used to
    mark it as DLC again after the store lookup had cleared it."""
    user = models.User(name="t", username="t", password_hash="x", api_token="tok")
    db_session.add(user)
    stored = _steam_dlc(db_session, 50, "BRINK", is_dlc=False)
    stored.raw_data = {"appdetails": {"type": "game"}}
    delisted = _steam_dlc(db_session, 51, "Soul Saga")
    delisted.raw_data = {"app_info": {"type": "Game", "parent": ""}}
    beta = _steam_dlc(db_session, 52, "Hitman Beta")
    beta.raw_data = {"appdetails": {"type": "game"}}
    by_hand = _steam_dlc(db_session, 53, "Mine", is_dlc_user_set=True)
    by_hand.raw_data = {"appdetails": {"type": "game"}}
    unknown = _steam_dlc(db_session, 54, "No Answer", is_dlc=False)
    db_session.commit()
    steam._import_dlc(db_session, user, {50, 51, 52, 53, 54}, {})
    assert [r.game.is_dlc for r in (stored, delisted, beta, by_hand, unknown)] == [False, False, True, True, True]


def test_pack_is_linked_once_its_base_game_arrives(db_session, monkeypatch):
    pack = _steam_dlc(db_session, 61, "Bretonnia")
    asked = _app_info(monkeypatch, {61: {"type": "DLC", "parent": "60"}})
    steam.link_dlc_parents(db_session)
    assert pack.game.parent_id is None
    base = _steam_dlc(db_session, 60, "Total War: WARHAMMER II", is_dlc=False)
    steam.link_dlc_parents(db_session)
    assert pack.game.parent_id == base.game_id and asked == [61]


def test_tools_the_store_calls_games_are_left_alone(db_session):
    tool = _steam_dlc(db_session, 70, "OBS Studio")
    tool.raw_data = {"appdetails": {"type": "game"}, "app_info": {"type": "Application", "parent": ""}}
    db_session.commit()
    steam.settle_dlc(db_session)
    assert tool.game.is_dlc is True


def test_nameless_dlc_is_named_and_judged_again(db_session, monkeypatch):
    user = _dlc_rule_user(db_session)
    base = _steam_entry(db_session, user, 80, "Train Sim World 7", listed=True, is_dlc=False)
    route = _steam_entry(db_session, user, 81, "App 81", listed=False, is_dlc=True, hidden=True)
    skins = _steam_entry(db_session, user, 82, "App 82", listed=False, is_dlc=True, hidden=True)
    unknown = _steam_entry(db_session, user, 83, "App 83", listed=False, is_dlc=True)
    by_hand = _steam_entry(db_session, user, 84, "App 84", listed=False, is_dlc=True, hidden=True)
    by_hand.is_hidden_user_set = True
    for e in (route, skins, unknown, by_hand):
        e.release.metadata_fetched_at = datetime.datetime.now(datetime.UTC)
    db_session.commit()
    _app_info(
        monkeypatch,
        {
            81: {"name": "Dresden Route Add-On", "type": "DLC", "parent": "80"},
            82: {"name": "Season Pass", "type": "DLC", "parent": "80"},
            84: {"name": "Another Route", "type": "DLC", "parent": "80"},
        },
    )
    steam.link_dlc_parents(db_session)
    entries = [route, skins, unknown, by_hand]
    assert [e.release.game.title for e in entries] == ["Dresden Route Add-On", "Season Pass", "App 83", "Another Route"]
    assert [e.is_hidden for e in entries] == [False, True, True, True]
    assert [e.release.game.parent_id for e in entries] == [base.release.game_id, base.release.game_id, None, base.release.game_id]


def test_store_page_of_another_app_is_not_believed(db_session, monkeypatch):
    """Tomb Raider's outfits have no store page, so the store answers with Tomb
    Raider's. They were named after it, made games, and handed its DLC."""
    base = _steam_dlc(db_session, 90, "Shadow of the Tomb Raider", is_dlc=False)
    outfit = _steam_dlc(db_session, 91, "App 91")
    other = _steam_dlc(db_session, 92, "Some DLC")
    page = {"type": "game", "name": "Shadow of the Tomb Raider", "steam_appid": 90, "dlc": [92]}
    steam.apply_appdetails(db_session, outfit, page)
    db_session.commit()
    assert (outfit.game.title, outfit.game.is_dlc, other.game.parent_id) == ("App 91", True, None)
    _app_info(monkeypatch, {91: {"name": "Explorer Outfit", "type": "DLC", "parent": "90"}})
    steam.link_dlc_parents(db_session)
    assert (outfit.game.title, outfit.game.is_dlc, outfit.game.parent_id) == ("Explorer Outfit", True, base.game_id)


def test_app_records_outrank_the_store_on_what_is_dlc(db_session, monkeypatch):
    """The store types each SEGA Mega Drive Classics game as a game."""
    base = _steam_dlc(db_session, 95, "SEGA Mega Drive & Genesis Classics", is_dlc=False)
    fresh = _steam_dlc(db_session, 96, "Gunstar Heroes")
    cleared = _steam_dlc(db_session, 97, "Altered Beast", is_dlc=False)
    cleared.raw_data = None
    _steam_dlc(db_session, 98, "Listed Game", is_dlc=False)
    for r in (fresh, cleared):
        steam.apply_appdetails(db_session, r, {"type": "game", "name": r.game.title, "steam_appid": int(r.external_id or 0)})
    db_session.commit()
    dlc = {"type": "DLC", "parent": "95"}
    asked = _app_info(monkeypatch, {96: dlc, 97: dlc, 95: {"type": "Game", "parent": ""}})
    steam.link_dlc_parents(db_session)
    assert [(r.game.is_dlc, r.game.parent_id) for r in (fresh, cleared)] == [(True, base.game_id)] * 2
    assert base.game.is_dlc is False and 98 not in asked


def test_beta_the_records_call_a_game_stays_one(db_session):
    beta = _steam_dlc(db_session, 99, "Crucible Beta", is_dlc=False)
    for listed in ({}, {"playtime_forever": 0}):
        beta.raw_data = {"app_info": {"type": "Game", "parent": ""}, **listed}
        steam.apply_appdetails(db_session, beta, {"type": "game", "name": "Crucible Beta", "steam_appid": 99})
        assert beta.game.is_dlc is False


def test_sync_does_not_call_software_dlc(db_session):
    user = _dlc_rule_user(db_session)
    app = _steam_entry(db_session, user, 101, "GraviSound", listed=False, is_dlc=False)
    app.release.raw_data = {"app_info": {"type": "Application", "parent": ""}}
    db_session.commit()
    steam._import_dlc(db_session, user, {101}, {})
    assert app.release.game.is_dlc is False


def test_playtest_is_hidden():
    assert steam._should_auto_hide("Berserk Boy Playtest", {"type": "game"}, False) is True


def test_software_without_a_base_game_is_hidden(db_session, monkeypatch):
    user = _dlc_rule_user(db_session)
    tool = _steam_entry(db_session, user, 100, "GlassWire", listed=False, is_dlc=True)
    tool.release.metadata_fetched_at = datetime.datetime.now(datetime.UTC)
    db_session.commit()
    _app_info(monkeypatch, {100: {"type": "Application", "parent": ""}})
    steam.link_dlc_parents(db_session)
    assert tool.is_hidden is True
    steam._reconcile_dlc(tool.release, {"type": "game", "steam_appid": 100})  # what the store calls it
    assert tool.release.game.is_dlc is True
