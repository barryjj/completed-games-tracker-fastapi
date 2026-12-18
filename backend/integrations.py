import asyncio
import datetime
import logging
import os
import re
from urllib.parse import urlencode

import httpx as _httpx
from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import RedirectResponse, Response
from fastapi.templating import Jinja2Templates
from sqlalchemy.orm import Session, joinedload

from . import igdb as _igdb
from . import importer, jobs, models, psn, psn_store, steam, steam_achievements, titles, worker_state
from . import match_review as _match_review
from . import steamgriddb as sgdb
from .models import SessionLocal, get_db
from .pages import _base_ctx, _steam_counts, get_web_user

_logger = logging.getLogger(__name__)

router = APIRouter(prefix="/integrations")

TEMPLATES_DIR = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", "frontend", "templates"))
templates = Jinja2Templates(directory=TEMPLATES_DIR)


@router.get("")
def integrations_hub():
    """The old integrations hub — its action cards moved to /tools, its
    configuration surface to /settings?section=integrations. Sync actions
    were the hub's main use, so /tools gets the redirect."""
    return RedirectResponse("/tools", status_code=302)


@router.get("/steam")
def steam_page(
    request: Request,
    openid: str = "",
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_web_user),
):
    # ?openid=ok|bad_claim|verify_failed|invalid_sig — set by the OpenID return
    # handler so the page can show a result toast/flash on the next render.
    return templates.TemplateResponse(
        request=request,
        name="integrations_steam.html",
        context={"current_user": current_user, "openid_status": openid, **_base_ctx(db, current_user, request)},
    )


def _record_steam_cookies(user: models.User, session_id: str, login_secure: str, refresh: str | None) -> None:
    """Store a captured Steam session, and note when and for how long.

    steam_login_secure is a 24-hour access token. Its payload also carries
    rt_exp -- the moment the REFRESH token dies -- so the app can tell "this
    needs re-capturing" from "this just needs a new access token" without
    waiting for a sync to fail (#208).
    """
    user.steam_session_id = session_id
    user.steam_login_secure = login_secure
    user.steam_cookies_captured_at = datetime.datetime.now(datetime.UTC)
    if refresh:
        user.steam_refresh_token = refresh
    expiry = _steam_refresh_expiry(login_secure)
    if expiry:
        user.steam_refresh_expires_at = expiry


def _steam_refresh_expiry(login_secure: str) -> "datetime.datetime | None":
    """Read rt_exp out of the access token. Best effort: the token is Steam's
    to change, so anything unexpected means "unknown expiry", never an error."""
    rt_exp = steam._jwt_claims(login_secure).get("rt_exp")
    try:
        return datetime.datetime.fromtimestamp(rt_exp, datetime.UTC) if rt_exp else None
    except (TypeError, ValueError, OverflowError, OSError):
        return None


@router.post("/steam/credentials")
def save_steam_credentials(
    request: Request,
    steam_api_key: str = Form(""),
    steam_session_id: str = Form(""),
    steam_login_secure: str = Form(""),
    steam_refresh: str = Form(""),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_web_user),
):
    # SteamID is owned by the OpenID flow — not exposed as a form field. The
    # "Clear Credentials" button below only clears the things you'd want to
    # rotate (API key + cookies); to forget your Steam sign-in entirely, use
    # the "Forget Steam sign-in" link.
    current_user.steam_api_key = steam_api_key.strip() or None
    session_id = steam_session_id.strip()
    login_secure = steam_login_secure.strip()
    refresh = steam_refresh.strip() or None
    if session_id and login_secure:
        # Saving just the API key re-posts the session cookies unchanged. Only
        # re-record when they actually changed, or the "captured" date on the
        # page would reset itself every time an unrelated field is saved.
        unchanged = session_id == current_user.steam_session_id and login_secure == current_user.steam_login_secure
        if not unchanged or refresh:
            _record_steam_cookies(current_user, session_id, login_secure, refresh)
    else:
        current_user.steam_session_id = session_id or None
        current_user.steam_login_secure = login_secure or None
        # Clearing the session clears everything derived from it. Leaving the
        # refresh token behind would keep a live credential for a session the
        # user just asked to be rid of.
        current_user.steam_refresh_token = None
        current_user.steam_refresh_expires_at = None
        current_user.steam_cookies_captured_at = None
    db.commit()
    # HX-Refresh reloads the page so the sync button appears/disappears correctly
    response = templates.TemplateResponse(
        request=request,
        name="partials/integrations_flash.html",
        context={"message": "Steam credentials saved."},
    )
    response.headers["HX-Refresh"] = "true"
    return response


@router.post("/steam/cookies")
def save_steam_cookies(
    steam_session_id: str = Form(...),
    steam_login_secure: str = Form(...),
    steam_refresh: str = Form(""),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_web_user),
):
    """Save just the session cookies, leaving the API key untouched. Used by
    the desktop shell's stale-cookie auto-recovery, which runs from whatever
    page the failure toast lands on — it has no credentials form to read the
    API key back from, so POSTing the full-form endpoint would blank it."""
    session_id = steam_session_id.strip()
    login_secure = steam_login_secure.strip()
    if not session_id or not login_secure:
        raise HTTPException(status_code=422, detail="Both cookies are required.")
    _record_steam_cookies(current_user, session_id, login_secure, steam_refresh.strip() or None)
    db.commit()
    return {"ok": True}


# ─── Steam OpenID ("Sign in through Steam") ───────────────────────────────
# Steam still uses OpenID 2.0, not OAuth 2. The flow:
#   1. Redirect user to https://steamcommunity.com/openid/login?... with our
#      callback URL in openid.return_to.
#   2. User signs in on Steam's site.
#   3. Steam redirects back to our callback with signed params.
#   4. We POST those params back to Steam with mode=check_authentication to
#      verify the signature.
#   5. Parse SteamID from claimed_id (URL of the form .../openid/id/<steamid64>).
# What this DOES: gets the user's verified SteamID + persona name, no paste.
# What it DOES NOT: capture session cookies (would need Tauri) or issue an
# API key (Steam doesn't via OpenID). API key + cookies stay manual for now.

_STEAM_OPENID_URL = "https://steamcommunity.com/openid/login"
_OPENID_NS = "http://specs.openid.net/auth/2.0"
_OPENID_IDENTIFIER = "http://specs.openid.net/auth/2.0/identifier_select"
_CLAIMED_ID_RE = re.compile(r"https?://steamcommunity\.com/openid/id/(\d+)/?$")


def _openid_return_url(request: Request) -> str:
    """Absolute URL of our callback endpoint — Steam requires it to match
    exactly between the redirect and the verification round-trip."""
    base = str(request.base_url).rstrip("/")
    return f"{base}/integrations/steam/openid/return"


def _openid_realm(request: Request) -> str:
    """OpenID realm — the scope of URLs the auth applies to. Use the app root."""
    return str(request.base_url).rstrip("/") + "/"


@router.get("/steam/openid/start")
def steam_openid_start(request: Request, current_user: models.User = Depends(get_web_user)):
    """Kick off the OpenID flow by redirecting to Steam's login page."""
    params = {
        "openid.ns": _OPENID_NS,
        "openid.mode": "checkid_setup",
        "openid.return_to": _openid_return_url(request),
        "openid.realm": _openid_realm(request),
        "openid.identity": _OPENID_IDENTIFIER,
        "openid.claimed_id": _OPENID_IDENTIFIER,
    }
    url = _STEAM_OPENID_URL + "?" + urlencode(params)
    return RedirectResponse(url, status_code=302)


@router.get("/steam/openid/return")
def steam_openid_return(
    request: Request,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_web_user),
):
    """Validate Steam's signed response and persist the SteamID + persona name."""
    # Steam responded with all the openid.* params in the query string. We
    # echo them straight back to Steam with mode=check_authentication.
    payload = dict(request.query_params)
    claimed_id = payload.get("openid.claimed_id", "")
    match = _CLAIMED_ID_RE.match(claimed_id)
    if not match:
        return RedirectResponse("/integrations/steam?openid=bad_claim", status_code=302)
    steam_id64 = match.group(1)

    payload["openid.mode"] = "check_authentication"
    try:
        verify = _httpx.post(_STEAM_OPENID_URL, data=payload, timeout=15)
        verify.raise_for_status()
    except Exception as e:
        _logger.warning("Steam OpenID verify request failed: %s", e)
        return RedirectResponse("/integrations/steam?openid=verify_failed", status_code=302)

    if "is_valid:true" not in verify.text:
        _logger.warning("Steam OpenID signature did not validate")
        return RedirectResponse("/integrations/steam?openid=invalid_sig", status_code=302)

    # Best-effort persona name + avatar fetch (uses the user's existing API
    # key if set). If we don't have a key yet, we just leave them unset — the
    # UI falls back to the SteamID and a placeholder icon.
    persona_name = None
    avatar_url = None
    if current_user.steam_api_key:
        try:
            r = _httpx.get(
                f"{steam.STEAM_API_BASE}/ISteamUser/GetPlayerSummaries/v2/",
                params={"key": current_user.steam_api_key, "steamids": steam_id64},
                timeout=10,
            )
            r.raise_for_status()
            players = r.json().get("response", {}).get("players", [])
            if players:
                persona_name = players[0].get("personaname")
                # `avatarmedium` is 64x64 — right size for the configure-page
                # icon without forcing the browser to scale a 184x184 down.
                avatar_url = players[0].get("avatarmedium") or players[0].get("avatar")
        except Exception as e:
            _logger.info("Persona/avatar fetch failed (non-fatal): %s", e)

    current_user.steam_id64 = steam_id64
    if persona_name:
        current_user.steam_persona_name = persona_name
    if avatar_url:
        current_user.steam_avatar_url = avatar_url
    db.commit()

    return RedirectResponse("/integrations/steam?openid=ok", status_code=302)


@router.post("/steam/openid/forget")
def steam_openid_forget(
    request: Request,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_web_user),
):
    """Drop the user's Steam identity (SteamID + persona name + avatar). API
    key and cookies are NOT touched — those are managed by the credentials
    form. Returns HX-Refresh so the page re-renders without the "Signed in"
    block."""
    current_user.steam_id64 = None
    current_user.steam_persona_name = None
    current_user.steam_avatar_url = None
    db.commit()
    response = templates.TemplateResponse(
        request=request,
        name="partials/integrations_flash.html",
        context={"message": "Steam sign-in forgotten."},
    )
    response.headers["HX-Refresh"] = "true"
    return response


@router.post("/steam/test-cookies")
def test_steam_cookies(
    request: Request,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_web_user),
):
    """The same call a sync makes, including the renewal: a session whose
    day-old cookie has lapsed is still a valid session when the sign-in
    token can mint a new one, and this says so rather than "expired"."""
    if not current_user.steam_session_id or not current_user.steam_login_secure:
        return templates.TemplateResponse(
            request=request,
            name="partials/integrations_flash.html",
            context={"error": "No session saved — capture the Steam session above first."},
        )
    try:
        before = current_user.steam_login_secure
        owned = steam._owned_appids(db, current_user)
        renewed = " (session cookie renewed from the sign-in token)" if current_user.steam_login_secure != before else ""
        return templates.TemplateResponse(
            request=request,
            name="partials/integrations_flash.html",
            context={"message": f"Session valid — {len(owned):,} owned apps visible (games + DLC){renewed}."},
        )
    except steam.SteamCookiesExpiredError as e:
        return templates.TemplateResponse(
            request=request,
            name="partials/integrations_flash.html",
            context={"error": str(e)},
        )
    except Exception as e:
        return templates.TemplateResponse(
            request=request,
            name="partials/integrations_flash.html",
            context={"error": f"Request failed: {e}"},
        )


# ─── PSN (capture framework — library/trophy sync is a later phase) ───────


@router.get("/psn")
def psn_page(
    request: Request,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_web_user),
):
    return templates.TemplateResponse(
        request=request,
        name="integrations_psn.html",
        context={"current_user": current_user, **psn.page_counts(db, current_user), **_base_ctx(db, current_user, request)},
    )


@router.post("/psn/credentials")
def save_psn_credentials(
    request: Request,
    psn_online_id: str = Form(""),
    psn_npsso: str = Form(""),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_web_user),
):
    npsso = psn_npsso.strip() or None
    # captured_at tracks the token, not the form submit — only move it when
    # the token actually changes (NPSSOs live ~2 months; the date is the
    # "how stale is this" signal on the configure page).
    token_changed = npsso != current_user.psn_npsso
    if token_changed:
        current_user.psn_npsso_captured_at = datetime.datetime.now(datetime.UTC) if npsso else None
    current_user.psn_npsso = npsso
    # The Online ID comes from the token now, not a field. An explicit value
    # still wins (the clear button posts both blank); a new token with no ID
    # given resolves it from Sony, so the page can say who signed in.
    if psn_online_id.strip():
        current_user.psn_online_id = psn_online_id.strip()
    elif not npsso or token_changed:
        current_user.psn_online_id = None
    if not npsso:
        current_user.psn_avatar_url = None  # no token → drop the stale avatar
    db.commit()
    message = "PSN credentials saved."
    if npsso and not current_user.psn_online_id:
        try:
            online_id, _ = psn.refresh_profile(db, current_user)
            message = f"Signed in to PlayStation as {online_id}."
        except Exception as e:
            # The token is saved either way; the sync resolves the ID itself
            # on its next run, and says so if it cannot.
            _logger.warning("PSN sign-in could not resolve the Online ID for user %s", current_user.id, exc_info=True)
            message = f"PSN token saved, but PlayStation did not say who it belongs to ({e}). Sync will try again."
    response = templates.TemplateResponse(
        request=request,
        name="partials/integrations_flash.html",
        context={"message": message},
    )
    response.headers["HX-Refresh"] = "true"
    return response


@router.post("/psn/test-token")
def test_psn_token(
    request: Request,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_web_user),
):
    """Validate the stored NPSSO end-to-end (full token exchange + profile
    lookup) and refresh the user's PSN avatar as a side effect — a lightweight
    profile fetch, not a library crawl."""
    if not current_user.psn_npsso:
        return templates.TemplateResponse(
            request=request,
            name="partials/integrations_flash.html",
            context={"error": "No NPSSO token saved — capture or paste one above and save first."},
        )
    try:
        avatar_url = psn.refresh_avatar(db, current_user)
    except psn.PsnNpssoExpiredError:
        return templates.TemplateResponse(
            request=request,
            name="partials/integrations_flash.html",
            context={"error": "NPSSO token appears invalid or expired — sign in to PlayStation again and re-capture it."},
        )
    except Exception as e:
        return templates.TemplateResponse(
            request=request,
            name="partials/integrations_flash.html",
            context={"error": f"Request failed: {e}"},
        )
    # Reload so the freshly-stored avatar shows on the card/header.
    response = templates.TemplateResponse(
        request=request,
        name="partials/integrations_flash.html",
        context={"message": "NPSSO token is valid" + (" — avatar updated." if avatar_url else " (no avatar on this profile).")},
    )
    if avatar_url:
        response.headers["HX-Refresh"] = "true"
    return response


@router.post("/psn/sync")
async def psn_sync_library(request: Request, current_user: models.User = Depends(get_web_user)):
    """Crawl PSN and add the unambiguous games, as one background job (#157).

    Purchased/trophy-sourced games with a settled platform become library
    entries directly, the way Steam Sync works. Cross-play games PSN can't
    place, played-only rows, and overlaps with existing entries go to their
    review queues instead of blocking the write."""
    return _kick_off_sync(request, current_user, "psn_sync")


@router.post("/psn/token")
def save_psn_token(
    psn_npsso: str = Form(...),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_web_user),
):
    """Save just the NPSSO — used by the desktop shell's expiry auto-recovery,
    which runs from whatever page the failure toast lands on. The full
    credentials endpoint would blank the stored Online ID (same reasoning as
    /steam/cookies vs the Steam credentials form)."""
    npsso = psn_npsso.strip()
    if not npsso:
        raise HTTPException(status_code=422, detail="An NPSSO token is required.")
    if npsso != current_user.psn_npsso:
        current_user.psn_npsso_captured_at = datetime.datetime.now(datetime.UTC)
    current_user.psn_npsso = npsso
    db.commit()
    return {"ok": True}


def _psn_report_response(request: Request, db: Session, current_user: models.User, flash: str | None = None, error: str | None = None):
    """Re-render the sync report block for the PSN configure page."""
    response = templates.TemplateResponse(
        request=request,
        name="partials/psn_snapshot_report.html",
        context={
            "report": current_user.psn_last_sync_report,
            "last_synced_at": current_user.psn_last_synced_at,
            "current_user": current_user,
            **psn.page_counts(db, current_user),
            "flash": flash,
            "flash_error": error,
        },
    )
    response.headers["Cache-Control"] = "no-store"
    return response


@router.get("/psn/attach-search")
def psn_attach_search(
    request: Request,
    external_id: str,
    q: str = "",
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_web_user),
):
    """Inline entry picker for the attach action: search the user's library,
    return buttons that POST the attach directly."""
    # PlayStation family only. You're attaching PSN playtime to a PSN-family
    # record, so a Steam row is never the answer — and searching the whole
    # library meant "devil" returned eight Devil May Cry 5 DLC rows
    # alphabetically and pushed the Special Edition past the limit, making the
    # entry you wanted unreachable.
    query = (
        db.query(models.UserLibraryEntry)
        .join(models.GameRelease)
        .join(models.Game)
        .filter(
            models.UserLibraryEntry.user_id == current_user.id,
            models.GameRelease.source == "psn",
        )
    )
    qn = q.strip()
    if qn:
        query = query.filter(models.title_search(qn, models.Game.title))
    entries = query.all()
    if qn:
        # Rank before truncating: alphabetical order buried exact matches under
        # whatever happened to sort first.
        needle = titles.search_fold(qn)

        def rank(e):
            title = titles.search_fold(e.release.game.display_name or e.release.game.title or "")
            return (0 if title == needle else 1 if title.startswith(needle) else 2, len(title), title)

        entries.sort(key=rank)
    else:
        entries.sort(key=lambda e: (e.release.game.display_name or e.release.game.title or "").casefold())
    entries = entries[:8]
    response = templates.TemplateResponse(
        request=request,
        name="partials/psn_attach_results.html",
        context={"entries": entries, "external_id": external_id, "q": q},
    )
    response.headers["Cache-Control"] = "no-store"
    return response


@router.get("/psn/snapshot-report")
def psn_snapshot_report(
    request: Request,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_web_user),
):
    """Render the last sync's report (or an empty state) for the PSN configure
    page.

    no-store: the desktop shell's WKWebView heuristically caches GETs that
    carry no cache headers, which can pin a stale response in a context with no
    user-facing reload."""
    return _psn_report_response(request, db, current_user)


# All Steam sync job kinds, mapped to their (sync function, started toast text) tuple.
# Adding a new kind here is the only place you need to wire up — endpoint just calls
# _kick_off_sync with the kind, and _run_sync_job picks the function out of this table.
_STEAM_KINDS: dict[str, dict] = {
    "steam_sync_full": {
        "fn": "sync_full_library",
        "needs_cookies": True,
        "started": "Steam sync started — feel free to navigate away. You'll see a toast when it finishes.",
        "label": "Sync",
        # POSTed by the desktop shell to re-run the job after it auto-refreshes
        # expired cookies (see the steam_cookies_expired handling below).
        "retry_path": "/integrations/steam/sync-all",
    },
    "steam_sync_games": {
        "fn": "sync_steam_library",
        "needs_cookies": False,
        "started": "Steam games sync started — you'll see a toast when it finishes.",
        "label": "Games only",
    },
    "steam_sync_dlc": {
        "fn": "sync_dlc_only",
        "needs_cookies": True,
        "started": "Steam DLC sync started — you'll see a toast when it finishes.",
        "label": "DLC only",
        "retry_path": "/integrations/steam/sync-dlc-only",
    },
    "steam_refresh_catalog": {
        "fn": "refresh_app_catalog",
        "needs_cookies": False,
        "started": "Refreshing Steam app catalog — this takes a few seconds.",
        "label": "Refresh app catalog",
    },
    # Chained after every games sync, no button -- the Steam side of the
    # trophy pass below (#136).
    "steam_achievements": {
        "fn": "sync_achievements",
        "module": "steam_achievements",
        "needs_cookies": False,
        "progress": True,
        "started": "Fetching your Steam achievements in the background — you'll see a toast when it finishes.",
        "label": "Achievements",
        "job_label": "Steam achievements",
    },
    # PSN rides the same job table; "service"/"module" route credential checks
    # and dispatch away from the Steam defaults. Snapshot fetch writes NOTHING
    # to the library — it saves a reviewable report (import is a later step).
    # One click: crawl, then add the unambiguous games (#157). The old
    # fetch/import split existed to let the PS_PLUS in/out call be made against
    # real counts before anything was written; that decision is settled, so the
    # gate was friction. Questions that remain go to the review queues.
    "psn_sync": {
        "fn": "sync_library",
        "module": "psn",
        "service": "psn",
        "started": (
            "PSN sync started — crawling your purchased, trophy, and played lists "
            "and adding what's unambiguous. You'll see a toast when it finishes."
        ),
        "label": "Library sync",
        "job_label": "PSN library sync",
        # POSTed by the desktop shell after it auto-refreshes an expired NPSSO.
        "retry_path": "/integrations/psn/sync",
    },
    "psn_review_art": {
        "fn": "fill_psn_review_thumbnails",
        "module": "steamgriddb",
        "no_credentials": True,  # SGDB key is checked by the job itself
        "started": "Fetching artwork for the PSN review queue — you'll see a toast when it finishes.",
        "label": "Review artwork",
        "job_label": "PSN review artwork",
    },
    "psn_igdb_link": {
        "fn": "link_igdb_ids",
        "module": "psn",
        "no_credentials": True,  # gated on Twitch/IGDB creds by the job itself
        "started": "Matching your PlayStation library to IGDB — you'll see a toast when it finishes.",
        "label": "IGDB match",
        "job_label": "PSN IGDB match",
    },
    "psn_igdb_titles": {
        "fn": "fill_review_proposals",
        "module": "psn",
        "no_credentials": True,  # gated on Twitch/IGDB creds by the job itself
        "started": "Checking suspect PSN titles against IGDB — you'll see a toast when it finishes.",
        "label": "Title check",
        "job_label": "PSN title check",
    },
    # Chained after every sync, no button: a sync is what "go get my trophies"
    # means to anyone who is not debugging it (#136).
    "psn_trophies": {
        "fn": "sync_trophies",
        "module": "psn",
        "service": "psn",
        "progress": True,
        "started": "Fetching your PlayStation trophies in the background — you'll see a toast when it finishes.",
        "label": "Trophies",
        "job_label": "PSN trophies",
    },
    "psn_store_refresh": {
        "fn": "refresh_all_store_metadata",
        "module": "psn_store",
        "no_credentials": True,  # public store pages — no PSN login required
        "started": "Fetching PlayStation Store metadata in the background — you'll see a toast when it finishes.",
        "label": "Store metadata",
        "job_label": "PSN store metadata",
    },
    # Chained after every Steam and PSN sync, no button of its own (import
    # review has Recheck matches): a sync adds games a pending import row may
    # have been waiting for (#226).
    "import_recheck": {
        "fn": "recheck_after_sync",
        "module": "importer",
        "no_credentials": True,
        "progress": True,
        "started": "Re-checking the import queue against your library — you'll see a toast when it finishes.",
        "label": "Import re-check",
        "job_label": "Import queue re-check",
    },
}


def _format_sync_result(db: Session, user: models.User, kind: str, result: dict) -> str:
    """Unified multi-line message format for completion toasts. Newlines render
    as line breaks thanks to `white-space: pre-line` on .toast-body. Shape:

        {Header}
        {Delta}
        {Totals}

    Delta only mentions ADDITIONS (no "updated"/"linked" — those are internal
    mechanics, not news the user cares about in a confirmation toast). Totals
    are read from the DB after the sync, so they reflect real library state
    even when Steam returned 0 for some count this run.
    Platform prefix ("Steam") lets PSN drop in with the same shape later."""
    if kind == "psn_store_refresh":
        enriched = result.get("updated", 0) + result.get("retitled", 0)
        summary = (
            f"{enriched:,} enriched · {result.get('retitled', 0):,} retitled · "
            f"{result.get('not_found', 0):,} not found · {result.get('skipped', 0):,} already current"
        )
        lines = ["PlayStation Store metadata complete", summary]
        if result.get("errored"):
            lines.append(f"{result['errored']:,} errored — try again later")
        if result.get("no_product"):
            lines.append(f"{result['no_product']:,} have no store link (trophy-only)")
        return "\n".join(lines)
    if kind == "psn_igdb_link":
        if result.get("skipped_no_credentials"):
            return "IGDB match skipped\nAdd Twitch/IGDB credentials under Settings to enable it."
        lines = [f"IGDB match complete\n{result['linked']:,} matched automatically"]
        if result.get("queued"):
            lines.append(f"{result['queued']:,} need you to confirm which game")
        if result.get("no_match"):
            lines.append(f"{result['no_match']:,} had no match")
        return "\n".join(lines)
    if kind == "psn_igdb_titles":
        if result.get("skipped_no_credentials"):
            return "PSN title check skipped\nAdd Twitch/IGDB credentials under Settings to enable it."
        lines = [f"PSN title check complete\n{result['proposed']:,} suggestion{'' if result['proposed'] == 1 else 's'} to review"]
        if result.get("no_match"):
            lines.append(f"{result['no_match']:,} left as-is (no confident match)")
        if result.get("errored"):
            lines.append(f"{result['errored']:,} errored")
        return "\n".join(lines)
    if kind == "psn_review_art":
        return f"PSN review artwork complete\n{result['filled']:,} filled · {result['no_candidate']:,} not found"
    if kind == "import_recheck":
        updated = result["updated"]
        if not updated:
            return "Import queue re-checked\nNothing new matched"
        rows = f"{updated:,} pending row{'' if updated == 1 else 's'}"
        return f"Import queue re-checked\n{rows} matched to your library — open Tools → Import"
    if kind == "steam_achievements":
        if result.get("skipped_no_credentials"):
            return "Steam achievements skipped\nSave a Steam API key and sign in on the Steam configure page."
        lines = [
            "Steam achievements complete",
            f"{result['sets']:,} sets fetched · {result['earned']:,} achievements earned · {result['skipped']:,} already current",
        ]
        if result.get("counts_only"):
            lines.append(f"{result['counts_only']:,} marked private on Steam — counts only, no per-achievement detail")
        if result.get("forbidden"):
            lines.append(f"{result['forbidden']:,} refused by Steam (stats not available for that title)")
        if result.get("stopped") == 403:
            lines.append("Stopped early (HTTP 403) — Steam profile game details may be private")
        elif result.get("stopped"):
            lines.append(f"Stopped early (HTTP {result['stopped']}) — run a sync again later to finish")
        elif result.get("errored") and result["errored"] > result.get("forbidden", 0):
            lines.append(f"{result['errored'] - result.get('forbidden', 0):,} errored")
        return "\n".join(lines)
    if kind == "psn_trophies":
        if result.get("skipped_no_credentials"):
            return "PSN trophies skipped\nSave an NPSSO token and Online ID on the PSN configure page."
        lines = [
            "PSN trophies complete",
            f"{result['fetched']:,} sets fetched · {result['earned']:,} trophies earned · {result['skipped']:,} already current",
        ]
        if result.get("stopped"):
            lines.append(f"Stopped early (HTTP {result['stopped']}) — run it again later to finish")
        elif result.get("errored"):
            lines.append(f"{result['errored']:,} errored")
        return "\n".join(lines)

    if kind == "psn_sync":
        parts = [f"+{result['added']:,} entries" if result["added"] else "No new entries"]
        if result["updated"]:
            parts.append(f"{result['updated']:,} updated")
        skipped = (
            result["skipped_no_platform"] + result["skipped_no_id"] + result.get("skipped_non_game", 0) + result.get("skipped_conflict", 0)
        )
        if skipped:
            parts.append(f"{skipped} skipped")
        lines = ["PSN sync complete", " · ".join(parts)]
        # All three review queues in one place — the sync is now the only step,
        # so its toast is the only chance to say what still needs a decision.
        if result.get("needs_review"):
            lines.append(f"{result['needs_review']} cross-play games need a platform — open Tools → PSN review")
        if result.get("played_only_pending"):
            lines.append(f"{result['played_only_pending']} played-only games need a decision — open Tools → PSN review")
        if result.get("match_candidates"):
            lines.append(f"{result['match_candidates']:,} possible duplicates queued — review them under Tools → Match review")
        if result.get("pc_set_attached"):
            lines.append(f"{result['pc_set_attached']} PC copies' trophies recorded against your Steam games")
        if result.get("pc_set_unmatched"):
            lines.append(f"{result['pc_set_unmatched']} PC copies not in your Steam library yet — sync Steam and they'll attach")
        return "\n".join(lines)

    totals = _steam_counts(db, user) or {"games": 0, "dlc": 0, "total": 0}
    totals_line = f"{totals['games']:,} games · {totals['dlc']:,} DLC total"

    if kind == "steam_refresh_catalog":
        return f"Steam app catalog refreshed\n{result['app_count']:,} entries cached"

    if kind == "steam_sync_full":
        header = "Steam sync complete"
        added_games = result.get("games_added", 0)
        added_dlc = result.get("dlc_added", 0)
        if added_games and added_dlc:
            delta = f"+{added_games:,} games · +{added_dlc:,} DLC"
        elif added_games:
            delta = f"+{added_games:,} games"
        elif added_dlc:
            delta = f"+{added_dlc:,} DLC"
        else:
            delta = "No new items"
    elif kind == "steam_sync_games":
        header = "Steam games sync complete"
        added = result.get("added", 0)
        delta = f"+{added:,} games" if added else "No new games"
    elif kind == "steam_sync_dlc":
        header = "Steam DLC sync complete"
        added = result.get("dlc_added", 0)
        delta = f"+{added:,} DLC" if added else "No new DLC"
    else:
        # Never assert a service the job didn't come from. This fallback used to
        # say "Steam job complete" for ANY unhandled kind, so psn_review_art —
        # chained off a PSN sync — announced itself as a finished Steam sync,
        # complete with Steam totals.
        spec = _STEAM_KINDS.get(kind) or {}
        return f"{spec.get('job_label') or spec.get('label') or kind} complete"

    return f"{header}\n{delta}\n{totals_line}"


async def _run_psn_followups(user_id: int, *, added: bool, needs_review: bool, has_sgdb_key: bool) -> None:
    """Post-sync enrichment, run ONE AT A TIME.

    These used to be three concurrent tasks. SQLite in WAL mode allows a single
    writer, each of these holds its transaction across an HTTP call, and
    busy_timeout is 10s — so a writer queued behind the other two plus their
    network round-trips blew straight past it and the job died on
    "database is locked". Serialising removes the contention instead of raising
    the timeout, which would only have turned a visible failure into a slow one.

    Order is deliberate. Store metadata goes FIRST because it retitles — sparse
    "Batman" becomes "Batman: The Telltale Series" — and both artwork passes
    look SGDB up BY TITLE. Running it last meant every cover was fetched against
    whatever name PSN happened to return.

    Each step self-gates (store_is_stale, missing-art filters), so a re-run
    costs almost nothing and a skipped step is free.
    """
    # Store metadata used to chain only when a sync ADDED entries, with a
    # button for everything else. The pass self-gates on a 30-day staleness
    # window, so running it every time costs nothing most syncs and refreshes
    # a stale record on its own once a month -- which is what the button was
    # for, and what a user pressing Sync would expect anyway (#168).
    steps: list[tuple[str, str]] = [("psn_store_refresh", "Store metadata")]
    if needs_review:
        # Trophy-only rows are named after their trophy SET, which is often
        # localized or abbreviated. Self-gating: rows already decided or already
        # carrying a proposal are skipped, so a re-sync costs nothing (#180).
        steps.append(("psn_igdb_titles", "Title check"))
    if added:
        # Phase 2: attach an IGDB id to entries that imported directly. Runs
        # BEFORE the store refresh, because the store retitle now defers to an
        # id — Sony repurposes listings, and the base Ghost of Tsushima SKU
        # serves a page titled "Legends" (#180).
        steps.append(("psn_igdb_link", "IGDB match"))
    # Unconditional: progress moves without anything being added, and the
    # pass self-gates on Sony's last-earned stamp so a quiet sync costs no
    # calls. After the entry-writing steps so a just-added game is covered.
    steps.append(("psn_trophies", "Trophies"))
    # After the store retitle, so a pending import row can match the
    # corrected title (#226).
    steps.append(("import_recheck", "Import re-check"))
    if has_sgdb_key:
        # Scoped to PSN entries: re-scanning all 18k+ never finishes and buries
        # the covers actually being waited on.
        steps.append(("sgdb_fill_all", "Artwork fill"))
        if needs_review:
            # Review rows have no library entry to borrow art from, so without
            # this their cards fall back to PSN's square icon0.png.
            steps.append(("psn_review_art", "Review artwork"))

    for kind, label in steps:
        job = jobs.create(user_id=user_id, kind=kind, label=label)
        try:
            if kind == "sgdb_fill_all":
                await _run_sgdb_fill_all_job(job.id, user_id, sources={"psn"})
            else:
                await _run_sync_job(job.id, user_id, kind)
        except Exception:
            # One step failing must not strand the rest of the chain.
            _logger.exception("PSN follow-up %s failed for user %s", kind, user_id)


# Where a job kind's "module" points; anything unlisted is steam.
_JOB_MODULES = {
    "psn": psn,
    "psn_store": psn_store,
    "steamgriddb": sgdb,
    "steam_achievements": steam_achievements,
    "importer": importer,
}


async def _run_steam_followups(user_id: int) -> None:
    """What a Steam games sync chains: the achievement pass (#136), then the
    import queue re-check (#226). The same shape as _run_psn_followups."""
    for kind, label in (("steam_achievements", "Achievements"), ("import_recheck", "Import re-check")):
        job = jobs.create(user_id=user_id, kind=kind, label=label)
        try:
            await _run_sync_job(job.id, user_id, kind)
        except Exception:
            _logger.exception("Steam follow-up %s failed for user %s", kind, user_id)


async def _run_sync_job(job_id: str, user_id: int, kind: str) -> None:
    """
    Background runner for a Steam job (any sync or catalog refresh).
    Creates a fresh DB session, pauses the enrichment worker for the duration,
    dispatches to the right steam.* function based on kind.
    """
    spec = _STEAM_KINDS.get(kind)
    if spec is None:
        jobs.mark_failed(job_id, f"Unknown job kind: {kind}")
        return

    jobs.update(job_id, status=jobs.JobStatus.RUNNING)
    worker_state.pause_enrichment()
    db = SessionLocal()
    try:
        user = db.query(models.User).filter(models.User.id == user_id).first()
        if user is None:
            jobs.mark_failed(job_id, "User no longer exists.")
            return

        module = _JOB_MODULES.get(spec.get("module") or "", steam)
        fn = getattr(module, spec["fn"])
        if kind == "steam_refresh_catalog":
            result = await asyncio.to_thread(fn, user.steam_api_key)
        elif spec.get("progress"):
            # Long per-row passes report live progress the way the artwork
            # fill does; the callback signature is (done, total, title).
            def on_progress(done: int, total: int, title: str) -> None:
                jobs.update(job_id, progress={"done": done, "total": total, "title": title})

            result = await asyncio.to_thread(fn, db, user, on_progress)
        else:
            result = await asyncio.to_thread(fn, db, user)

        jobs.mark_done(job_id, _format_sync_result(db, user, kind, result))
        # The games sync is what refreshes playtime, the gate the pass reads;
        # run it right after, as a job of its own so its toast is its own.
        if kind in ("steam_sync_full", "steam_sync_games"):
            asyncio.create_task(_run_steam_followups(user.id))
        # One chain, not three tasks. See _run_psn_followups.
        if kind == "psn_sync":
            asyncio.create_task(
                _run_psn_followups(
                    user.id,
                    added=bool(result.get("added")),
                    needs_review=bool(result.get("needs_review")),
                    has_sgdb_key=bool(user.steamgriddb_api_key),
                )
            )
        # Store metadata RETITLES — the sparse "Batman" becomes "Batman: The
        # Telltale Series". The duplicate scan inside the import already ran, on
        # the sparse titles, so anything only recognisable under the corrected
        # one was invisible to it. Re-scan now that the titles are right;
        # scan_for_matches keys off (manual_entry, source, external_id) and
        # updates in place, so a second pass adds no duplicates.
        if kind == "psn_store_refresh" and result.get("retitled"):
            scan = await asyncio.to_thread(_match_review.scan_for_matches, db, user)
            db.commit()
            if scan.get("candidates_added"):
                jobs.mark_done(
                    job_id,
                    _format_sync_result(db, user, kind, result)
                    + f"\n{scan['candidates_added']:,} new possible duplicates found from corrected titles",
                )
    except psn.PsnNpssoExpiredError as e:
        # Same tagging pattern as Steam below; the desktop shell's re-capture
        # loop for this code is wired in the PSN import PR.
        jobs.mark_failed(job_id, str(e), error_code="psn_npsso_expired")
    except steam.SteamCookiesExpiredError as e:
        # Tagged so the desktop shell can recognize this failure on the poll
        # toast, silently re-capture cookies in its WebView, and re-POST the
        # job's retry_path — the seamless refresh loop. Browsers just see the
        # normal failure toast text.
        jobs.mark_failed(job_id, str(e), error_code="steam_cookies_expired")
    except ValueError as e:
        jobs.mark_failed(job_id, str(e))
    except Exception as e:
        _logger.exception("Job %s (%s) failed", job_id, kind)
        jobs.mark_failed(job_id, f"Job failed: {e}")
    finally:
        worker_state.resume_enrichment()
        db.close()


# Crawls: user-initiated, hit an external API, and two at once is genuinely
# unwise. Everything else (artwork, store metadata, review art) is chained
# enrichment that overlaps by design and must never block a crawl.
_PRIMARY_SYNC_KINDS = frozenset({"steam_sync_full", "steam_sync_games", "steam_sync_dlc", "steam_refresh_catalog", "psn_sync"})


def _kickoff_toast(request: Request, body: str, kind: str = "success", status: int = 200):
    """Report a sync kickoff as an OOB toast, the way completion already is.

    The Tools cards post with hx-swap="none" and no target, so an inline flash
    body had nowhere to land — pressing Sync during another sync did nothing
    visible at all. An OOB toast surfaces from any button regardless of target,
    and makes start, rejection and completion all speak the same way.
    """
    return templates.TemplateResponse(
        request=request,
        name="partials/_toast.html",
        context={"kind": kind, "body": body},
        status_code=status,
    )


def _kick_off_sync(request: Request, current_user: models.User, kind: str):
    """Create a job, schedule the background task, return a 'started' toast."""
    spec = _STEAM_KINDS[kind]
    err = _credential_error(current_user, kind)
    if err:
        return _kickoff_toast(request, err, kind="danger", status=422)
    # Only another CRAWL blocks a crawl. The follow-up jobs a sync chains —
    # artwork fill, store metadata, review art — are designed to overlap and can
    # run for many minutes (store metadata is rate-limited to ~1s per release),
    # so counting them here meant a background trickle silently refused a button
    # the user pressed. Refusing on those was also incoherent: the app runs
    # three chained jobs at once but wouldn't let you start one.
    blocking = [j for j in jobs.active_jobs_for(current_user.id) if j.kind in _PRIMARY_SYNC_KINDS]
    if blocking:
        running = blocking[0].label or "A sync"
        return _kickoff_toast(request, f"{running} is already running — try again once it finishes.", kind="warning", status=409)
    job_label = spec.get("job_label") or f"Steam {spec['label'].lower()}"
    job = jobs.create(user_id=current_user.id, kind=kind, label=job_label)
    asyncio.create_task(_run_sync_job(job.id, current_user.id, kind))
    return _kickoff_toast(request, spec["started"], kind="info")


def _credential_error(current_user: models.User, kind: str) -> str | None:
    """Pre-flight credential check so we 422 immediately instead of queueing a
    doomed background job."""
    spec = _STEAM_KINDS.get(kind, {})
    if spec.get("no_credentials"):
        return None  # e.g. PS Store scraping hits public pages — no login needed
    if spec.get("service") == "psn":
        if not current_user.psn_npsso:
            return "A PSN NPSSO token is required — sign in on the PSN configure page."
        return None
    if not current_user.steam_api_key or not current_user.steam_id64:
        return "Steam API key and Steam ID64 are required."
    if spec.get("needs_cookies"):
        if not current_user.steam_session_id or not current_user.steam_login_secure:
            return "Browser cookies (sessionid + steamLoginSecure) are required for this operation."
    return None


async def _run_match_scan_job(job_id: str, user_id: int) -> None:
    """Background runner for match-review scan jobs."""
    jobs.update(job_id, status=jobs.JobStatus.RUNNING)
    db = SessionLocal()
    try:
        user = db.query(models.User).filter_by(id=user_id).first()
        if user is None:
            jobs.mark_failed(job_id, "User not found.")
            return
        result = await asyncio.to_thread(_match_review.scan_for_matches, db, user)
        added = result["candidates_added"]
        checked = result["pairs_checked"]
        if added:
            msg = f"Scan complete — {added} new match{'es' if added != 1 else ''} found ({checked:,} pairs checked)."
        else:
            msg = f"Scan complete — no new matches ({checked:,} pairs checked)."
        jobs.mark_done(job_id, msg)
    except Exception as e:
        _logger.exception("Match scan job %s failed", job_id)
        jobs.mark_failed(job_id, f"Scan failed: {e}")
    finally:
        db.close()


@router.post("/match-review/scan")
async def match_review_scan(
    request: Request,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_web_user),
):
    """Kick off a background match-review scan. Returns a started toast immediately."""
    active = jobs.active_jobs_for(current_user.id)
    if active:
        return templates.TemplateResponse(
            request=request,
            name="partials/_toast.html",
            context={"kind": "danger", "body": "A sync job is already running — please wait for it to finish."},
        )
    job = jobs.create(user_id=current_user.id, kind="match_scan", label="Match scan")
    asyncio.create_task(_run_match_scan_job(job.id, current_user.id))
    return templates.TemplateResponse(
        request=request,
        name="partials/_toast.html",
        context={"kind": "success", "body": "Scanning for matches — you'll get a toast when it's done."},
    )


@router.post("/steam/sync-all")
async def sync_steam_all(request: Request, current_user: models.User = Depends(get_web_user)):
    """Full sync (games + DLC). Runs in background; result is delivered via /jobs/poll."""
    return _kick_off_sync(request, current_user, "steam_sync_full")


@router.post("/steam/sync")
async def sync_steam(request: Request, current_user: models.User = Depends(get_web_user)):
    """Games-only sync. Diagnostic / fallback for users without cookies."""
    return _kick_off_sync(request, current_user, "steam_sync_games")


@router.post("/steam/sync-dlc-only")
async def sync_steam_dlc_only(request: Request, current_user: models.User = Depends(get_web_user)):
    """DLC-only sync — uses already-synced games as the baseline. Power-user diagnostic."""
    return _kick_off_sync(request, current_user, "steam_sync_dlc")


@router.post("/steam/refresh-app-catalog")
async def refresh_steam_app_catalog(request: Request, current_user: models.User = Depends(get_web_user)):
    """Force a fresh GetAppList fetch by invalidating the 7-day cache."""
    return _kick_off_sync(request, current_user, "steam_refresh_catalog")


# Which service a job belongs to, so each card can show its OWN progress.
# #sync-indicator was a single global id and the poller rendered active_jobs[0]
# into it, so a PSN sync and an artwork fill running together left one of them
# invisible — and on Tools the one indicator sat inside the Steam card,
# captioning PSN work as Steam's.
_JOB_SERVICE = {
    "steam_sync_full": "steam",
    "steam_sync_games": "steam",
    "steam_sync_dlc": "steam",
    "steam_refresh_catalog": "steam",
    "steam_achievements": "steam",
    "psn_sync": "psn",
    "psn_store_refresh": "psn",
    "psn_review_art": "psn",
    "sgdb_fill_all": "artwork",
    "sgdb_fill": "artwork",
    "match_scan": "match",
    "import_xlsx": "import",
}


def job_service(kind: str) -> str:
    """Service bucket for a job kind; unknown kinds fall back to the generic
    indicator so a new kind is never silently invisible."""
    return _JOB_SERVICE.get(kind, "other")


@router.get("/jobs/poll")
def jobs_poll(
    request: Request,
    current_user: models.User = Depends(get_web_user),
):
    """
    Polled by every authenticated page (see base.html). Returns a fresh poller
    element plus OOB toasts for any of this user's jobs that have completed
    since the last poll. Idempotent — once a job is reported, it won't be
    reported again.
    """
    pending = jobs.pending_notifications_for(current_user.id)
    active = jobs.active_jobs_for(current_user.id)
    completed_import = next((j for j in pending if j.kind == "import_xlsx"), None)
    # kind → retry endpoint, so failure toasts can carry a data-retry-url for
    # the desktop shell's cookie-refresh loop.
    retry_paths = {kind: spec["retry_path"] for kind, spec in _STEAM_KINDS.items() if spec.get("retry_path")}
    response = templates.TemplateResponse(
        request=request,
        name="partials/job_poller.html",
        context={
            "completed_jobs": pending,
            "active_jobs": active,
            "completed_import": completed_import,
            "retry_paths": retry_paths,
            # First active job per service — each card renders its own, instead
            # of one global indicator that whichever job polled first wins.
            "active_by_service": {job_service(j.kind): j for j in reversed(active)},
        },
    )
    triggers = []
    if pending:
        # Generic "something finished" — stat widgets (Tools cards, Home)
        # listen for this and refetch themselves so counts update without
        # a manual page refresh.
        triggers.append("cgt:jobsDone")
    if any(j.kind == "match_scan" for j in pending):
        triggers.append("cgt:matchScanDone")
    if any(j.kind == "import_xlsx" for j in pending):
        triggers.append("cgt:importDone")
    if triggers:
        response.headers["HX-Trigger"] = ", ".join(triggers)
    return response


@router.post("/steam/backfill-collection-flags")
def backfill_collection_flags(
    request: Request,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_web_user),
):
    """Re-run collection detection across the whole library.

    Sets is_collection=True or False for every non-DLC game where
    is_collection_user_set=False.  Also clears is_collection on any DLC that
    was wrongly flagged (DLC can never be a collection).
    Manual overrides (is_collection_user_set) are always respected.
    """
    flagged = 0
    cleared = 0

    # Re-detect on non-DLC games only.
    games = (
        db.query(models.Game)
        .join(models.GameRelease)
        .join(models.UserLibraryEntry)
        .filter(
            models.UserLibraryEntry.user_id == current_user.id,
            models.Game.is_collection_user_set == False,
            models.Game.is_dlc == False,
        )
        .all()
    )
    for game in games:
        should_be = steam._infer_is_collection(game.display_title)
        if should_be and not game.is_collection:
            game.is_collection = True
            flagged += 1
        elif not should_be and game.is_collection:
            game.is_collection = False
            cleared += 1

    # Clear is_collection on any DLC that was previously wrongly flagged.
    wrongly_flagged = (
        db.query(models.Game)
        .join(models.GameRelease)
        .join(models.UserLibraryEntry)
        .filter(
            models.UserLibraryEntry.user_id == current_user.id,
            models.Game.is_dlc == True,
            models.Game.is_collection == True,
            models.Game.is_collection_user_set == False,
        )
        .all()
    )
    for game in wrongly_flagged:
        game.is_collection = False
        cleared += 1

    db.commit()
    parts = []
    if flagged:
        parts.append(f"{flagged} newly marked as {'collections' if flagged != 1 else 'a collection'}")
    if cleared:
        parts.append(f"collection flag removed from {cleared} {'entries' if cleared != 1 else 'entry'}")
    if not parts:
        parts.append("no changes needed")
    return templates.TemplateResponse(
        request=request,
        name="partials/integrations_flash.html",
        context={"message": "Collection re-detection complete — " + ", ".join(parts) + "."},
    )


@router.post("/steam/sync-dlc")
def steam_sync_dlc(
    request: Request,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_web_user),
):
    try:
        result = steam.sync_dlc_flags(db, current_user)
    except Exception as e:
        return templates.TemplateResponse(
            request=request,
            name="partials/integrations_flash.html",
            context={"error": str(e)},
        )
    msg = f"Checked {result['checked']} apps — found {result['found_dlc']} DLC, linked {result['linked']} to base games."
    return templates.TemplateResponse(
        request=request,
        name="partials/integrations_flash.html",
        context={"message": msg},
    )


@router.get("/steam/enrichment-status")
def steam_enrichment_status(
    request: Request,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_web_user),
):
    pending = (
        db.query(models.GameRelease)
        .join(models.UserLibraryEntry)
        .filter(
            models.UserLibraryEntry.user_id == current_user.id,
            models.GameRelease.source == "steam",
            models.GameRelease.metadata_fetched_at == None,
        )
        .count()
    )
    total = (
        db.query(models.GameRelease)
        .join(models.UserLibraryEntry)
        .filter(
            models.UserLibraryEntry.user_id == current_user.id,
            models.GameRelease.source == "steam",
        )
        .count()
    )
    return templates.TemplateResponse(
        request=request,
        name="partials/enrichment_status.html",
        context={"pending": pending, "total": total},
    )


@router.get("/steam/artwork-verification-status")
def steam_artwork_verification_status(
    request: Request,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_web_user),
):
    """Artwork URL verification status for the current user's library entries.

    Only counts native-source rows (steam, psn) — SGDB rows are excluded from
    verification to avoid hitting their rate limit.
    """
    _NATIVE = ("steam", "psn")
    user_release_ids = (
        db.query(models.GameRelease.id)
        .join(models.UserLibraryEntry)
        .filter(models.UserLibraryEntry.user_id == current_user.id)
        .scalar_subquery()
    )
    pending = (
        db.query(models.GameArtwork)
        .filter(
            models.GameArtwork.release_id.in_(user_release_ids),
            models.GameArtwork.source.in_(_NATIVE),
            models.GameArtwork.verified_at == None,
        )
        .count()
    )
    total = (
        db.query(models.GameArtwork)
        .filter(
            models.GameArtwork.release_id.in_(user_release_ids),
            models.GameArtwork.source.in_(_NATIVE),
        )
        .count()
    )
    invalid = (
        db.query(models.GameArtwork)
        .filter(
            models.GameArtwork.release_id.in_(user_release_ids),
            models.GameArtwork.source.in_(_NATIVE),
            models.GameArtwork.is_valid == False,
        )
        .count()
    )
    return templates.TemplateResponse(
        request=request,
        name="partials/artwork_verification_status.html",
        context={"pending": pending, "total": total, "invalid": invalid},
    )


@router.post("/steam/enrichment-refresh")
def steam_enrichment_refresh(
    request: Request,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_web_user),
):
    """
    Re-queue all Steam entries for metadata enrichment by nulling metadata_fetched_at.
    raw_data["appdetails"] is untouched — existing metadata stays visible until
    the background worker overwrites each entry with fresh data.
    """
    release_ids = [
        row[0]
        for row in db.query(models.GameRelease.id)
        .join(models.UserLibraryEntry)
        .filter(
            models.UserLibraryEntry.user_id == current_user.id,
            models.GameRelease.source == "steam",
        )
        .all()
    ]
    updated = (
        db.query(models.GameRelease)
        .filter(models.GameRelease.id.in_(release_ids))
        .update({"metadata_fetched_at": None}, synchronize_session=False)
    )
    db.commit()
    return templates.TemplateResponse(
        request=request,
        name="partials/integrations_flash.html",
        context={"message": f"Queued {updated} entries for metadata refresh — existing data stays in place until updated."},
    )


_APP_PLACEHOLDER_RE = re.compile(r"^App \d+$")


@router.post("/steam/backfill-display-names")
def backfill_steam_display_names(
    request: Request,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_web_user),
):
    """Re-process every Steam game in the user's library:

    1. If the title is the "App NNNNNN" sync placeholder AND we have cached
       appdetails with a real name, replace the title with the real name.
       (Same path the enrichment worker now follows, but applied retroactively
       to entries that were enriched before that fix existed.)
    2. Re-apply the _clean_title heuristic to compute display_name. Updates
       display_name when the heuristic now produces a different / better
       output than what's stored, or clears it when title no longer needs
       cleaning.

    Skips games where display_name_user_set is True — manual edits stick.
    No network calls; reads from cached release.raw_data only."""
    rows = (
        db.query(models.Game, models.GameRelease)
        .join(models.GameRelease, models.GameRelease.game_id == models.Game.id)
        .join(models.UserLibraryEntry, models.UserLibraryEntry.release_id == models.GameRelease.id)
        .filter(
            models.UserLibraryEntry.user_id == current_user.id,
            models.GameRelease.source == "steam",
            models.Game.display_name_user_set.is_(False),
        )
        .all()
    )
    # Dedupe in case a game has multiple Steam releases — take the first
    # release we see for each game (any of them carries appdetails).
    games_by_id: dict[int, tuple[models.Game, models.GameRelease]] = {}
    for game, release in rows:
        games_by_id.setdefault(game.id, (game, release))

    updated = 0
    for game, release in games_by_id.values():
        changed = False

        # 1. App-NNNN placeholder → real name from cached appdetails.
        if _APP_PLACEHOLDER_RE.match(game.title):
            details = (release.raw_data or {}).get("appdetails") or {}
            real_name = (details.get("name") or "").strip()
            if real_name and real_name != game.title:
                game.title = real_name
                changed = True

        # 2. Re-apply title-cleaning heuristic.
        cleaned = steam._clean_title(game.title)
        if cleaned != game.title and cleaned != game.display_name:
            game.display_name = cleaned
            changed = True
        elif cleaned == game.title and game.display_name is not None:
            game.display_name = None
            changed = True

        if changed:
            updated += 1
        elif cleaned == game.title and game.display_name is not None:
            # Title no longer needs cleaning — drop the now-redundant display_name.
            game.display_name = None
            updated += 1
    db.commit()
    return templates.TemplateResponse(
        request=request,
        name="partials/integrations_flash.html",
        context={"message": f"Display-name cleanup complete — {updated} entries updated."},
    )


@router.post("/steam/requeue-broken-cover-art")
def requeue_broken_cover_art(
    request: Request,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_web_user),
):
    """Re-queue enrichment for Steam releases whose cover_h URL needs to be
    updated to Steam's new hashed CDN format.

    Two cases are caught:
      1. Confirmed-invalid: is_valid=False — the verification worker confirmed
         the constructed URL 404s.
      2. Old constructed URL, not yet verified: is_valid=True, verified_at=NULL,
         URL matches the legacy cdn.akamai.steamstatic.com pattern. These were
         enriched before _sync_header_artwork_from_appdetails existed so never
         got the real hashed URL from appdetails. For old games the URL will
         match and nothing changes; for new-CDN games (like PRAGMATA) it gets
         corrected.

    Safe to run repeatedly."""
    from sqlalchemy import or_, select

    # select() rather than Query.subquery(): IN() given a subquery is coerced
    # with a deprecation warning in SQLAlchemy 2.
    # Case 1: confirmed invalid
    invalid_subq = select(models.GameArtwork.release_id).where(
        models.GameArtwork.artwork_type == "cover_h",
        models.GameArtwork.source == "steam",
        models.GameArtwork.is_valid.is_(False),
    )
    # Case 2: old constructed URL, not yet verified by the worker
    old_cdn_subq = select(models.GameArtwork.release_id).where(
        models.GameArtwork.artwork_type == "cover_h",
        models.GameArtwork.source == "steam",
        models.GameArtwork.is_valid.is_(True),
        models.GameArtwork.verified_at.is_(None),
        models.GameArtwork.url.like("%cdn.akamai.steamstatic.com/steam/apps/%"),
    )
    releases = (
        db.query(models.GameRelease)
        .join(models.UserLibraryEntry, models.UserLibraryEntry.release_id == models.GameRelease.id)
        .filter(
            models.UserLibraryEntry.user_id == current_user.id,
            models.GameRelease.source == "steam",
            models.GameRelease.metadata_fetched_at.isnot(None),
            or_(
                models.GameRelease.id.in_(invalid_subq),
                models.GameRelease.id.in_(old_cdn_subq),
            ),
        )
        .all()
    )
    for release in releases:
        release.metadata_fetched_at = None
    db.commit()
    n = len(releases)
    msg = f"Re-queued {n} entr{'y' if n == 1 else 'ies'} for cover art refresh." if n else "No broken cover art found."
    return templates.TemplateResponse(
        request=request,
        name="partials/integrations_flash.html",
        context={"message": msg},
    )


# ─── SteamGridDB ──────────────────────────────────────────────────────────


@router.get("/steamgriddb")
def steamgriddb_page(
    request: Request,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_web_user),
):
    return templates.TemplateResponse(
        request=request,
        name="integrations_steamgriddb.html",
        context={"current_user": current_user, **_base_ctx(db, current_user, request)},
    )


@router.post("/steamgriddb/credentials")
def save_steamgriddb_credentials(
    request: Request,
    steamgriddb_api_key: str = Form(""),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_web_user),
):
    current_user.steamgriddb_api_key = steamgriddb_api_key.strip() or None
    db.commit()
    response = templates.TemplateResponse(
        request=request,
        name="partials/integrations_flash.html",
        context={"message": "SteamGridDB API key saved."},
    )
    response.headers["HX-Refresh"] = "true"
    return response


_SGDB_IMAGE_LABELS = {
    "v": "vertical cover",
    "h": "horizontal cover",
    "hero": "hero image",
    "logo": "logo",
}


@router.get("/steamgriddb/search")
def steamgriddb_search(
    request: Request,
    entry_id: int,
    image_type: str,
    page: int = 0,
    query: str | None = None,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_web_user),
):
    """Return art candidates for a library entry from SGDB. Used by the picker
    modal for covers, heroes, and logos.

    image_type: 'v' | 'h' | 'hero' | 'logo'
    query: optional override for the title search term; when omitted the entry's
           display_title is used. Steam entries try the appid endpoint first
           regardless of whether a custom query is supplied.
    page: zero-indexed. The picker's "Load more" button hits this with page+1.
    """
    if image_type not in sgdb.IMAGE_TYPES:
        return Response(status_code=400)
    if not current_user.steamgriddb_api_key:
        return templates.TemplateResponse(
            request=request,
            name="partials/sgdb_cover_results.html",
            context={"error": "Set your SteamGridDB API key on the integrations page first.", "candidates": []},
        )

    entry = (
        db.query(models.UserLibraryEntry)
        .options(joinedload(models.UserLibraryEntry.release).joinedload(models.GameRelease.game))
        .filter_by(id=entry_id, user_id=current_user.id)
        .first()
    )
    if not entry:
        return Response(status_code=404)
    release = entry.release
    game = release.game
    search_term = query.strip() if query and query.strip() else game.display_title

    # Refuse to search SGDB by an "App NNNNNN" placeholder — it returns
    # nothing useful (or a random wrong match). If the user supplied a custom
    # query override that's fine; otherwise tell them to fix the title first.
    import re as _re

    if not query and _re.match(r"^App \d+$", game.title or ""):
        return templates.TemplateResponse(
            request=request,
            name="partials/sgdb_cover_results.html",
            context={
                "error": "This entry still has a placeholder title (App NNNNNN) — fix the title before searching for art.",
                "candidates": [],
            },
        )

    try:
        sgdb_game = None
        # Steam appid lookup only when no custom query is supplied — a custom
        # query implies the user wants to search by title, not by appid.
        if not query and release.source == "steam" and release.external_id:
            sgdb_game = sgdb.lookup_by_steam_appid(current_user.steamgriddb_api_key, release.external_id)
        if sgdb_game:
            candidates = sgdb.fetch_images_for_game(current_user.steamgriddb_api_key, sgdb_game["id"], image_type, page=page)
        else:
            # The ladder applies to a typed query too. "Ninja Gaiden Sigma
            # Plus" typed by hand IS found -- and has no horizontal covers, so
            # this said "no candidates for this image type" and stopped, one
            # rung above the six that "Ninja Gaiden Sigma" has.
            sgdb_game, candidates = sgdb.find_game_art(current_user.steamgriddb_api_key, search_term, image_type, page=page)
    except Exception as e:
        _logger.warning("SteamGridDB search failed: %s", e)
        return templates.TemplateResponse(
            request=request,
            name="partials/sgdb_cover_results.html",
            context={"error": f"SteamGridDB lookup failed: {e}", "candidates": []},
        )

    return templates.TemplateResponse(
        request=request,
        name="partials/sgdb_cover_results.html",
        context={
            "candidates": candidates,
            "entry_id": entry_id,
            "image_type": image_type,
            "search_term": search_term,
            "page": page,
            "has_more": len(candidates) >= sgdb._GRID_PAGE_SIZE,
        },
    )


async def _run_sgdb_bulk_fill_job(job_id: str, user_id: int, image_type: str) -> None:
    """Background runner for the SGDB bulk-fill job."""
    jobs.update(job_id, status=jobs.JobStatus.RUNNING)
    db = SessionLocal()
    try:
        user = db.query(models.User).filter(models.User.id == user_id).first()
        if user is None:
            jobs.mark_failed(job_id, "User no longer exists.")
            return

        def on_progress(done: int, total: int, title: str) -> None:
            jobs.update(job_id, progress={"done": done, "total": total, "title": title})

        result = await asyncio.to_thread(sgdb.bulk_fill_missing, db, user, image_type, on_progress)
        label = _SGDB_IMAGE_LABELS.get(image_type, image_type)
        header = f"SteamGridDB {label} fill complete"
        delta = f"+{result['filled']:,} filled · {result['no_candidate']:,} no match · {result['skipped']:,} already had art"
        if result["errored"]:
            delta += f" · {result['errored']:,} errored"
        jobs.mark_done(job_id, f"{header}\n{delta}")
    except ValueError as e:
        jobs.mark_failed(job_id, str(e))
    except Exception as e:
        _logger.exception("SGDB bulk fill job %s failed", job_id)
        jobs.mark_failed(job_id, f"Job failed: {e}")
    finally:
        db.close()


@router.get("/steamgriddb/fill-status")
def sgdb_fill_status(
    request: Request,
    current_user: models.User = Depends(get_web_user),
):
    """Return live progress for any running SGDB bulk-fill job. Returns empty
    when no job is active so the polling div removes itself from the DOM."""
    active = [j for j in jobs.active_jobs_for(current_user.id) if j.kind.startswith("sgdb_fill_")]
    job = active[0] if active else None
    return templates.TemplateResponse(
        request=request,
        name="partials/sgdb_fill_status.html",
        context={"job": job},
    )


@router.post("/steamgriddb/fill-missing")
async def steamgriddb_fill_missing(
    request: Request,
    image_type: str = Form(...),
    current_user: models.User = Depends(get_web_user),
):
    """Kick off the bulk fill job for the given image type."""
    if image_type not in sgdb.IMAGE_TYPES:
        return Response(status_code=400)
    if not current_user.steamgriddb_api_key:
        return templates.TemplateResponse(
            request=request,
            name="partials/integrations_flash.html",
            context={"error": "Set your SteamGridDB API key first."},
            status_code=422,
        )
    active = jobs.active_jobs_for(current_user.id)
    if active:
        return templates.TemplateResponse(
            request=request,
            name="partials/integrations_flash.html",
            context={"error": "Another job is already running — please wait for it to finish."},
            status_code=409,
        )
    kind = f"sgdb_fill_{image_type}"
    job = jobs.create(user_id=current_user.id, kind=kind)
    asyncio.create_task(_run_sgdb_bulk_fill_job(job.id, current_user.id, image_type))
    return templates.TemplateResponse(
        request=request,
        name="partials/sgdb_fill_status.html",
        context={"job": job},
    )


def kick_psn_enrichment(user: models.User) -> list[str]:
    """Enrich the entries a review just created — artwork, then store metadata.

    A sync chains these itself, but rows confirmed afterwards arrive too late
    for that pass, which used to mean "sync again" purely as a chore. Fired when
    the review queue EMPTIES rather than per confirm: clicking through 54 rows
    would otherwise spawn 54 pairs of jobs.

    Both jobs self-gate — the fill only touches entries missing art, and
    store_is_stale() skips anything already enriched — so a firing that turns
    out to have nothing to do costs almost nothing.
    """
    # Same chain as after a sync, and serialised for the same reason: two
    # writers holding transactions across HTTP calls exhaust SQLite's
    # busy_timeout and one dies on "database is locked".
    asyncio.create_task(_run_psn_followups(user.id, added=True, needs_review=False, has_sgdb_key=bool(user.steamgriddb_api_key)))
    return ["psn_store_refresh"] + (["sgdb_fill_all"] if user.steamgriddb_api_key else [])


async def _run_sgdb_fill_all_job(job_id: str, user_id: int, sources: set[str] | None = None) -> None:
    """Background runner: fill all four SGDB artwork types in one pass.

    sources restricts the fill to entries of those release sources (e.g.
    {"psn"} for the post-import auto-fill); None fills the whole library.
    """
    jobs.update(job_id, status=jobs.JobStatus.RUNNING)
    # Pause the ambient enrichment + artwork-verification workers for the
    # duration. Otherwise three background writers (this fill, Steam metadata
    # enrichment, URL verification) serialize against the one SQLite writer and
    # the foreground app crawls — the post-PSN-import freeze.
    worker_state.pause_enrichment()
    db = SessionLocal()
    try:
        user = db.query(models.User).filter(models.User.id == user_id).first()
        if user is None:
            jobs.mark_failed(job_id, "User no longer exists.")
            return

        def on_progress(done: int, total: int, title: str) -> None:
            jobs.update(job_id, progress={"done": done, "total": total, "title": title})

        result = await asyncio.to_thread(sgdb.bulk_fill_all_missing, db, user, on_progress, sources)
        pt = result["per_type"]
        lines = [
            "SteamGridDB artwork fill complete",
            f"+{result['filled']:,} filled · {result['no_candidate']:,} no match · {result['skipped']:,} already had art",
            " · ".join(f"{_SGDB_IMAGE_LABELS.get(t, t)}: +{pt[t]['filled']:,}" for t in sgdb.IMAGE_TYPES),
        ]
        if result["errored"]:
            lines.append(f"{result['errored']:,} errored")
        jobs.mark_done(job_id, "\n".join(lines))
    except ValueError as e:
        jobs.mark_failed(job_id, str(e))
    except Exception as e:
        _logger.exception("SGDB fill-all job %s failed", job_id)
        jobs.mark_failed(job_id, f"Job failed: {e}")
    finally:
        worker_state.resume_enrichment()
        db.close()


@router.post("/steamgriddb/fill-all")
async def steamgriddb_fill_all(request: Request, current_user: models.User = Depends(get_web_user)):
    """Kick off a single job that fills all four artwork types (v/h/hero/logo)."""
    if not current_user.steamgriddb_api_key:
        return templates.TemplateResponse(
            request=request,
            name="partials/integrations_flash.html",
            context={"error": "Set your SteamGridDB API key first."},
            status_code=422,
        )
    if jobs.active_jobs_for(current_user.id):
        return templates.TemplateResponse(
            request=request,
            name="partials/integrations_flash.html",
            context={"error": "Another job is already running — please wait for it to finish."},
            status_code=409,
        )
    job = jobs.create(user_id=current_user.id, kind="sgdb_fill_all", label="Artwork fill")
    asyncio.create_task(_run_sgdb_fill_all_job(job.id, current_user.id))
    return templates.TemplateResponse(request=request, name="partials/sgdb_fill_status.html", context={"job": job})


# ---------------------------------------------------------------------------
# IGDB / Twitch
# ---------------------------------------------------------------------------


@router.get("/igdb")
def igdb_page(
    request: Request,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_web_user),
):
    return templates.TemplateResponse(
        request=request,
        name="integrations_igdb.html",
        context={"current_user": current_user, **_base_ctx(db, current_user, request)},
    )


@router.post("/igdb/credentials")
def save_igdb_credentials(
    request: Request,
    twitch_client_id: str = Form(""),
    twitch_client_secret: str = Form(""),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_web_user),
):
    current_user.twitch_client_id = twitch_client_id.strip() or None
    current_user.twitch_client_secret = twitch_client_secret.strip() or None
    db.commit()
    response = templates.TemplateResponse(
        request=request,
        name="partials/integrations_flash.html",
        context={"message": "IGDB credentials saved."},
    )
    response.headers["HX-Refresh"] = "true"
    return response


@router.post("/igdb/test")
def test_igdb_credentials(
    request: Request,
    current_user: models.User = Depends(get_web_user),
):
    if not current_user.twitch_client_id or not current_user.twitch_client_secret:
        return templates.TemplateResponse(
            request=request,
            name="partials/integrations_flash.html",
            context={"error": "Set your Client ID and Secret first."},
            status_code=422,
        )
    ok, message = _igdb.test_credentials(
        current_user.twitch_client_id,
        current_user.twitch_client_secret,
    )
    return templates.TemplateResponse(
        request=request,
        name="partials/integrations_flash.html",
        context={"message": message} if ok else {"error": message},
        status_code=200 if ok else 502,
    )


@router.get("/igdb/search")
def igdb_search(
    request: Request,
    q: str = "",
    current_user: models.User = Depends(get_web_user),
):
    """Typeahead game search against IGDB. Returns a results partial."""
    if not current_user.twitch_client_id or not current_user.twitch_client_secret:
        return templates.TemplateResponse(
            request=request,
            name="partials/igdb_search_results.html",
            context={"results": [], "error": "IGDB not configured."},
        )
    q = q.strip()
    if not q:
        return templates.TemplateResponse(
            request=request,
            name="partials/igdb_search_results.html",
            context={"results": []},
        )
    try:
        results = _igdb.search_games(
            current_user.twitch_client_id,
            current_user.twitch_client_secret,
            q,
            limit=15,
        )
        # IGDB's search engine returns 0 results for some partial-word queries
        # (e.g. "Shin Megami Te" gives nothing, "Shin Megami T" and "Shin Megami
        # Tensei" both give 15). If we get nothing and the query is multi-word,
        # retry with the last word dropped so typing doesn't cause blank gaps.
        if not results and " " in q:
            fallback_q = q.rsplit(" ", 1)[0].strip()
            if fallback_q:
                results = _igdb.search_games(
                    current_user.twitch_client_id,
                    current_user.twitch_client_secret,
                    fallback_q,
                    limit=15,
                )
    except Exception as e:
        _logger.warning("IGDB search error: %s", e)
        results = []
    return templates.TemplateResponse(
        request=request,
        name="partials/igdb_search_results.html",
        context={"results": results},
    )


@router.get("/igdb/game/{igdb_id}")
def igdb_game_lookup(
    request: Request,
    igdb_id: int,
    current_user: models.User = Depends(get_web_user),
):
    """Look up a single IGDB game by numeric ID — used by the paste-ID Lookup flow.

    Returns the same igdb_search_results.html partial with one result card so the
    user can confirm the game name/platforms before clicking to link it.
    """
    if not current_user.twitch_client_id or not current_user.twitch_client_secret:
        return templates.TemplateResponse(
            request=request,
            name="partials/igdb_search_results.html",
            context={"results": []},
        )
    try:
        game = _igdb.fetch_game_brief(
            current_user.twitch_client_id,
            current_user.twitch_client_secret,
            igdb_id,
        )
        results = [game] if game else []
    except Exception as e:
        _logger.warning("IGDB game lookup error for id=%d: %s", igdb_id, e)
        results = []
    return templates.TemplateResponse(
        request=request,
        name="partials/igdb_search_results.html",
        context={"results": results},
    )


@router.get("/igdb/platforms")
def igdb_platform_list(
    request: Request,
    current_user: models.User = Depends(get_web_user),
):
    """Fetch IGDB's full platform catalogue and render it as a reference table.

    Read-only — no DB writes. Intended so the user can look up IGDB platform
    IDs when they want to add new platforms via migration.
    """
    if not current_user.twitch_client_id or not current_user.twitch_client_secret:
        return templates.TemplateResponse(
            request=request,
            name="partials/igdb_platform_list.html",
            context={"platforms": [], "error": "IGDB credentials not configured."},
        )
    try:
        platforms = _igdb.fetch_platforms(
            current_user.twitch_client_id,
            current_user.twitch_client_secret,
        )
    except Exception as e:
        _logger.warning("IGDB platform list fetch failed: %s", e)
        return templates.TemplateResponse(
            request=request,
            name="partials/igdb_platform_list.html",
            context={"platforms": [], "error": f"IGDB request failed: {e}"},
        )
    return templates.TemplateResponse(
        request=request,
        name="partials/igdb_platform_list.html",
        context={"platforms": platforms},
    )
