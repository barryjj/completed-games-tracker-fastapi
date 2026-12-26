import base64
import datetime
import json
import logging
import os
import re
import secrets
import time

import httpx
from sqlalchemy import Integer, and_, cast, func, or_
from sqlalchemy.orm import Session, joinedload

from . import models

# Title heuristics live in the platform-neutral titles module (lifted for the
# PSN sync — one implementation, one test suite). Re-exported here so existing
# imports (`from backend.steam import _infer_is_collection`) keep working.
from .titles import (  # noqa: F401
    _COLLECTION_RE,
    _clean_title,
    _infer_is_collection,
    _is_loud_caps,
    _smart_title_case,
)

# DLC-only patterns: cosmetic packs, season passes, artbooks, soundtracks,
# etc.  These are gated on is_dlc=True in _should_auto_hide — a real game
# won't have "Skin Pack" or "Season Pass" in its title in a way we'd hide.
# Trying to detect individual character names ("Mileena") is too brittle;
# we leave those for manual hide.
_AUTO_HIDE_DLC_RE = re.compile(
    r"\b("
    # Audio / book / wallpaper content
    r"soundtrack|ost|original\s+sound(track)?|"
    r"art\s*book|wallpapers?(\s*set)?|"
    # Standalone cosmetic items — word alone is enough; the *pack variants
    # below also catch compound forms like "Skin Pack" / "Costume Pack".
    r"skin|costume|outfit|"
    # Generic DLC pack / pass suffixes.
    # "pack" catches "Relic Rune Pack", "Starter Pack", etc.
    # "pass" catches "Year One Pass", "Battle Pass", "Annual Pass", etc.
    r"pack|pass|"
    r"cosmetic\s*pack|emotes?\s*pack|customization(\s+item)?\s*pack|"
    r"(skin|costume|outfit)\s*pack|cinematic\s*pack|"
    # Pass-suffix DLC (heavy in fighting games)
    r"(season|character|ultimate|stage|kombat)\s*pass|"
    r"character\s*\&\s*stage\s*pass|"
    # Avatar / profile cosmetics
    r"avatar\s*(skin|costume)|"
    # "DLC Playable Character" (Inti Creates pattern)
    r"dlc\s*playable\s*character|"
    # "Ultimate Add-On Bundle" / "Bonus Content" (purchase wrappers)
    r"add[- ]?on\s*bundle|"
    r"bonus\s+content|"
    # "Deluxe Edition Upgrade" pattern
    r"deluxe.*upgrade"
    r")\b",
    re.IGNORECASE,
)

# Title patterns that auto-hide regardless of is_dlc.
# - beta: real games don't ship with "beta" in the title.
# - public test: same idea as beta; "Public Test" is Steam's label for
#   opt-in beta branches surfaced as separate library entries.
# - friend's pass: Steam reports these as type=game, but they are co-op
#   access tokens, not completable games. Must be Tier 1 (gate-free) because
#   the DLC-only tier never fires when is_dlc=False.
_AUTO_HIDE_TITLE_RE = re.compile(r"\bbeta\b|\bplaytest\b|\bpublic\s+test\b|\bfriend'?s\s+pass\b", re.IGNORECASE)

# Steam app types that are gate-free auto-hidden (no is_dlc check needed).
# If Steam tags something as one of these types there is no completable game
# inside it — hide unconditionally regardless of is_dlc.
_AUTO_HIDE_TYPES_GATE_FREE: frozenset[str] = frozenset({"music", "video", "episode"})

# Steam type "beta" always hides.
# Steam type "demo" hides only when "demo" also appears in the title (to
# preserve edge cases like "RE7: Beginning Hour" that Steam tags demo but
# that users may legitimately want to log).
_AUTO_HIDE_DEMO_TITLE_RE = re.compile(r"\bdemo\b", re.IGNORECASE)


def _should_auto_hide(title: str, appdetails: dict | None, is_dlc: bool) -> bool:
    """True if this entry should be hidden as non-completable content.

    Two-tier check:

    Tier 1 — gate-free (fires regardless of is_dlc):
      * app type is music / video / episode → always hide.
      * app type is beta → always hide.
      * app type is demo AND "demo" appears in the title → hide (keeps
        edge-cases like RE7: Beginning Hour visible if not named "demo").
      * title contains \\bbeta\\b → hide (catches beta builds Steam mislabels
        as type=game, e.g. "Elden Ring NIGHTREIGN Network Test Beta").

    Tier 2 — DLC-only (fires only when is_dlc=True):
      * title matches _AUTO_HIDE_DLC_RE (soundtracks, cosmetic packs,
        season passes, bonus content, deluxe upgrades, etc.).
    """
    app_type = (appdetails or {}).get("type", "")

    # --- Tier 1: gate-free (fire regardless of is_dlc) ---
    if re.match(r"^App \d+$", title or ""):
        return True
    if app_type in _AUTO_HIDE_TYPES_GATE_FREE:
        return True
    if app_type == "beta":
        return True
    if app_type == "demo" and _AUTO_HIDE_DEMO_TITLE_RE.search(title or ""):
        return True
    if _AUTO_HIDE_TITLE_RE.search(title or ""):
        return True

    # --- Tier 2: DLC-only ---
    if not is_dlc:
        return False
    return bool(_AUTO_HIDE_DLC_RE.search(title or ""))


logger = logging.getLogger(__name__)

STEAM_API_BASE = "https://api.steampowered.com"
STEAM_CDN = "https://cdn.akamai.steamstatic.com/steam/apps"

# Identify ourselves on every Steam request — Steam has been seen returning
# 404s to default Python User-Agents on some endpoints.
_HEADERS = {"User-Agent": "completed-games-tracker/1.0 (+https://github.com/barryjj/completed-games-tracker-fastapi)"}

# App list cache — refreshed from disk/API when stale
_APP_LIST_CACHE_PATH = os.path.join(os.path.dirname(__file__), "steam_applist_cache.json")
_APP_LIST_CACHE_TTL = datetime.timedelta(days=7)
_app_list_memory: dict[int, str] = {}
_app_list_cached_at: datetime.datetime | None = None


def get_owned_games(api_key: str, steam_id64: str) -> list[dict]:
    url = f"{STEAM_API_BASE}/IPlayerService/GetOwnedGames/v1/"
    params = {
        "key": api_key,
        "steamid": steam_id64,
        "include_appinfo": 1,
        "include_played_free_games": 1,
        "format": "json",
    }
    response = httpx.get(url, params=params, headers=_HEADERS, timeout=15)
    response.raise_for_status()
    data = response.json()
    games = data.get("response", {}).get("games", [])
    games.sort(key=lambda g: g.get("name", "").lower())
    return games


def get_app_list(api_key: str) -> dict[int, str]:
    """
    Return {appid: name} for every app on Steam.
    Cached to disk for 7 days; loaded into memory for the server's lifetime.

    Steam moved this endpoint: the old unauthenticated
    `ISteamApps/GetAppList/v2/` was deprecated in favor of
    `IStoreService/GetAppList/v1/`, which requires the API key and is paginated.
    Page size cap is 50,000; the full catalog is ~200k apps so this is ~4 calls.
    """
    global _app_list_memory, _app_list_cached_at
    now = datetime.datetime.now(datetime.UTC)

    # Memory hit
    if _app_list_memory and _app_list_cached_at and (now - _app_list_cached_at) < _APP_LIST_CACHE_TTL:
        return _app_list_memory

    # Disk hit
    if os.path.exists(_APP_LIST_CACHE_PATH):
        try:
            with open(_APP_LIST_CACHE_PATH) as f:
                data = json.load(f)
            cached_at = datetime.datetime.fromisoformat(data["cached_at"])
            if (now - cached_at) < _APP_LIST_CACHE_TTL:
                _app_list_memory = {int(k): v for k, v in data["apps"].items()}
                _app_list_cached_at = cached_at
                logger.info("Steam app list loaded from disk cache (%d apps)", len(_app_list_memory))
                return _app_list_memory
        except Exception as e:
            logger.warning("Failed to read app list cache: %s", e)

    # Fetch from Steam (paginated)
    logger.info("Fetching Steam app list from IStoreService/GetAppList...")
    app_dict: dict[int, str] = {}
    last_appid = 0
    page = 0
    while True:
        params = {
            "key": api_key,
            "max_results": 50000,
            "include_games": "true",
            "include_dlc": "true",
            "include_software": "true",
            "include_hardware": "false",
            "include_videos": "false",
        }
        if last_appid:
            params["last_appid"] = last_appid

        resp = httpx.get(
            f"{STEAM_API_BASE}/IStoreService/GetAppList/v1/",
            params=params,
            headers=_HEADERS,
            timeout=60,
        )
        resp.raise_for_status()
        body = resp.json().get("response", {})
        apps = body.get("apps", [])
        if not apps:
            break
        for a in apps:
            app_dict[a["appid"]] = a.get("name", "")
        page += 1
        logger.info("GetAppList page %d: +%d apps (total %d)", page, len(apps), len(app_dict))

        if not body.get("have_more_results"):
            break
        last_appid = body.get("last_appid", 0)
        if not last_appid:
            # Defensive: avoid infinite loop if Steam ever omits last_appid
            break

    logger.info("Fetched %d apps from Steam", len(app_dict))

    try:
        with open(_APP_LIST_CACHE_PATH, "w") as f:
            json.dump(
                {"cached_at": now.isoformat(), "apps": {str(k): v for k, v in app_dict.items()}},
                f,
            )
    except Exception as e:
        logger.warning("Failed to write app list cache: %s", e)

    _app_list_memory = app_dict
    _app_list_cached_at = now
    return _app_list_memory


def _artwork_url(appid: int, artwork_type: str) -> str | None:
    urls = {
        "cover_h": f"{STEAM_CDN}/{appid}/header.jpg",
        "cover_v": f"{STEAM_CDN}/{appid}/library_600x900.jpg",
        "hero": f"{STEAM_CDN}/{appid}/library_hero.jpg",
    }
    return urls.get(artwork_type)


def _import_owned_games(db: Session, user: models.User, games: list[dict]) -> dict:
    """
    Upsert Game/GameRelease/UserLibraryEntry rows for a list of GetOwnedGames entries.
    Returns counts; does NOT commit.
    """
    added = 0
    updated = 0

    for g in games:
        appid = str(g["appid"])
        title = g.get("name", f"App {appid}")
        playtime = g.get("playtime_forever", 0)
        last_played_ts = g.get("rtime_last_played")
        last_played = datetime.datetime.fromtimestamp(last_played_ts, tz=datetime.UTC) if last_played_ts else None

        release = db.query(models.GameRelease).filter_by(source="steam", external_id=appid).first()

        if release is None:
            cleaned = _clean_title(title)

            existing_game = (
                db.query(models.Game)
                .join(models.GameRelease)
                .join(models.UserLibraryEntry)
                .filter(
                    models.UserLibraryEntry.user_id == user.id,
                    models.Game.title == title,
                )
                .first()
            )

            if existing_game is not None:
                game = existing_game
                # Heuristic skip: respect user override on display_name.
                if not game.display_name_user_set and game.display_name is None and cleaned != title:
                    game.display_name = cleaned
            else:
                game = models.Game(
                    title=title,
                    display_name=cleaned if cleaned != title else None,
                    is_dlc=False,
                    is_collection=_infer_is_collection(title),
                )
                db.add(game)
                db.flush()

            release = models.GameRelease(
                game_id=game.id,
                platform="Steam",
                platform_id=models.resolve_platform_id(db, "Steam"),
                source="steam",
                external_id=appid,
                raw_data=g,
            )
            db.add(release)
            db.flush()

            for artwork_type in ("cover_h", "cover_v", "hero"):
                url = _artwork_url(int(appid), artwork_type)
                if url:
                    db.add(
                        models.GameArtwork(
                            release_id=release.id,
                            artwork_type=artwork_type,
                            source="steam",
                            url=url,
                        )
                    )
        else:
            raw = dict(release.raw_data or {})
            raw.update(g)
            release.raw_data = raw

        entry = db.query(models.UserLibraryEntry).filter_by(user_id=user.id, release_id=release.id).first()

        if entry is None:
            db.add(
                models.UserLibraryEntry(
                    user_id=user.id,
                    release_id=release.id,
                    playtime_minutes=playtime,
                    last_played_at=last_played,
                    import_source="steam_import",
                )
            )
            added += 1
        else:
            entry.playtime_minutes = playtime
            entry.last_played_at = last_played
            entry.updated_at = datetime.datetime.now(datetime.UTC)
            updated += 1
            # Repair listed games an earlier title match took for DLC or hid.
            # Enrichment runs once per app, so it won't come back for these.
            details = (release.raw_data or {}).get("appdetails")
            if details and (release.game.is_dlc or entry.is_hidden):
                _reconcile_dlc(release, details)
                _apply_auto_hide(release, details)

    return {"games_added": added, "games_updated": updated, "games_total": len(games)}


def _import_dlc(db: Session, user: models.User, dlc_appids: set[int], app_names: dict[int, str]) -> dict:
    """
    Upsert DLC entries for the given app IDs.
    - Existing releases: mark game.is_dlc=True unless the flag was set by hand
      or Steam types the app as a game;
      ensure user has a library entry.
    - New releases: create Game (is_dlc=True) + GameRelease + UserLibraryEntry.
    Does NOT commit.
    """
    # Bulk-load all existing Steam releases (avoids N+1 queries for 8k+ DLC)
    existing_releases: dict[str | None, models.GameRelease] = {
        r.external_id: r
        for r in db.query(models.GameRelease)
        .options(joinedload(models.GameRelease.game))
        .filter(models.GameRelease.source == "steam")
        .all()
    }

    # Bulk-load user's existing library entry release IDs
    user_release_ids: set[int] = {
        row[0] for row in db.query(models.UserLibraryEntry.release_id).filter(models.UserLibraryEntry.user_id == user.id).all()
    }

    newly_marked = 0
    newly_added = 0
    FLUSH_EVERY = 500

    for i, appid in enumerate(dlc_appids):
        appid_str = str(appid)
        release = existing_releases.get(appid_str)

        if release is not None:
            # Missing from the games list isn't proof: Steam leaves out plenty of
            # real games (delisted, free and never played), so its type wins.
            # Software isn't DLC either.
            known = _steam_type(release) in {"game", *_NOT_PLAYABLE}
            if not release.game.is_dlc and not release.game.is_dlc_user_set and not known:
                _mark_dlc(release.game)
                newly_marked += 1
            if release.id not in user_release_ids:
                db.add(
                    models.UserLibraryEntry(
                        user_id=user.id,
                        release_id=release.id,
                        import_source="steam_import",
                    )
                )
                user_release_ids.add(release.id)
                newly_added += 1
        else:
            title = app_names.get(appid) or f"App {appid}"
            cleaned = _clean_title(title)

            game = models.Game(
                title=title,
                display_name=cleaned if cleaned != title else None,
                is_dlc=True,
                is_collection=False,
            )
            db.add(game)
            db.flush()

            release = models.GameRelease(
                game_id=game.id,
                platform="Steam",
                platform_id=models.resolve_platform_id(db, "Steam"),
                source="steam",
                external_id=appid_str,
            )
            db.add(release)
            db.flush()

            for artwork_type in ("cover_h", "cover_v", "hero"):
                url = _artwork_url(appid, artwork_type)
                if url:
                    db.add(
                        models.GameArtwork(
                            release_id=release.id,
                            artwork_type=artwork_type,
                            source="steam",
                            url=url,
                        )
                    )

            db.add(
                models.UserLibraryEntry(
                    user_id=user.id,
                    release_id=release.id,
                    import_source="steam_import",
                )
            )
            existing_releases[appid_str] = release
            user_release_ids.add(release.id)
            newly_added += 1

        if (i + 1) % FLUSH_EVERY == 0:
            db.flush()

    db.flush()
    settle_dlc(db)

    return {
        "dlc_total": len(dlc_appids),
        "dlc_marked": newly_marked,
        "dlc_added": newly_added,
    }


def sync_steam_library(db: Session, user: models.User) -> dict:
    """Sync base games only via GetOwnedGames. Kept for backward compatibility."""
    if not user.steam_api_key or not user.steam_id64:
        raise ValueError("Steam API key and Steam ID are required.")

    games = get_owned_games(user.steam_api_key, user.steam_id64)
    result = _import_owned_games(db, user, games)
    user.steam_last_synced_at = datetime.datetime.now(datetime.UTC)
    db.commit()

    # Map old keys for backward compat
    return {"added": result["games_added"], "updated": result["games_updated"], "total": result["games_total"]}


class SteamCookiesExpiredError(ValueError):
    """The stored sessionid/steamLoginSecure cookies no longer authenticate.
    Subclasses ValueError so every existing catch keeps working; the job
    runner catches this subclass first to tag the failure with a
    machine-readable error_code, which the desktop shell uses to auto-run
    the cookie re-capture + retry loop."""


class SteamRefreshTokenExpiredError(SteamCookiesExpiredError):
    """Steam refused the stored refresh token, so nothing can be minted from
    it: the user has to sign in again. The one case where the desktop shell's
    sign-in window is the right answer, which is why it keeps the parent's
    error_code."""


# ─── Session renewal ───────────────────────────────────────────────────────
# steamLoginSecure is a 24-hour JWT. The refresh token captured beside it
# lasts months, and a browser quietly trades it for a new steamLoginSecure
# every day: POST the refresh token to finalizelogin, get back one settoken
# URL per Steam domain, POST each and read the new cookie off the reply. The
# app captured the refresh token (#208) but never made that trade, so every
# sync more than a day after a capture opened the sign-in window instead --
# and Steam, seeing a fresh WebView, asked for the QR code again.

_FINALIZE_LOGIN_URL = "https://login.steampowered.com/jwt/finalizelogin"
_STORE_HOST = "store.steampowered.com"
_RENEWAL_HEADERS = {
    **_HEADERS,
    "Accept": "application/json, text/plain, */*",
    "Origin": "https://steamcommunity.com",
    "Referer": "https://steamcommunity.com/",
}
# Renew when the access token has less than this left. A sync that starts
# with an hour of validity can outlive it; four hours is well clear of any
# sync and still leaves twenty hours of use per mint.
_ACCESS_TOKEN_MARGIN = datetime.timedelta(hours=4)


def _jwt_claims(cookie: str | None) -> dict:
    """Claims of a Steam JWT cookie ("<steamid>%7C%7C<jwt>", "<steamid>||<jwt>"
    or the bare JWT). Best effort: the token is Steam's to change, so anything
    unreadable is {} -- "unknown", never an error."""
    if not cookie:
        return {}
    try:
        token = cookie.split("%7C%7C")[-1].split("||")[-1]
        payload = token.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        claims = json.loads(base64.urlsafe_b64decode(payload))
        return claims if isinstance(claims, dict) else {}
    except Exception:
        return {}


def access_token_stale(user: models.User, now: datetime.datetime | None = None) -> bool:
    """Whether steamLoginSecure is expired or about to be. Read off the
    token's own exp claim; a cookie that does not parse falls back to the
    capture date (the token lasts 24h), and one with neither is unknown,
    which is "not stale" -- the empty-result retry in _owned_appids covers
    that case."""
    if not user.steam_login_secure:
        return True
    now = now or datetime.datetime.now(datetime.UTC)
    exp = _jwt_claims(user.steam_login_secure).get("exp")
    if exp:
        return datetime.datetime.fromtimestamp(exp, datetime.UTC) - now < _ACCESS_TOKEN_MARGIN
    captured = user.steam_cookies_captured_at
    if captured:
        if captured.tzinfo is None:
            captured = captured.replace(tzinfo=datetime.UTC)
        return now - captured > datetime.timedelta(hours=24) - _ACCESS_TOKEN_MARGIN
    return False


def renew_session(user: models.User) -> None:
    """Mint a fresh steamLoginSecure for the store from the stored refresh
    token, in place on `user` (the caller commits). Raises
    SteamRefreshTokenExpiredError when Steam refuses the refresh token, and
    SteamCookiesExpiredError when there is no refresh token to try; any
    other failure (network, a changed response shape) is left as the
    exception it is, since a sign-in window would not fix it."""
    if not user.steam_refresh_token:
        raise SteamCookiesExpiredError(
            "Steam session cookies have expired and no sign-in token is stored — re-capture the Steam session, then retry."
        )
    expires = user.steam_refresh_expires_at
    if expires is not None:
        if expires.tzinfo is None:
            expires = expires.replace(tzinfo=datetime.UTC)
        if expires <= datetime.datetime.now(datetime.UTC):
            raise SteamRefreshTokenExpiredError("The Steam sign-in token has expired — sign in to Steam again, then retry.")

    refresh = user.steam_refresh_token.split("%7C%7C")[-1].split("||")[-1]
    session_id = user.steam_session_id or secrets.token_hex(12)
    # Multipart, not urlencoded: that is what the Steam web client sends, and
    # the shape this was verified against.
    resp = httpx.post(
        _FINALIZE_LOGIN_URL,
        files={
            "nonce": (None, refresh),
            "sessionid": (None, session_id),
            "redir": (None, "https://steamcommunity.com/login/home/?goto="),
        },
        headers=_RENEWAL_HEADERS,
        timeout=30,
    )
    body = resp.json() if resp.headers.get("content-type", "").startswith("application/json") else {}
    transfers = body.get("transfer_info") or []
    if resp.status_code != 200 or body.get("error") or not transfers:
        # finalizelogin answers a dead or revoked refresh token with an error
        # code (and no transfer list), which is the one failure that needs a
        # person: the desktop shell's sign-in window comes from this code.
        logger.warning("Steam refused the refresh token: HTTP %s, error=%s", resp.status_code, body.get("error"))
        raise SteamRefreshTokenExpiredError("The Steam sign-in token was refused — sign in to Steam again, then retry.")

    store = next((t for t in transfers if _STORE_HOST in str(t.get("url", ""))), None)
    if store is None:
        raise RuntimeError(f"Steam finalizelogin returned no {_STORE_HOST} transfer: {[t.get('url') for t in transfers]}")
    params = {"steamID": str(user.steam_id64 or ""), **{k: str(v) for k, v in (store.get("params") or {}).items()}}
    set_resp = httpx.post(store["url"], files={k: (None, v) for k, v in params.items()}, headers=_HEADERS, timeout=30)
    set_resp.raise_for_status()
    cookies = [c for c in set_resp.headers.get_list("set-cookie") if c.startswith("steamLoginSecure=")]
    if not cookies:
        raise RuntimeError(f"Steam settoken for {_STORE_HOST} answered {set_resp.status_code} without a steamLoginSecure cookie")
    login_secure = cookies[0].split(";", 1)[0].split("=", 1)[1]

    user.steam_login_secure = login_secure
    user.steam_session_id = session_id
    user.steam_cookies_captured_at = datetime.datetime.now(datetime.UTC)
    rt_exp = _jwt_claims(login_secure).get("rt_exp")
    if rt_exp:
        user.steam_refresh_expires_at = datetime.datetime.fromtimestamp(rt_exp, datetime.UTC)
    logger.info("Renewed the Steam store session from the refresh token for user %s", user.steam_id64)


def _owned_appids(db: Session, user: models.User) -> set[int]:
    """_fetch_owned_appids, with the session kept alive: renew first when
    the access token is stale, and once more if Steam still answers with an
    empty library (a token that looked fine but was not). The renewed
    cookies are committed at once so they survive whatever the sync does
    next; without a refresh token this is exactly _fetch_owned_appids."""
    renewed = False
    if user.steam_refresh_token and access_token_stale(user):
        renew_session(user)
        db.commit()
        renewed = True
    try:
        return _fetch_owned_appids(user)
    except SteamCookiesExpiredError:
        if renewed or not user.steam_refresh_token:
            raise
        renew_session(user)
        db.commit()
        return _fetch_owned_appids(user)


def _fetch_owned_appids(user: models.User) -> set[int]:
    """Hit dynamicstore/userdata/ with the user's session cookies and return the
    set of every appid they own (games + DLC + tools + everything)."""
    if not user.steam_session_id or not user.steam_login_secure:
        raise ValueError("Browser cookies (sessionid + steamLoginSecure) are required.")
    resp = httpx.get(
        "https://store.steampowered.com/dynamicstore/userdata/",
        cookies={
            "sessionid": user.steam_session_id,
            "steamLoginSecure": user.steam_login_secure,
        },
        headers=_HEADERS,
        timeout=30,
    )
    resp.raise_for_status()
    owned = set(resp.json().get("rgOwnedApps", []))
    # Steam returns 200 with well-formed but empty ownership data instead of
    # an auth error when the session cookies are stale/expired — silently
    # treating this as "0 apps owned" instead of a failure meant every DLC
    # sync since cookies went stale quietly reported success while finding
    # nothing (missed real, newly-added DLC with no error surfaced anywhere).
    if not owned:
        raise SteamCookiesExpiredError("Steam session cookies have expired — sign in to Steam again to re-capture the session, then retry.")
    return owned


def sync_full_library(db: Session, user: models.User) -> dict:
    """
    Full sync: games via GetOwnedGames + DLC via rgOwnedApps + GetAppList name lookup.
    Requires API key, Steam ID64, and browser cookies.
    3 API calls total — no per-game scraping.
    """
    if not user.steam_api_key or not user.steam_id64:
        raise ValueError("Steam API key and Steam ID64 are required.")
    if not user.steam_session_id or not user.steam_login_secure:
        raise ValueError("Browser cookies (sessionid + steamLoginSecure) are required for full sync.")

    # 1. Base games with playtime
    logger.info("Fetching owned games for user %s", user.steam_id64)
    games = get_owned_games(user.steam_api_key, user.steam_id64)
    game_result = _import_owned_games(db, user, games)
    game_appids = {g["appid"] for g in games}

    # 2. All owned app IDs (games + DLC) via cookies
    logger.info("Fetching rgOwnedApps for user %s", user.steam_id64)
    all_owned = _owned_appids(db, user)

    # DLC = apps owned but not in the games list
    dlc_appids = all_owned - game_appids
    logger.info("Found %d owned apps, %d games, %d DLC", len(all_owned), len(game_appids), len(dlc_appids))

    # 3. App name index
    app_names = get_app_list(user.steam_api_key)

    # 4. Import DLC
    dlc_result = _import_dlc(db, user, dlc_appids, app_names)

    now = datetime.datetime.now(datetime.UTC)
    user.steam_last_synced_at = now
    user.steam_last_dlc_synced_at = now
    db.commit()

    return {**game_result, **dlc_result}


def sync_dlc_only(db: Session, user: models.User) -> dict:
    """
    Diagnostic: refresh DLC ownership without touching games. Uses the already-
    synced games in the DB as the baseline (no GetOwnedGames call), so this only
    needs cookies + the GetAppList catalog. Useful when you've already synced
    your games and only want to refresh DLC after Steam updates the catalog.
    """
    if not user.steam_api_key or not user.steam_id64:
        raise ValueError("Steam API key and Steam ID64 are required.")
    if not user.steam_session_id or not user.steam_login_secure:
        raise ValueError("Browser cookies (sessionid + steamLoginSecure) are required.")

    # Existing Steam games in the user's library — those appids are "games", not DLC
    rows = (
        db.query(models.GameRelease.external_id)
        .join(models.UserLibraryEntry)
        .join(models.Game)
        .filter(
            models.UserLibraryEntry.user_id == user.id,
            models.GameRelease.source == "steam",
            models.Game.is_dlc == False,
        )
        .all()
    )
    game_appids = {int(r[0]) for r in rows if r[0] and r[0].isdigit()}

    all_owned = _owned_appids(db, user)
    dlc_appids = all_owned - game_appids
    logger.info("DLC-only sync: %d owned, %d known games, %d DLC", len(all_owned), len(game_appids), len(dlc_appids))

    app_names = get_app_list(user.steam_api_key)
    dlc_result = _import_dlc(db, user, dlc_appids, app_names)

    user.steam_last_dlc_synced_at = datetime.datetime.now(datetime.UTC)
    db.commit()

    return dlc_result


def refresh_app_catalog(api_key: str) -> dict:
    """Force a re-fetch of the GetAppList catalog by invalidating both the
    memory and disk caches. Returns the new count."""
    global _app_list_memory, _app_list_cached_at
    _app_list_memory = {}
    _app_list_cached_at = None
    try:
        if os.path.exists(_APP_LIST_CACHE_PATH):
            os.remove(_APP_LIST_CACHE_PATH)
    except OSError as e:
        logger.warning("Could not remove app list cache file: %s", e)

    app_dict = get_app_list(api_key)
    return {"app_count": len(app_dict)}


def _sync_header_artwork_from_appdetails(db: Session, release: "models.GameRelease", details: dict) -> None:
    """If appdetails contains a header_image URL, persist it as the release's
    'cover_h' GameArtwork row (creating or updating as needed). This fixes
    coverage gaps for DLC entries whose legacy CDN URL 404s on the new
    hashed-path Steam assets."""
    header_url = (details or {}).get("header_image")
    if not header_url:
        return
    for art in release.artwork:
        if art.artwork_type == "cover_h":
            if art.url != header_url:
                art.url = header_url
                art.source = "steam"
                # Reset validation state — the URL changed, so any prior
                # is_valid=False from the verification pass is stale.
                art.is_valid = True
                art.verified_at = None
            return
    # No cover_h row yet — create one
    db.add(
        models.GameArtwork(
            release_id=release.id,
            artwork_type="cover_h",
            source="steam",
            url=header_url,
        )
    )


def _promote_dlc_children(db: Session, parent_game_id: int, dlc_appids: list[int]) -> None:
    """Cross-reference a parent game's dlc[] array against our library.

    Steam includes a `dlc` list on the parent game's appdetails even when the
    child entries return type=game themselves (e.g. standalone expansions like
    DOOM Eternal: The Ancient Gods).  When we see this list we can mark owned
    children as DLC and link their parent_id without waiting for the child's
    own appdetails to say type=dlc.

    Respects is_dlc_user_set and parent_id_user_set so manual overrides win.
    """
    for appid in dlc_appids:
        child_release = db.query(models.GameRelease).filter_by(source="steam", external_id=str(appid)).first()
        if not child_release:
            continue
        child_game = child_release.game
        if not child_game.is_dlc_user_set and not child_game.is_dlc:
            _mark_dlc(child_game)
            # A pass or pack enriched before its parent was taken for a game.
            _apply_auto_hide(child_release, (child_release.raw_data or {}).get("appdetails"))
        if not child_game.parent_id_user_set and child_game.parent_id is None:
            child_game.parent_id = parent_game_id


def _mark_dlc(game: models.Game) -> None:
    game.is_dlc = True
    if not game.is_collection_user_set:
        game.is_collection = False


def _in_games_list(release: models.GameRelease) -> bool:
    """Whether Steam's own games list (GetOwnedGames) has returned this app.
    Only that list carries playtime_forever; owned apps found through the
    store cookies, which is where DLC comes from, never have it."""
    return "playtime_forever" in (release.raw_data or {})


def _is_another_apps_page(release: models.GameRelease, details: dict | None) -> bool:
    """Whether the store answered with a different app's page. It does that for
    parts of a game with no page of their own: ask for a Tomb Raider outfit and
    you get Tomb Raider, whose name, type and DLC list aren't the outfit's."""
    page = (details or {}).get("steam_appid")
    return page is not None and str(page) != str(release.external_id)


def _reconcile_dlc(release: models.GameRelease, details: dict) -> None:
    """Set is_dlc from appdetails, in both directions. A hand-set flag wins.

    Steam types some season passes and bundle wrappers as "game", so that type
    alone isn't believed. Any of these still means DLC:
      1. parent_id is set: already linked to a base game (keeps the flag).
      2. appdetails has a fullgame: Steam links it to a base game itself.
      3. The title reads like an add-on (pass, pack, costume...). Not asked of
         an app in Steam's games list: DLC isn't listed there, so for those the
         words are just the name (Costume Quest, Snake Pass).

    For an app outside that list, Steam's app records outrank the store once
    they've been asked: the store says "game" for each of the SEGA Mega Drive
    Classics, and the records know they're DLC.
    """
    game = release.game
    if game.is_dlc_user_set:
        return
    listed = _in_games_list(release)
    kind = str(((release.raw_data or {}).get("app_info") or {}).get("type") or "").casefold()
    if kind == "game":
        # Listed or not: a beta the records call a game is one, hidden or not.
        if game.parent_id is None:
            game.is_dlc = False
        return
    if not listed:
        if kind == "dlc":
            if not game.is_dlc:
                _mark_dlc(game)
            return
        if kind in _NOT_PLAYABLE or _is_another_apps_page(release, details):
            return
    app_type = details.get("type", "game")
    if app_type == "dlc":
        if not game.is_dlc:
            _mark_dlc(game)
        return
    if app_type != "game":
        return
    has_fullgame = bool((details.get("fullgame") or {}).get("appid"))
    # is_dlc=False leaves only the words that hide anything (beta, friend's pass).
    reads_like_dlc = _should_auto_hide(game.title, details, is_dlc=not listed)
    if has_fullgame or reads_like_dlc:
        if not game.is_dlc:
            _mark_dlc(game)
    elif game.parent_id is None:
        game.is_dlc = False


def _apply_auto_hide(release: models.GameRelease, details: dict | None) -> None:
    """Hide soundtracks, cosmetic packs and the like, and bring back a listed
    game an earlier title match hid. Never touches a visibility set by hand."""
    game = release.game
    hide = _should_auto_hide(game.title, details, game.is_dlc)
    is_game = not game.is_dlc and (details or {}).get("type") == "game" and _in_games_list(release)
    for entry in release.library_entries:
        if entry.is_hidden_user_set:
            continue
        if hide:
            entry.is_hidden = True
        elif is_game:
            entry.is_hidden = False


def _backfill_title(game: models.Game, name: str | None) -> None:
    """Name a game the sync could only call "App 356474", because the appid
    wasn't in the Steam catalog. A display name set by hand stays."""
    real_name = (name or "").strip()
    if not real_name or not re.match(r"^App \d+$", game.title):
        return
    game.title = real_name
    if not game.display_name_user_set:
        cleaned = _clean_title(real_name)
        game.display_name = cleaned if cleaned != real_name else None


def apply_appdetails(db: Session, release: models.GameRelease, details: dict) -> None:
    """Store a fetched appdetails payload and everything that follows from it.
    Shared by the enrichment worker and the per-entry refresh. Does NOT commit."""
    app_type = details.get("type", "game")
    raw = dict(release.raw_data or {})
    raw["appdetails"] = details
    raw["appdetails_type"] = app_type
    release.raw_data = raw

    game = release.game

    borrowed = _is_another_apps_page(release, details)
    if not borrowed:
        _backfill_title(game, details.get("name"))
    _reconcile_dlc(release, details)

    # Link DLC to its base game if not already linked — but respect
    # user override on parent_id.
    if app_type == "dlc" and game.parent_id is None and not game.parent_id_user_set:
        fullgame = details.get("fullgame", {})
        parent_appid = str(fullgame.get("appid", "")).strip()
        if parent_appid:
            parent_release = db.query(models.GameRelease).filter_by(source="steam", external_id=parent_appid).first()
            if parent_release:
                game.parent_id = parent_release.game_id

    # Push DLC status down to children listed in the parent's dlc[].
    # Steam returns type=game on some standalone expansions (e.g. DOOM
    # Eternal: The Ancient Gods) even though the parent lists them as
    # DLC — so we need to look at the parent side, not just the child.
    if app_type in ("game", "dlc") and not borrowed:
        dlc_appids = details.get("dlc") or []
        if dlc_appids:
            _promote_dlc_children(db, game.id, dlc_appids)

    _apply_auto_hide(release, details)

    # Use appdetails' header_image URL when available — Steam migrated
    # some assets (newer DLC especially) to hashed paths on
    # shared.fastly.steamstatic.com that our legacy constructed
    # cdn.akamai.steamstatic.com URL doesn't match. appdetails returns
    # the actual current URL.
    _sync_header_artwork_from_appdetails(db, release, details)


def _fetch_appdetails(appid: int) -> dict | None:
    """
    Fetch app metadata from the Steam store API.
    - Returns the data dict when Steam reports success.
    - Returns None when Steam responds with {"success": false} — the app is
      delisted, region-locked, or otherwise permanently unavailable.
    - Raises on transient errors (network failure, HTTP 5xx, rate limits) so
      the caller can decide whether to retry rather than stamping the entry
      as enriched with no data.
    """
    resp = httpx.get(
        "https://store.steampowered.com/api/appdetails",
        # l/cc pinned: without them Steam localizes per request (geo/CDN
        # guess), which cached Portuguese genres/descriptions for some apps.
        params={"appids": appid, "l": "english", "cc": "us"},
        headers=_HEADERS,
        timeout=10,
    )
    resp.raise_for_status()
    result = resp.json().get(str(appid), {})
    if result.get("success"):
        return result.get("data", {})
    return None


# Sleep durations for the enrichment worker. Steam's appdetails endpoint is
# documented at roughly 200 requests per 5 minutes (~1 request every 1.5s).
# We use a safety-margined steady-state sleep and a much longer backoff on 429.
_ENRICH_SLEEP_OK = 2.0  # normal pace between successful requests
_ENRICH_SLEEP_429 = 60.0  # how long to wait when Steam rate-limits us


def enrich_next_batch(db: Session, batch_size: int = 5) -> int:
    """
    Fetch appdetails for the next batch of Steam entries missing metadata.
    - On Steam success: store payload, update DLC flag + parent link, stamp.
    - On Steam-confirmed unavailability (success=false): stamp anyway (no point retrying).
    - On transient errors (network/HTTP 5xx): leave metadata_fetched_at null
      so the worker picks the entry back up on the next cycle.
    Returns count still pending.
    """
    entries = (
        db.query(models.GameRelease)
        .options(joinedload(models.GameRelease.game))
        .filter(
            models.GameRelease.source == "steam",
            models.GameRelease.metadata_fetched_at == None,
        )
        .order_by(models.GameRelease.created_at.asc())
        .limit(batch_size)
        .all()
    )

    now = datetime.datetime.now(datetime.UTC)

    for release in entries:
        # A Steam release always has its appid; nullable only for manual ones.
        if not release.external_id:
            continue
        try:
            details = _fetch_appdetails(int(release.external_id))
        except httpx.HTTPStatusError as e:
            if e.response.status_code == 429:
                logger.warning(
                    "Steam rate-limited (429) for appid %s — backing off %.0fs",
                    release.external_id,
                    _ENRICH_SLEEP_429,
                )
                time.sleep(_ENRICH_SLEEP_429)
                return _pending_count(db)  # bail out of this batch; loop again later
            logger.warning(
                "appdetails fetch failed for appid %s (transient, will retry): %s",
                release.external_id,
                e,
            )
            time.sleep(_ENRICH_SLEEP_OK)
            continue
        except Exception as e:
            logger.warning(
                "appdetails fetch failed for appid %s (transient, will retry): %s",
                release.external_id,
                e,
            )
            time.sleep(_ENRICH_SLEEP_OK)
            continue

        if details is None:
            release.metadata_fetched_at = now
            db.commit()
            time.sleep(_ENRICH_SLEEP_OK)
            continue

        apply_appdetails(db, release, details)
        release.metadata_fetched_at = now
        db.commit()
        time.sleep(_ENRICH_SLEEP_OK)

    return _pending_count(db)


# ─── Base games the store won't name ───────────────────────────────────────
# The store API answers success=false once an app has no store page: anything
# delisted, and packs only ever sold inside a bundle (LEGO DC Super-Villains'
# Aquaman packs). Steam's own app records, the ones the client reads, still say
# what each belongs to. steamcmd.net is a public, read-only mirror of them.

_APP_INFO_URL = "https://api.steamcmd.net/v1/info/{appid}"
_NOT_PLAYABLE = {"application", "config", "series", "tool"}
_APP_INFO_SLEEP = 2.0  # one person's free service: no faster than the store


def _fetch_app_info(appid: int) -> dict:
    """An app's name, type and base game from Steam's app records, each "" when
    the records don't say. Raises on any failure, so the caller can try later.

    Deliberately without _HEADERS: it isn't Valve's, and gets an appid only."""
    resp = httpx.get(_APP_INFO_URL.format(appid=appid), timeout=20)
    resp.raise_for_status()
    body = resp.json()
    if body.get("status") != "success":
        raise ValueError(f"app info lookup answered {body.get('status')!r}")
    app = (body.get("data") or {}).get(str(appid)) or {}
    common, extended = app.get("common") or {}, app.get("extended") or {}
    return {
        "name": str(common.get("name") or ""),
        "type": str(common.get("type") or ""),
        "parent": str(common.get("parent") or extended.get("dlcforappid") or ""),
    }


def _without_base_game(db: Session):
    """Steam apps the store has been asked about and the app records haven't:
    DLC with no base game, and games that aren't in Steam's games list, which
    the store may only have called games."""
    raw = models.GameRelease.raw_data
    return (
        db.query(models.GameRelease)
        .join(models.GameRelease.game)
        .filter(
            models.GameRelease.source == "steam",
            models.GameRelease.metadata_fetched_at.isnot(None),
            models.Game.parent_id.is_(None),
            models.Game.parent_id_user_set.is_(False),
            func.json_type(raw, "$.app_info").is_(None),
            or_(
                models.Game.is_dlc.is_(True),
                and_(models.Game.is_dlc_user_set.is_(False), func.json_type(raw, "$.playtime_forever").is_(None)),
            ),
        )
    )


def _steam_type(release: models.GameRelease) -> str:
    """What Steam says an app is, lowercase, "" when it doesn't. The app records
    come first: the store calls tools like OBS Studio games."""
    raw = release.raw_data or {}
    details = raw.get("appdetails") or {}
    if not _in_games_list(release) and _is_another_apps_page(release, details):
        details = {}
    return str((raw.get("app_info") or {}).get("type") or details.get("type") or "").casefold()


def _settle_release(db: Session, release: models.GameRelease) -> None:
    """Act on what Steam's app records say: game or DLC, and of what. Hand-set
    values win, and nothing happens before the records have been asked."""
    game = release.game
    info = (release.raw_data or {}).get("app_info")
    if info is None or game.parent_id is not None:
        return
    _reconcile_dlc(release, (release.raw_data or {}).get("appdetails") or {"type": _steam_type(release)})
    if not game.is_dlc or not info.get("parent") or game.parent_id_user_set or _steam_type(release) == "game":
        return
    parent = db.query(models.GameRelease).filter_by(source="steam", external_id=info["parent"]).first()
    if parent and parent.game_id != release.game_id:
        game.parent_id = parent.game_id


def settle_dlc(db: Session) -> None:
    """_settle_release for every DLC without a base game that Steam has given
    an answer for, including one whose base game has only now been added.
    Does NOT commit."""
    raw = models.GameRelease.raw_data
    releases = (
        db.query(models.GameRelease)
        .join(models.GameRelease.game)
        .filter(
            models.GameRelease.source == "steam",
            models.Game.is_dlc.is_(True),
            models.Game.parent_id.is_(None),
            or_(
                func.lower(func.json_extract(raw, "$.app_info.type")) == "game",
                func.json_extract(raw, "$.app_info.parent") != "",
            ),
        )
        .all()
    )
    for release in releases:
        _settle_release(db, release)


def link_dlc_parents(db: Session, batch_size: int = 5) -> int:
    """Ask Steam's app records about the next few DLC without a base game.
    The answer is kept in raw_data["app_info"], so each is asked once.
    Returns how many are left; raises if the service can't be reached."""
    settle_dlc(db)
    db.commit()
    # Any order: one app that always errors can't hold up the rest.
    releases = _without_base_game(db).order_by(func.random()).limit(batch_size).all()
    for release in releases:
        info = _fetch_app_info(int(release.external_id or 0))
        # A sync or a hand edit may have landed while that was in flight.
        db.refresh(release)
        db.refresh(release.game)
        release.raw_data = {**(release.raw_data or {}), "app_info": info}
        nameless = re.match(r"^App \d+$", release.game.title)
        _backfill_title(release.game, info.get("name"))
        _settle_release(db, release)
        hide = _should_auto_hide(release.game.title, {"type": _steam_type(release)}, release.game.is_dlc)
        # Software, web series and Steam's own licence entries.
        hide = hide or (release.game.is_dlc and release.game.parent_id is None and _steam_type(release) in _NOT_PLAYABLE)
        for entry in release.library_entries:
            # Having no name is what hid a nameless one, so judge it again.
            if not entry.is_hidden_user_set and (hide or nameless):
                entry.is_hidden = hide
        db.commit()
        time.sleep(_APP_INFO_SLEEP)
    return _without_base_game(db).count()


def _pending_count(db: Session) -> int:
    return (
        db.query(models.GameRelease)
        .filter(
            models.GameRelease.source == "steam",
            models.GameRelease.metadata_fetched_at == None,
        )
        .count()
    )


# How old metadata must be before the idle worker re-queues it.
_METADATA_STALE_DAYS = 30
# How many entries to re-queue per idle cycle. At _ENRICH_SLEEP_OK per entry
# this is ~100s of work — well within Steam's rate limits.
_METADATA_REQUEUE_BATCH = 50


def requeue_stale_metadata(db: Session) -> int:
    """
    Re-queue Steam entries whose metadata is older than _METADATA_STALE_DAYS.

    Called by the enrichment worker when the NULL queue is fully drained (idle).
    Orders by appid DESC so recently released games — most likely to have
    changing URLs, titles, or CDN paths — cycle through first. Older catalog
    entries drift to the back naturally and still get refreshed, just later.

    Returns the number of entries re-queued (0 means nothing stale yet).
    """
    cutoff = datetime.datetime.now(datetime.UTC) - datetime.timedelta(days=_METADATA_STALE_DAYS)
    releases = (
        db.query(models.GameRelease)
        .filter(
            models.GameRelease.source == "steam",
            models.GameRelease.metadata_fetched_at != None,
            models.GameRelease.metadata_fetched_at < cutoff,
        )
        .order_by(cast(models.GameRelease.external_id, Integer).desc())
        .limit(_METADATA_REQUEUE_BATCH)
        .all()
    )
    for release in releases:
        release.metadata_fetched_at = None
    if releases:
        db.commit()
        logger.debug(
            "Enrichment idle: re-queued %d stale entries (oldest cutoff %s)",
            len(releases),
            cutoff.strftime("%Y-%m-%d"),
        )
    return len(releases)


# ---------------------------------------------------------------------------
# Artwork URL verification
# ---------------------------------------------------------------------------

_VERIFY_SLEEP_OK = 0.5  # between successful HEAD requests
_VERIFY_SLEEP_ERR = 2.0  # after a network error (transient)
_verify_logger = logging.getLogger("steam.artwork_verification")


def verify_artwork_batch(db: Session, batch_size: int = 50) -> int:
    """
    HEAD-check the next batch of GameArtwork rows that haven't been verified yet.

    - HTTP 2xx/3xx → is_valid=True
    - HTTP 4xx (404, 410, …) → is_valid=False  (URL is definitively broken)
    - Network / 5xx errors → skip; leave verified_at null so we retry next cycle.

    Returns the count of rows still pending verification (verified_at IS NULL).
    """
    # Only verify native platform sources (Steam CDN, PSN, etc.).
    # SGDB art lives in UserArtwork now; old GameArtwork rows with source="sgdb"
    # would hammer SGDB's rate limit for no benefit — skip them.
    _NATIVE_SOURCES = ("steam", "psn")
    rows = (
        db.query(models.GameArtwork)
        .filter(
            models.GameArtwork.verified_at == None,
            models.GameArtwork.source.in_(_NATIVE_SOURCES),
        )
        .order_by(models.GameArtwork.id.asc())
        .limit(batch_size)
        .all()
    )

    now = datetime.datetime.now(datetime.UTC)

    for art in rows:
        if not art.url:
            # No URL to check — stamp it so we don't keep visiting it.
            art.verified_at = now
            art.is_valid = False
            db.commit()
            continue

        try:
            resp = httpx.head(art.url, follow_redirects=True, timeout=10)
            if resp.status_code < 400:
                art.is_valid = True
            else:
                art.is_valid = False
                _verify_logger.debug(
                    "Artwork %d marked invalid: %s → HTTP %d",
                    art.id,
                    art.url,
                    resp.status_code,
                )
            art.verified_at = now
            db.commit()
            time.sleep(_VERIFY_SLEEP_OK)
        except Exception as e:
            _verify_logger.debug(
                "Artwork %d HEAD check failed (transient, will retry): %s",
                art.id,
                e,
            )
            time.sleep(_VERIFY_SLEEP_ERR)
            continue

    return _artwork_pending_count(db)


def _artwork_pending_count(db: Session) -> int:
    return (
        db.query(models.GameArtwork)
        .filter(
            models.GameArtwork.verified_at == None,
            models.GameArtwork.source.in_(("steam", "psn")),
        )
        .count()
    )
