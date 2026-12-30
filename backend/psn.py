"""PSN library crawl (issue #135).

PR 1 scope: fetch + merge + snapshot + report ONLY — no library writes. The
import path (creating Game/GameRelease/UserLibraryEntry rows from a snapshot)
is a separate, explicitly-triggered step landing in the follow-up PR.

Everything here is a Python port of the validated prototype at
~/Coding/psn-library-generator (Electron + psn-api): same auth chain, same
endpoints, same merge heuristics — with two deliberate upgrades the prototype
lacked: full pagination on every dataset (its played-games fetch returned 10
of an API-reported 147), and category filtering so media apps (e.g. "SONY
PICTURES CORE") never count as games. Whether Sony actually serves more than
the prototype saw is an open question — the report shows fetched vs
API-reported totals per dataset so the truth is visible either way.

Auth is derived fresh per run (NPSSO → access code → bearer token); nothing
is stored. Access tokens live ~1h, one run fits comfortably. A dead NPSSO
raises PsnNpssoExpiredError so the job layer can tag the failure for the
desktop shell's re-capture loop (mirrors steam.SteamCookiesExpiredError).
"""

import base64
import datetime
import json
import logging
import os
import re
import time
from collections import Counter
from urllib.parse import parse_qsl, urlparse

import httpx
from sqlalchemy import func
from sqlalchemy.orm import Session, contains_eager

from . import achievements, models, psn_store, titles
from .achievements import PC_SET_KEY, trophy_item_in, trophy_item_of  # noqa: F401

_logger = logging.getLogger(__name__)

# ─── Auth (params validated by the prototype; see memory/docs) ─────────────

_AUTHORIZE_URL = "https://ca.account.sony.com/api/authz/v3/oauth/authorize"
_TOKEN_URL = "https://ca.account.sony.com/api/authz/v3/oauth/token"
# Public client id of the PlayStation Android app — same identity psn-api,
# psnawp, and the prototype authenticate as. The Basic header is that
# client id + its fixed public secret, base64-encoded (from psn-api source).
_CLIENT_ID = "09515159-7237-4370-9b40-3806e67c0891"
_REDIRECT_URI = "com.scee.psxandroid.scecompcall://redirect"
_TOKEN_BASIC_AUTH = "Basic MDk1MTUxNTktNzIzNy00MzcwLTliNDAtMzgwNmU2N2MwODkxOnVjUGprYTV0bnRCMktxc1A="

_GRAPHQL_URL = "https://web.np.playstation.com/api/graphql/v1/op"
# Persisted-query hash for getPurchasedGameList (from psn-api dist source).
_PURCHASED_QUERY_HASH = "827a423f6a8ddca4107ac01395af2ec0eafd8396fc7fa204aaf9b7ed2eefa168"
_TROPHY_TITLES_URL = "https://m.np.playstation.com/api/trophy/v1/users/{account_id}/trophyTitles"
# Per trophy set: what the game defines, its DLC groups, and what this account
# has earned. All three take npServiceName=trophy|trophy2 (#136).
_TROPHY_SET_URL = "https://m.np.playstation.com/api/trophy/v1/npCommunicationIds/{npwr}/trophyGroups/all/trophies"
_TROPHY_GROUPS_URL = "https://m.np.playstation.com/api/trophy/v1/npCommunicationIds/{npwr}/trophyGroups"
_USER_TROPHIES_URL = "https://m.np.playstation.com/api/trophy/v1/users/{account_id}/npCommunicationIds/{npwr}/trophyGroups/all/trophies"
_PLAYED_URL = "https://m.np.playstation.com/api/gamelist/v2/users/{account_id}/titles"
# Which trophy set a title ID belongs to: up to five IDs per call, and only a
# useful answer for games the account has launched (#242).
_TITLE_SETS_URL = "https://m.np.playstation.com/api/trophy/v1/users/{account_id}/titles/trophyTitles"
_TITLE_SETS_BATCH = 5
# Who the bearer token belongs to. The token is a JWT whose payload carries
# account_id; this endpoint turns that into onlineId and avatars. The old
# path went the other way -- Online ID typed by the user, profile2 by name
# for the accountId -- which is why the app never knew who signed in.
_PROFILE_URL = "https://m.np.playstation.com/api/userProfile/v1/internal/users/{account_id}/profiles"
_PLAYED_URL = "https://m.np.playstation.com/api/gamelist/v2/users/{account_id}/titles"

_PAGE_SLEEP_S = 0.2
_MAX_PAGES = 100  # hard stop so an API quirk can never loop forever

DATA_DIR = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", "data"))


class PsnNpssoExpiredError(ValueError):
    """The stored NPSSO no longer authenticates. Subclasses ValueError so the
    job runner's existing catch keeps working; caught specifically to tag the
    failure with error_code='psn_npsso_expired' for the desktop shell's
    auto-re-capture loop."""


def _exchange_npsso(npsso: str) -> str:
    """NPSSO → access code → bearer access token. Raises PsnNpssoExpiredError
    when PSN won't issue a code (expired/invalid NPSSO)."""
    resp = httpx.get(
        _AUTHORIZE_URL,
        params={
            "access_type": "offline",
            "client_id": _CLIENT_ID,
            "redirect_uri": _REDIRECT_URI,
            "response_type": "code",
            "scope": "psn:mobile.v2.core psn:clientapp",
        },
        cookies={"npsso": npsso},
        follow_redirects=False,
        timeout=30,
    )
    location = resp.headers.get("location", "")
    if "?code=" not in location:
        raise PsnNpssoExpiredError("PSN NPSSO token has expired — sign in to PlayStation again and re-capture it, then retry.")
    # urlparse handles the custom scheme and keeps the '?' out of the query —
    # the prototype's JS URLSearchParams stripped a leading '?' silently, but
    # Python's query parsers don't (a naive split shipped 'code=None' to Sony
    # as a 400 once already).
    code = dict(parse_qsl(urlparse(location).query)).get("code")
    if not code:
        raise ValueError("PSN authorize redirect carried no access code — unexpected response shape.")
    token_resp = httpx.post(
        _TOKEN_URL,
        headers={"Authorization": _TOKEN_BASIC_AUTH, "Content-Type": "application/x-www-form-urlencoded"},
        data={
            "code": code,
            "redirect_uri": _REDIRECT_URI,
            "grant_type": "authorization_code",
            "token_format": "jwt",
        },
        timeout=30,
    )
    token_resp.raise_for_status()
    access_token = token_resp.json().get("access_token")
    if not access_token:
        raise ValueError("PSN token exchange returned no access token.")
    return access_token


def _bearer_get(token: str, url: str, params: dict | None = None) -> dict:
    resp = httpx.get(
        url,
        params=params,
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
        timeout=30,
    )
    resp.raise_for_status()
    return resp.json()


# avatars come as [{size, url}]; sizes seen: s/m/l/xl.
_AVATAR_SIZE_RANK = {"xl": 4, "l": 3, "m": 2, "s": 1}


def _largest_avatar_url(profile: dict) -> str | None:
    best, best_rank = None, -1
    for a in profile.get("avatars") or []:
        url = a.get("url")
        rank = _AVATAR_SIZE_RANK.get(str(a.get("size", "")).lower(), 0)
        if url and rank > best_rank:
            best, best_rank = url, rank
    return best


def _account_id_from_token(token: str) -> str:
    """The account the token was issued for, read off the JWT payload. No
    signature check -- Sony issued it to us a moment ago and every call it
    makes is checked by Sony; this only reads a claim."""
    try:
        payload = token.split(".")[1]
        claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
        return str(claims["account_id"])
    except (IndexError, KeyError, ValueError, TypeError) as e:
        raise ValueError("PSN access token carried no account id.") from e


def _whoami(token: str) -> tuple[str, str, str | None]:
    """(account_id, online_id, avatar_url) for the token's owner. One call."""
    account_id = _account_id_from_token(token)
    profile = _bearer_get(token, _PROFILE_URL.format(account_id=account_id))
    online_id = profile.get("onlineId")
    if not online_id:
        raise ValueError("PSN did not report an Online ID for this sign-in.")
    return account_id, str(online_id), _largest_avatar_url(profile)


def _sign_in(db: Session, user: models.User) -> tuple[str, str]:
    """Exchange the NPSSO and record who it belongs to. Returns (token,
    account_id). Every crawl and refresh starts here, so the stored Online ID
    and avatar always reflect the token in use."""
    if not user.psn_npsso:
        raise ValueError("A PSN NPSSO token is required.")
    token = _exchange_npsso(user.psn_npsso)
    account_id, online_id, avatar_url = _whoami(token)
    if online_id != user.psn_online_id or (avatar_url and avatar_url != user.psn_avatar_url):
        user.psn_online_id = online_id
        if avatar_url:
            user.psn_avatar_url = avatar_url
        db.commit()
    return token, account_id


def refresh_profile(db: Session, user: models.User) -> tuple[str | None, str | None]:
    """Lightweight profile refresh (no library crawl). Returns (online_id,
    avatar_url). Raises PsnNpssoExpiredError on a dead token."""
    _sign_in(db, user)
    return user.psn_online_id, user.psn_avatar_url


def refresh_avatar(db: Session, user: models.User) -> str | None:
    return refresh_profile(db, user)[1]


# ─── Fetchers (all paginated — the prototype's biggest gap) ────────────────


# Platforms asked of getPurchasedGameList. The original port requested only
# ps4/ps5, which meant every conclusion about "PSN doesn't return PS3/Vita-era
# purchases" was really a filter WE set (#181) — the snapshot contained PS4
# (583) and PS5 (161) and nothing else, because nothing else was asked for.
# Asking for the older platforms is the only way to find out.
_PURCHASED_PLATFORMS = ["ps3", "ps4", "ps5", "ps vita", "psp"]
# If Sony rejects the wider list (unknown token, changed enum), fall back to
# the pair known to work rather than failing the whole crawl.
_PURCHASED_PLATFORMS_FALLBACK = ["ps4", "ps5"]


def _fetch_purchased_pages(token: str, account_id: str, platforms: list[str]) -> list[dict]:
    """One full paged getPurchasedGameList run for a given platform list."""
    out: list[dict] = []
    start = 0
    for _ in range(_MAX_PAGES):
        variables = {
            "isActive": True,
            "platform": platforms,
            "size": 100,
            "start": start,
            "sortBy": "ACTIVE_DATE",
            "sortDirection": "desc",
            "accountId": account_id,
        }
        data = _bearer_get(
            token,
            _GRAPHQL_URL,
            params={
                "operationName": "getPurchasedGameList",
                "variables": json.dumps(variables),
                "extensions": json.dumps({"persistedQuery": {"version": 1, "sha256Hash": _PURCHASED_QUERY_HASH}}),
            },
        )
        if data.get("errors") and start == 0:
            raise ValueError(f"PSN rejected the purchased query: {data['errors']}")
        games = ((data.get("data") or {}).get("purchasedTitlesRetrieve") or {}).get("games") or []
        out.extend(games)
        if len(games) < 100:
            break
        start += 100
        time.sleep(_PAGE_SLEEP_S)
    return out


def _fetch_purchased(token: str, account_id: str) -> list[dict]:
    """GraphQL getPurchasedGameList, paged 100 at a time. Asks for every
    PlayStation platform, falling back to ps4/ps5 if Sony won't take the wider
    list — a rejected token must not cost the user their whole crawl."""
    try:
        return _fetch_purchased_pages(token, account_id, _PURCHASED_PLATFORMS)
    except Exception as e:
        _logger.warning(
            "PSN purchased fetch failed for platforms %s (%s) — retrying with %s",
            _PURCHASED_PLATFORMS,
            e,
            _PURCHASED_PLATFORMS_FALLBACK,
        )
        return _fetch_purchased_pages(token, account_id, _PURCHASED_PLATFORMS_FALLBACK)


def _fetch_trophy_titles(token: str, account_id: str) -> tuple[list[dict], int | None]:
    """Trophy titles, paged via limit/offset. Returns (titles, api-reported
    total or None). The prototype fetched a single unpaged call (100 rows);
    whether the API serves more here is exactly what the report will show."""
    out: list[dict] = []
    offset = 0
    total: int | None = None
    for _ in range(_MAX_PAGES):
        data = _bearer_get(
            token,
            _TROPHY_TITLES_URL.format(account_id=account_id),
            params={"limit": 100, "offset": offset},
        )
        titles = data.get("trophyTitles") or []
        if data.get("totalItemCount") is not None:
            total = data["totalItemCount"]
        out.extend(titles)
        if not titles or (total is not None and len(out) >= total):
            break
        offset += len(titles)
        time.sleep(_PAGE_SLEEP_S)
    return out, total


def _fetch_played(token: str, account_id: str) -> tuple[list[dict], int | None]:
    """Played-games list, paged via nextOffset. The prototype stopped at the
    default first page (10 of an API-reported 147)."""
    out: list[dict] = []
    offset: int | None = 0
    total: int | None = None
    for _ in range(_MAX_PAGES):
        data = _bearer_get(
            token,
            _PLAYED_URL.format(account_id=account_id),
            params={"limit": 200, "offset": offset},
        )
        titles = data.get("titles") or []
        if data.get("totalItemCount") is not None:
            total = data["totalItemCount"]
        out.extend(titles)
        offset = data.get("nextOffset")
        if not titles or offset is None or (total is not None and len(out) >= total):
            break
        time.sleep(_PAGE_SLEEP_S)
    return out, total


def _fetch_title_sets(token: str, account_id: str, title_ids: list[str]) -> dict[str, str]:
    """{title ID: its trophy set's NPWR id}, Sony's own answer (#242). An ID
    with no set is absent.

    Best effort: this only adds a link, so it never fails the sync. One ID
    Sony doesn't know refuses its whole batch, so a refused batch is asked
    again one at a time; being signed out or rate-limited ends it."""
    out: dict[str, str] = {}
    batches = [title_ids[i : i + _TITLE_SETS_BATCH] for i in range(0, len(title_ids), _TITLE_SETS_BATCH)]
    while batches:
        batch = batches.pop(0)
        try:
            data = _bearer_get(token, _TITLE_SETS_URL.format(account_id=account_id), params={"npTitleIds": ",".join(batch)})
        except httpx.HTTPStatusError as e:
            status = e.response.status_code
            if status in (401, 403, 429):
                _logger.warning("PSN title-to-trophy-set lookup stopped: HTTP %s", status)
                break
            if len(batch) > 1:
                batches = [[tid] for tid in batch] + batches
            time.sleep(_PAGE_SLEEP_S)
            continue
        except (httpx.HTTPError, ValueError) as e:
            _logger.warning("PSN title-to-trophy-set lookup stopped: %s", type(e).__name__)
            break
        for t in data.get("titles") or []:
            npwr = next((s["npCommunicationId"] for s in t.get("trophyTitles") or [] if s.get("npCommunicationId")), None)
            if t.get("npTitleId") and npwr:
                out[t["npTitleId"]] = npwr
        time.sleep(_PAGE_SLEEP_S)
    return out


# ─── Merge (port of the prototype's mergeLibrary + helpers) ────────────────

_ROMAN = [
    ("XX", "20"),
    ("XIX", "19"),
    ("XVIII", "18"),
    ("XVII", "17"),
    ("XVI", "16"),
    ("XV", "15"),
    ("XIV", "14"),
    ("XIII", "13"),
    ("XII", "12"),
    ("XI", "11"),
    ("X", "10"),
    ("IX", "9"),
    ("VIII", "8"),
    ("VII", "7"),
    ("VI", "6"),
    ("V", "5"),
    ("IV", "4"),
    ("III", "3"),
    ("II", "2"),
    ("I", "1"),
]

# "online test" is Sony's own phrasing for a beta — "Everybody's Golf Closed
# Online Test ver." says nothing our beta/demo words match. Anchored to the
# pair so a real title containing "test" (Test Drive Unlimited) is untouched.
_NON_GAME_NAME_RE = re.compile(
    r"\b(demo|beta|trial version|trial edition|art of|soundtrack|digital comic"
    r"|(?:closed|open|network|online)\s+test|test\s+ver)\b",
    re.IGNORECASE,
)
# DEMO is anchored to the end of the id; BETA matches anywhere (Sony buries it
# mid-string, e.g. entitlementId "UP0002-CUSA30374_00-RENEGDBETAPS4000" for the
# Diablo IV beta). Matches the prototype's two separate checks — an earlier
# port wrongly anchored BETA too, letting betas through.
# BONUSSET is Sony's marker for a pre-order extra sold under the game's own
# titleId — "ELDEN RING Adventure Guide" is EREPBONUSSET0000, a digital guide
# that imported as if it were the game.
_NON_GAME_ID_RE = re.compile(r"DEMO\d*$|BETA|COMICBOOK|BONUSSET", re.IGNORECASE)


def _normalized_name(name: str | None) -> str:
    """Merge key: the shared match-folding, spaceless.

    Spaceless because platforms disagree about word breaks ("SOULCALIBUR" vs
    "Soul Calibur") and that difference is never meaningful. The folding itself
    lives in titles.normalize_for_match so the spreadsheet importer and this
    path can't drift (#180).
    """
    return titles.normalize_for_match(name).replace(" ", "")


# Sony appends this to old trophy-set names (e.g. "God of War II Trophies",
# "TEKKEN 6 Trophy Set"). For games you own, the purchased name wins the merge
# so it's hidden — but trophy-only PS3/Vita history shows it. Strip it so the
# game reads as its real title.
# Matches a trailing trophy-set tag: bare ' Trophy'/' Trophies', or
# ' Trophy Set/Pack/Collection/List', with optional trailing punctuation
# ('STREET FIGHTER IV Trophy pack.').
#
# The surrounding whitespace and punctuation are trimmed in Python rather than
# matched here. `\s+(?:…)[.!]?\s*$` is quadratic on a long run of spaces --
# every space is another position the engine can start `\s+` from, and each
# attempt rescans to the end before failing (CodeQL py/polynomial-redos, high).
# These names come off Sony's feeds, so the input is not ours to trust.
#
# A single `\s` is enough because the caller strips: "Name   Trophies" leaves
# "Name  ", which .strip() finishes off.
_TROPHY_SUFFIX_RE = re.compile(r"\s(?:trophies|trophy(?:\s(?:set|pack|collection|list))?)$", re.IGNORECASE)


def _strip_trophy_suffix(name: str | None) -> str:
    cleaned = (name or "").strip()
    # The trailing punctuation goes ONLY when a trophy-set tag sits behind
    # it ("STREET FIGHTER IV Trophy pack."). Trimming it first, from every
    # name, took the "!" off "Destroy All Humans!" -- and every search and
    # art lookup downstream then ran on a name that is not the game's.
    bare = cleaned.rstrip(".!").rstrip()
    if _TROPHY_SUFFIX_RE.search(bare):
        return _TROPHY_SUFFIX_RE.sub("", bare).strip()
    return cleaned


def _display_name(name: str | None) -> str:
    if not name:
        return ""
    cleaned = re.sub(r"\(TM\)|™|®", "", str(name), flags=re.IGNORECASE)
    return _strip_trophy_suffix(cleaned)


def _item_name(item: dict) -> str:
    return item.get("name") or item.get("trophyTitleName") or item.get("titleName") or item.get("localizedName") or ""


# Streaming and media apps entitled through the STORE. is_game_category catches
# these in the played feed via its category ("ps5_web_based_media_app"), but the
# purchased feed carries no category at all — Amazon Prime Video and Bloodborne
# are byte-for-byte the same shape there: GameLibraryTitle, isDownloadable true,
# conceptId null. Sony gives nothing to tell them apart, so the list is explicit.
#
# Matched on the WHOLE normalized title, never a substring: "Netflix" as a
# substring is harmless, but the same shortcut on other entries eats "Zen
# Pinball 2" (pi-NBA-ll) and "Shadow Complex" (com-PLEX). Whole-title matching
# also keeps "NBA Playgrounds", a real game.
_MEDIA_APP_TITLES = frozenset(
    titles.normalize_for_match(n).replace(" ", "")
    for n in (
        "Amazon Prime Video",
        "Netflix",
        "HBO GO",
        "HBO Max",
        "Max",
        "Hulu",
        "Twitch",
        "YouTube",
        "Spotify",
        "Crunchyroll",
        "Funimation",
        "Disney+",
        "Peacock",
        "Plex",
        "Vudu",
        "PlayStation Vue",
        "PlayStation Video",
        "SONY PICTURES CORE",
        "Apple TV",
        "Tidal",
        "Pandora",
        "TuneIn",
        "WWE Network",
        "Redbox",
        "Media Player",
        # Sony's own utilities. Bought/entitled like games and indistinguishable
        # in the purchased feed — Share Factory Studio even carries a release
        # date and publisher — but there is nothing to complete.
        "Share Factory Studio",
        "SHAREfactory",
        "PlayStation App",
        "Remote Play",
        "PS Remote Play",
        "Media Gallery",
        "Web Browser",
        "Internet Browser",
    )
)


def is_media_app(item: dict) -> bool:
    """A streaming app dressed as a purchase — flagged for review, not dropped.

    Whole-title match, compared SPACELESS as the normalizer's docstring
    recommends: "PlayStation™Vue" loses its glyph and becomes one word, so a
    spaced comparison misses it.
    """
    return titles.normalize_for_match(_item_name(item)).replace(" ", "") in _MEDIA_APP_TITLES


def is_non_game(item: dict) -> bool:
    """Demo/beta/trial/soundtrack filter — name patterns plus DEMO/BETA
    suffixes on product/entitlement ids. Port of the prototype's isNonGame.

    Media apps are NOT dropped here. A demo is never a completion, so silently
    filtering it is safe; "do you want Netflix in your library" is a preference
    and not ours to decide. They go to review instead — see is_media_app.
    """
    if _NON_GAME_NAME_RE.search(_item_name(item)):
        return True
    for key in ("productId", "entitlementId"):
        if _NON_GAME_ID_RE.search(item.get(key) or ""):
            return True
    return False


def is_game_category(item: dict) -> bool:
    """Played-list category filter the prototype lacked: keep *_game
    categories, drop media/web apps (e.g. 'ps5_web_based_media_app'). Items
    without a category (purchased/trophy datasets) pass."""
    category = item.get("category")
    if category is None:
        return True
    return "game" in str(category).lower() and "media" not in str(category).lower()


# Every PlayStation platform, not just the two the merge used to know about.
# "ps4" is checked before "ps3" only so ordering never matters for substring
# collisions; each token is matched independently.
_PLATFORM_TOKENS = (
    ("ps5", "ps5"),
    ("ps4", "ps4"),
    ("ps3", "ps3"),
    ("psvita", "psvita"),
    ("vita", "psvita"),
    ("psp", "psp"),
    # PSN's PC integration: its own platform, never a PlayStation console.
    ("pspc", "pspc"),
)
_PLATFORM_WORDS = dict(_PLATFORM_TOKENS)


def _platforms_of(item: dict) -> set[str]:
    """Every platform an item names.

    A SET because a trophy set legitimately covers several ("PS3,PSVITA,PS4")
    and collapsing that to one value threw away the only thing that makes a
    cross-buy title distinguishable from a false match.

    Matched word by word, not by substring. A substring test read "PSPC" as
    PSP -- "PS5,PSPC" was {ps5, psp} and a PC play (pspc_game) was {psp} --
    so a PSP row could merge into a PC set. PSPC is its own platform: a PC
    play still overlaps a PS5,PSPC set, and still does not overlap a
    console-only one (the 2015 PS4 Until Dawn is not the Steam remake).
    """
    p = item.get("platform") or item.get("trophyTitlePlatform") or item.get("category")
    if not p:
        return set()
    words = re.split(r"[^a-z0-9]+", str(p).lower())
    return {_PLATFORM_WORDS[w] for w in words if w in _PLATFORM_WORDS}


def _platforms_compatible(a: dict, b: dict) -> bool:
    """Can these two rows be the same release?

    Requires the platform sets to OVERLAP. The old version recognised only PS4
    and PS5, so PS3 and Vita returned None and "no opinion" was read as
    compatible — which merged a PS4 purchase into a PS3 trophy set by name
    alone. In the real library that mislabelled every one of 11 PS3/Vita
    entries, overwrote titles ("Gravity Rush Remastered" became "GRAVITY RUSH"),
    and suppressed the cross-play question on games that genuinely have it:
    Sound Shapes' PS3 set merged into its PS4 purchase, so the row looked
    single-platform and nothing ever asked.

    Unknown on either side still means "no opinion" — a played row with no
    category must not be blocked from merging.
    """
    pa, pb = _platforms_of(a), _platforms_of(b)
    if not pa or not pb:
        return True
    return bool(pa & pb)


def _find_by_any_id(values: list[dict], ids: list) -> dict | None:
    for id_ in ids:
        if not id_:
            continue
        for v in values:
            if v.get("titleId") == id_ or v.get("npCommunicationId") == id_ or v.get("productId") == id_:
                return v
    return None


def demo_title_ids(purchased: list[dict]) -> set[str]:
    """Store ids that belong only to a purchase the non-game filter drops.

    The played feed reports a demo's play time under the franchise's name --
    "Devil May Cry 5 Series", not "Devil May Cry 5 Demo" -- so the name
    filter never sees it, and it queued as a played-only game. Its store id
    is the demo's (CUSA13451_00 is both). An id a kept purchase also carries
    is not a demo's: a trial that unlocks into the full game shares one.
    """
    ids = ("titleId", "productId")
    kept = {v for p in purchased if not is_non_game(p) for k in ids if (v := p.get(k))}
    return {v for p in purchased if is_non_game(p) for k in ids if (v := p.get(k))} - kept


def merge_library(purchased: list[dict], titles: list[dict], played: list[dict]) -> dict:
    """Three-stage merge, port of the prototype's mergeLibrary: purchased is
    the foundation, trophy titles merge in by id then name+platform, played
    merges in the same way. Returns {"merged": [...], "filtered": {...counts}}.
    Each merged item keeps every id, the trophy block, the play block,
    membership, and image URLs (URLs are reference-only — art comes from SGDB
    by design; PSN native art is deliberately never written to GameArtwork)."""
    # Keyed by the record's id, falling back to its name; None only for a
    # record with neither, which Sony does not send.
    lib: dict[str | None, dict] = {}

    pre = {"purchased": len(purchased), "titles": len(titles), "played": len(played)}
    demo_ids = demo_title_ids(purchased)
    purchased = [p for p in purchased if not is_non_game(p)]
    titles = [t for t in titles if not is_non_game(t)]
    played_games = [p for p in played if is_game_category(p)]
    media_apps_filtered = len(played) - len(played_games)
    played = [p for p in played_games if not is_non_game(p) and p.get("titleId") not in demo_ids]
    filtered = {
        "non_game_purchased": pre["purchased"] - len(purchased),
        "non_game_titles": pre["titles"] - len(titles),
        "media_apps_played": media_apps_filtered,
        "non_game_played": len(played_games) - len(played),
    }

    def values() -> list[dict]:
        return list(lib.values())

    for p in purchased:
        key = p.get("titleId") or p.get("npCommunicationId") or p.get("productId") or p.get("name")
        lib[key] = {
            **p,
            "sources": ["purchased"],
            "normalizedName": _normalized_name(p.get("name")),
            "displayName": _display_name(p.get("name")),
            "platform": (p.get("platform") or "").upper() or None,
        }

    current = values()
    for t in titles:
        existing = _find_by_any_id(current, [t.get("npCommunicationId"), t.get("titleId"), t.get("productId")])
        # How the trophy set reached its purchased row matters downstream. An id
        # join is proof they're the same product; a name join is a guess, and a
        # wrong one whenever a game has several sets — Crimsonland's PS4
        # purchase and its 56m of ps4_game play both landed on the 90% set,
        # which is the Vita one, because names were all there was to match on.
        # Anything reasoning about platform has to know which kind it got.
        join = "id" if existing is not None else None
        if existing is None:
            t_norm = _normalized_name(_item_name(t))
            existing = next(
                (v for v in current if v.get("normalizedName") and v["normalizedName"] == t_norm and _platforms_compatible(v, t)),
                None,
            )
            if existing is not None:
                join = "name"
        # Never fold two trophy sets into one item. A second npCommunicationId
        # is a genuinely separate record — a different platform's progress, or
        # an outright different game sharing a name (Demon's Souls PS3 vs the
        # PS5 remake). Both used to match the same purchased row by name, and
        # the second silently overwrote the first, losing its progress (#163).
        key = (
            (existing or {}).get("titleId")
            or (existing or {}).get("npCommunicationId")
            or t.get("npCommunicationId")
            or t.get("titleId")
            or _item_name(t)
        )
        # The slot this would land in may already hold a DIFFERENT trophy set —
        # `current` is snapshotted before the loop, so two sets for one game both
        # match the same purchased row by name and resolve to the same key. The
        # second used to overwrite the first, silently losing its progress
        # (Crimsonland's 90% set) and merging genuinely different games
        # (Demon's Souls PS3 vs the PS5 remake). Give it its own slot instead.
        occupant = lib.get(key)
        if (
            occupant
            and occupant.get("npCommunicationId")
            and t.get("npCommunicationId")
            and occupant["npCommunicationId"] != t["npCommunicationId"]
        ):
            existing = None
            join = None
            key = t["npCommunicationId"]
        merged = {
            **(existing or {}),
            "titleId": (existing or {}).get("titleId") or t.get("titleId"),
            "npCommunicationId": (existing or {}).get("npCommunicationId") or t.get("npCommunicationId"),
            "productId": (existing or {}).get("productId") or t.get("productId"),
            "name": t.get("trophyTitleName") or (existing or {}).get("name") or _item_name(t),
            "trophies": t.get("definedTrophies") or (existing or {}).get("trophies"),
            "earnedTrophies": t.get("earnedTrophies") or (existing or {}).get("earnedTrophies"),
            "trophyProgress": t.get("progress", (existing or {}).get("trophyProgress")),
            "trophyLastUpdated": t.get("lastUpdatedDateTime") or (existing or {}).get("trophyLastUpdated"),
            "trophyIconUrl": t.get("trophyTitleIconUrl") or (existing or {}).get("trophyIconUrl"),
            # The per-set endpoints need these: "trophy" (PS3/PS4/Vita) vs
            # "trophy2" (PS5) picks the API, and the set version says whether
            # the definitions on file are still the ones Sony serves (#136).
            "npServiceName": t.get("npServiceName") or (existing or {}).get("npServiceName"),
            "trophySetVersion": t.get("trophySetVersion") or (existing or {}).get("trophySetVersion"),
            "sources": sorted(set((existing or {}).get("sources", []) + ["titles"])),
            "platform": ((t.get("trophyTitlePlatform") or (existing or {}).get("platform") or "").upper() or None),
            "trophyJoin": join,
        }
        merged["normalizedName"] = _normalized_name(merged.get("name"))
        merged["displayName"] = _display_name(merged.get("name"))
        lib[key] = merged

    current = values()
    for p in played:
        ids = [p.get("titleId"), p.get("npCommunicationId"), p.get("productId")]
        existing = _find_by_any_id(current, ids)
        if existing is None and (p.get("concept") or {}).get("titleIds"):
            # concept.titleIds is the whole FAMILY — every region, edition and
            # bonus SKU Sony ever shipped under this concept (37 of them for
            # ELDEN RING). So it matches things that are emphatically not the
            # game: the "ELDEN RING Adventure Guide" pre-order bonus carries
            # titleId CUSA30022_00, which is in that list, and founded a
            # purchased record under it. The 140-hour PS5 play record then
            # merged INTO the guide, so the library showed the bonus item's
            # name and the real game survived only as an orphaned trophy row.
            #
            # Platform overlap is the guard, and the name-match fallback below
            # has always required it — the concept branch simply skipped it.
            # PS5 activity cannot be the PS4 guide, and a genuine cross-gen
            # pair shares the platform its play record names.
            compatible = [v for v in current if _platforms_compatible(v, p)]
            existing = _find_by_any_id(compatible, p["concept"]["titleIds"])
        if existing is None:
            p_norm = _normalized_name(_item_name(p))
            existing = next(
                (v for v in current if v.get("normalizedName") and v["normalizedName"] == p_norm and _platforms_compatible(v, p)),
                None,
            )
        key = (existing or {}).get("titleId") or (existing or {}).get("npCommunicationId") or p.get("titleId") or _item_name(p)
        merged = {
            **(existing or {}),
            "titleId": (existing or {}).get("titleId") or p.get("titleId"),
            "npCommunicationId": (existing or {}).get("npCommunicationId") or p.get("npCommunicationId"),
            "productId": (existing or {}).get("productId") or p.get("productId"),
            # The played feed is the LEAST authoritative name: Sony reports
            # activity under a concept/collection name, so both Uncharted 4 and
            # The Lost Legacy come back as "UNCHARTED: Legacy of Thieves
            # Collection" even though their trophy sets and store entries name
            # them correctly. Only fall back to it when nothing better exists
            # (played-only rows, where it's all we have).
            "name": (existing or {}).get("name") or p.get("name") or p.get("localizedName"),
            "playCount": p.get("playCount", (existing or {}).get("playCount", 0)),
            "firstPlayed": p.get("firstPlayedDateTime") or (existing or {}).get("firstPlayed"),
            "lastPlayed": p.get("lastPlayedDateTime") or (existing or {}).get("lastPlayed"),
            "playDuration": p.get("playDuration") or (existing or {}).get("playDuration"),
            "category": p.get("category") or (existing or {}).get("category"),
            # The concept id is the ONLY route to a store page for a row with
            # no purchase — trophy-only generations, and anything that left
            # the purchased feed when PS+ lapsed. Dropping it here made the
            # concept fallback dead code: "Batman" had a concept naming it
            # properly and never reached it, so the lookup fell back to the
            # bare word and proposed "Batman: The Enemy Within" (#180).
            #
            # Just the id. concept.titleIds is the whole SKU family (37 for
            # ELDEN RING) and nothing downstream reads it off the row.
            "conceptId": (p.get("concept") or {}).get("id") or (existing or {}).get("conceptId"),
            "sources": sorted(set((existing or {}).get("sources", []) + ["played"])),
            "platform": ((p.get("platform") or (existing or {}).get("platform") or "").upper() or None),
        }
        # Keep the full set of play categories, not just the last one merged. A
        # game can have several play records (e.g. ps5_native_game + pspc_game);
        # the single `category` field can't tell "played natively on PS5 and
        # briefly on PC" from "only ever played on PC" — is_pc_copy needs all of
        # them to skip Steam duplicates without dropping real PlayStation entries.
        # Read the live lib[key] (not the pre-loop `existing`) so categories from
        # an earlier play record for the same game aren't lost.
        _cats = list((lib.get(key) or existing or {}).get("playCategories") or [])
        if p.get("category"):
            _cats.append(p["category"])
        merged["playCategories"] = sorted(set(_cats))
        # Minutes per play category. The merged playDuration is a single total,
        # but disambiguating a cross-play trophy set needs to know WHERE the
        # time went — 73h on PS5 vs a 14min PS4 cross-gen touch is the whole
        # signal (#163).
        _by_cat = dict((lib.get(key) or existing or {}).get("playByCategory") or {})
        if p.get("category"):
            _by_cat[p["category"]] = _by_cat.get(p["category"], 0) + (duration_to_minutes(p.get("playDuration")) or 0)
        merged["playByCategory"] = _by_cat
        merged["normalizedName"] = _normalized_name(merged.get("name"))
        merged["displayName"] = _display_name(merged.get("name"))
        lib[key] = merged

    return {"merged": list(lib.values()), "filtered": filtered}


# ─── Snapshot + report (no library writes) ─────────────────────────────────


# Path of the crawl dump. Write-only: nothing in the app reads it back — see
# _write_debug_dump. Kept so open PSN questions can be answered offline from
# the raw feeds (#181 was settled entirely from one of these files).
def snapshot_path(user_id: int) -> str:
    return os.path.join(DATA_DIR, f"psn_snapshot_user{user_id}.json")


def external_id_for(item: dict) -> str | None:
    """The id that will become GameRelease.external_id at import time —
    titleId first (joins purchased/played), npCommunicationId for trophy-only
    history, productId as last resort."""
    return item.get("titleId") or item.get("npCommunicationId") or item.get("productId") or None


def _titles_missing_a_set(merged: list[dict], played: list[dict]) -> list[str]:
    """Title IDs worth asking Sony about: launched, and joined to no set."""
    launched = {p.get("titleId") for p in played}
    return sorted({m["titleId"] for m in merged if m.get("titleId") in launched and m.get("titleId") and not m.get("npCommunicationId")})


def link_shared_sets(merged: list[dict], title_sets: dict[str, str], trophy_titles: list[dict]) -> int:
    """Give each launched copy the trophy set Sony says it uses, when the
    merge couldn't (#242). Returns how many were linked.

    The merge joins sets to purchases by name, and a re-release on the
    original's list has a different one: Dragon's Crown Pro earns on "Dragon's
    Crown". The link goes under PC_SET_KEY, NOT the item's own
    npCommunicationId -- that field is identity (grouping, folding a second
    title ID into a decided row), and Pro is its own game with its own entry.
    It only SHOWS the original's trophies."""
    by_npwr = {t["npCommunicationId"]: t for t in trophy_titles if t.get("npCommunicationId")}
    linked = 0
    for item in merged:
        title = by_npwr.get(title_sets.get(item.get("titleId") or "") or "")
        if title is None or item.get("npCommunicationId"):
            continue
        item[PC_SET_KEY] = _set_item(title)
        linked += 1
    return linked


def _build_report(db: Session, merged: list[dict], filtered: dict, totals: dict, purchased: list[dict] | None = None) -> dict:
    membership = Counter((m.get("membership") or "NONE") for m in merged if "purchased" in m.get("sources", []))
    # Which platforms the purchased feed actually returned. We now ask for the
    # old consoles too (#181) — this is how you see whether Sony honours it.
    purchased_platforms = Counter((p.get("platform") or "unknown") for p in (purchased or []))
    platforms = Counter((m.get("platform") or "unknown") for m in merged)
    platform_resolution = {}
    for name in platforms:
        if name == "unknown":
            platform_resolution[name] = None
            continue
        # Multi-platform trophy strings ("PS5,PSPC") resolve on their first segment.
        platform_resolution[name] = models.resolve_platform_id(db, name.split(",")[0])
    unresolvable = [name for name, pid in platform_resolution.items() if pid is None]

    existing_ids = {ext_id for (ext_id,) in db.query(models.GameRelease.external_id).filter(models.GameRelease.source == "psn").all()}
    ids = [external_id_for(m) for m in merged]
    already_imported = sum(1 for i in ids if i and i in existing_ids)

    return {
        "totals": totals,
        "merged_total": len(merged),
        "filtered": filtered,
        "membership": dict(membership),
        "purchased_platforms": dict(purchased_platforms),
        "platforms": dict(platforms),
        "unresolvable_platforms": unresolvable,
        "no_external_id": sum(1 for i in ids if not i),
        "already_imported": already_imported,
        "new": len(merged) - already_imported,
        "sample": [
            {"name": m.get("displayName") or m.get("name"), "platform": m.get("platform"), "sources": m.get("sources")} for m in merged[:12]
        ],
    }


def has_synced(db: Session, user_id: int) -> bool:
    """Whether a PSN sync has ever run for this user.

    Drives empty-state copy ("run a sync first" vs "nothing left to review").
    Reads the library and the review queue rather than the debug dump on disk,
    so a restored database never disagrees with what the app shows.
    """
    if db.query(models.PsnReviewCandidate).filter(models.PsnReviewCandidate.user_id == user_id).first():
        return True
    return (
        db.query(models.UserLibraryEntry.id)
        .join(models.GameRelease, models.UserLibraryEntry.release_id == models.GameRelease.id)
        .filter(models.UserLibraryEntry.user_id == user_id, models.GameRelease.source == "psn")
        .first()
        is not None
    )


def crawl(db: Session, user: models.User) -> tuple[list[dict], dict, dict]:
    """Full PSN crawl → (merged items, report, raw feeds). Writes nothing.

    Was `fetch_snapshot`, which also owned persistence. Splitting the two is
    what lets the sync hold the crawl in memory and put it straight into the
    library, instead of round-tripping through a file (#157).
    """
    token, account_id = _sign_in(db, user)

    purchased = _fetch_purchased(token, account_id)
    titles, titles_total = _fetch_trophy_titles(token, account_id)
    played, played_total = _fetch_played(token, account_id)

    result = merge_library(purchased, titles, played)
    title_sets = _fetch_title_sets(token, account_id, _titles_missing_a_set(result["merged"], played))
    link_shared_sets(result["merged"], title_sets, titles)
    totals = {
        "purchased_fetched": len(purchased),
        "trophy_fetched": len(titles),
        "trophy_reported": titles_total,
        "played_fetched": len(played),
        "played_reported": played_total,
    }
    report = _build_report(db, result["merged"], result["filtered"], totals, purchased)
    raw = {"purchased": purchased, "trophy_titles": titles, "played": played, "title_sets": title_sets}
    return result["merged"], report, raw


def _write_debug_dump(user_id: int, report: dict, merged: list[dict], raw: dict) -> None:
    """Dump the crawl to disk for debugging. NOTHING in the app reads this.

    Kept because the raw feeds are how open PSN questions get answered offline
    (the PS3/Vita purchased-platform investigation in #181 was settled entirely
    from this file). Best-effort: a sync must never fail because a debug write
    did.
    """
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
        with open(snapshot_path(user_id), "w") as f:
            json.dump(
                {
                    "fetched_at": datetime.datetime.now(datetime.UTC).isoformat(),
                    "report": report,
                    "merged": merged,
                    "raw": raw,
                },
                f,
            )
    except OSError:
        _logger.warning("PSN debug dump failed for user %s", user_id, exc_info=True)


# ─── Import (PR 2 — inserts only, played-only rows via explicit review) ────

_DURATION_RE = re.compile(r"^PT(?:(\d+)H)?(?:(\d+)M)?(?:(\d+(?:\.\d+)?)S)?$")


def duration_to_minutes(duration: str | None) -> int | None:
    """ISO-8601 play duration ('PT30H23M7S') → whole minutes. None/unparseable → None."""
    if not duration:
        return None
    m = _DURATION_RE.match(duration.strip())
    if not m:
        return None
    hours, minutes, seconds = (float(x) if x else 0 for x in m.groups())
    return int(hours * 60 + minutes + seconds / 60)


def _parse_played_at(value: str | None) -> datetime.datetime | None:
    if not value:
        return None
    try:
        return datetime.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def is_played_only(item: dict) -> bool:
    """Activity-history rows with no purchased/trophy backing — the mixed bag
    of disc copies, demos, friend-pass sessions, and launch-and-quit noise.
    Never auto-imported; each goes through the per-row review on the PSN page."""
    return item.get("sources", []) == ["played"]


# Native PlayStation play categories read ps3_game / ps4_game / ps5_native_game;
# the PC one is pspc_game (PSN tracking a Steam/PC playthrough via its PC
# integration). ps[345] deliberately does NOT match "pspc".
_NATIVE_PS_CAT_RE = re.compile(r"ps[345]", re.IGNORECASE)


def is_pc_copy(item: dict) -> bool:
    """True when this is the PC copy of a game, surfacing through PSN's PC
    integration rather than anything you own on a PlayStation.

    The test is evidence, not Sony's platform string, because Sony is not
    consistent about it: Stellar Blade came back PSPC-only while the Until Dawn
    remake came back "PS5,PSPC" for the identical situation. Requiring the set
    to be PC-ONLY therefore missed the second one and minted a phantom PS5
    entry for a game only owned on Steam.

    So: the set mentions PSPC and there is no PlayStation-side evidence — no
    purchase, and no play time under a native console category. Trophies alone
    prove the game was played, never which platform it ran on, so they are
    deliberately not evidence here.

    The Steam library used to be REQUIRED as corroboration, which made the
    answer depend on whether Steam happened to be synced yet: MARVEL Tōkon
    (PS5,PSPC set, pspc_game play only, no purchase) minted a phantom PS5 entry
    purely because its Steam copy had not been imported. Steam adds confidence
    but nothing the absence of native play does not already establish — with no
    purchase and no console play there is no PlayStation copy to have an
    opinion about.

    Conflicting evidence still disqualifies: play under a native category, or
    any minutes on a console platform, means a PlayStation copy exists and this
    is not merely the PC one.
    """
    plats = {p.strip().upper() for p in str(item.get("platform") or "").split(",") if p.strip()}
    cats = list(item.get("playCategories") or [])
    if not cats and item.get("category"):
        cats = [item["category"]]
    if "PSPC" not in plats and not any("pspc" in str(c).lower() for c in cats):
        return False
    if "purchased" in (item.get("sources") or []):
        return False
    if any(_NATIVE_PS_CAT_RE.search(str(c)) for c in cats):
        return False
    # PSPC minutes are PC minutes — the very thing being skipped — so only
    # console platforms count as evidence of a PlayStation copy.
    return not any(minutes for platform, minutes in played_minutes_by_platform(item).items() if platform != "PSPC")


class _SteamTitles:
    """The user's Steam games by folded title: an exact index, and every
    (folded title, entry) pair for the containment fallback."""

    def __init__(self) -> None:
        self.exact: dict[str, models.UserLibraryEntry] = {}
        self.all: list[tuple[str, models.UserLibraryEntry]] = []


def _steam_entries_by_title(db: Session, user_id: int) -> _SteamTitles:
    """The user's Steam games, keyed by folded title. Built once per sync --
    the loop runs over ~1000 items and this side is ~10,000 rows, so the
    release and game load with the entry rather than one query each."""
    rows = (
        db.query(models.UserLibraryEntry)
        .join(models.GameRelease)
        .join(models.Game)
        .filter(
            models.UserLibraryEntry.user_id == user_id,
            models.GameRelease.source == "steam",
            models.Game.is_dlc == False,  # noqa: E712
        )
        .options(contains_eager(models.UserLibraryEntry.release).contains_eager(models.GameRelease.game))
        .all()
    )
    index = _SteamTitles()
    for entry in rows:
        for name in {entry.release.game.display_name, entry.release.game.title}:
            folded = titles.normalize_for_match(name)
            if folded:
                index.exact.setdefault(folded.replace(" ", ""), entry)
                index.all.append((folded, entry))
    return index


def _contained_steam_match(name: str, steam: _SteamTitles) -> models.UserLibraryEntry | None:
    """The one PLAYED Steam game whose title contains the set's, or is
    contained by it. Sony names the set "Ghost of Tsushima"; Steam sells
    "Ghost of Tsushima DIRECTOR'S CUT". titles_match's containment already
    refuses a sequel ("Spider-Man" never reaches "Spider-Man 2"). Played,
    because the trophies were earned playing the copy -- which also rules
    out the unplayed "Legends (Unlock)" listing beside it. More than one
    candidate is a guess, so it is none."""
    folded = titles.normalize_for_match(name)
    if not folded:
        return None
    first = folded.split()[0]
    hits = {
        e.id: e
        for other, e in steam.all
        if other.split()[0] == first and (e.playtime_minutes or 0) > 0 and titles.titles_match(folded, other) == "contained"
    }
    return next(iter(hits.values())) if len(hits) == 1 else None


def is_pc_set(item: dict) -> bool:
    """The set covers PSN's PC integration: its platform names PSPC. Such a
    set is earned on the Steam copy too, whether or not a PlayStation copy
    also exists (Spider-Man 2 is played on both)."""
    return "PSPC" in {p.strip().upper() for p in str(item.get("platform") or "").split(",")}


def attach_pc_trophy_set(db: Session, item: dict, steam_by_title: _SteamTitles) -> bool:
    """Link a PC-integrated trophy set to the Steam game it was earned on, so
    that game's entry shows it (achievements.owners). The unlocks themselves
    are recorded per account whether or not this finds anything.

    PC sets only. That gate is what keeps Until Dawn apart -- a 2015 PS4 game
    and a Steam remake with its own set -- because the PS4 set is not a PC
    set and never gets here. Exact title first; failing that, one played
    Steam game whose title contains the set's (Ghost of Tsushima vs its
    DIRECTOR'S CUT listing).

    No Steam copy yet: nothing is linked, and the next sync tries again.
    """
    if not is_pc_set(item):
        return False
    name = _item_name(item)
    key = titles.normalize_for_match(name).replace(" ", "")
    entry = steam_by_title.exact.get(key) if key else None
    if entry is None:
        entry = _contained_steam_match(name, steam_by_title)
    if entry is None:
        return False
    release = entry.release
    raw = dict(release.raw_data or {})
    raw[PC_SET_KEY] = item
    release.raw_data = raw
    return True


def played_only_suggestion(item: dict) -> tuple[str, str]:
    """(suggested_action, reason) for a played-only row. Pre-selects the
    review default; the user's click decides. Signals (validated against the
    user's real data 2026-07-18):
      service=other + game category → no digital entitlement behind the
        session → essentially the disc signature ⇒ import.
      service=ps_plus + tiny playtime → catalog launch-and-quit ⇒ skip.
      otherwise ($0 demo/friend-pass entitlements look identical to paid
        ones) → playtime decides the lean."""
    service = str(item.get("service") or "").lower()
    minutes = duration_to_minutes(item.get("playDuration")) or 0
    if service == "other":
        return "import", "no digital entitlement behind the session — likely disc copy"
    if service == "ps_plus":
        if minutes < 60:
            return "skip", f"PS Plus catalog launch, only {minutes}m played"
        return "import", f"PS Plus catalog, {minutes // 60}h{minutes % 60:02d}m played"
    if minutes < 15:
        return "skip", f"entitlement play of {minutes}m — demo or launch-and-quit"
    return "skip", f"$0-entitlement pattern (demo/friend-pass), {minutes // 60}h{minutes % 60:02d}m played"


# ─── Cross-play platform resolution (#163) ─────────────────────────────────
# A shared trophy set reports every platform it covers ("PS3,PSVITA"), and the
# trophies alone never say which one you actually played. Taking the first
# token — what the merge used to do — tagged Shinovi Versus as PS3, a game that
# never had a PS3 release.

# Consoles oldest first, then handhelds oldest first -- the order the review
# rows list platforms in, both the progress lines and the checkboxes. (User
# decision 2026-09-20; it was newest-first with the handhelds tacked on the
# end, which put a Vita set after the PS3 one for no reason anyone could
# name.) PSPC is deliberately absent: it's PSN's PC integration (a Steam
# copy), never a PlayStation platform. No PSP title has ever appeared; the
# entry is there so one would sort sensibly if it did.
_PS_PLATFORM_RANK = ["PS3", "PS4", "PS5", "PSP", "PSVITA"]
# By release date, oldest first -- for the places that reason about age
# ("the oldest platform a trophy set covers"), which the display order above
# no longer answers.
_PS_PLATFORM_AGE = ["PSP", "PS3", "PSVITA", "PS4", "PS5"]


def _age(platform: str) -> int:
    return _PS_PLATFORM_AGE.index(platform) if platform in _PS_PLATFORM_AGE else -1


# Played-feed categories -> platform token.
_CATEGORY_PLATFORM = {"ps5": "PS5", "ps4": "PS4", "ps3": "PS3", "pspc": "PSPC"}

# Below this, a play record reads as a cross-gen upgrade touch or a launch-and-
# quit rather than "this is the version I played" (Forbidden West: 73h on PS5
# vs 14min on PS4).
_SUBSTANTIAL_MINUTES = 60


# ─── Cross-buy reference data ──────────────────────────────────────────────

REFERENCE_DIR = os.path.normpath(os.path.join(os.path.dirname(__file__), "reference"))
_CROSS_BUY_PATH = os.path.join(REFERENCE_DIR, "psn_cross_buy.json")
_cross_buy_cache: dict | None = None


def _load_cross_buy() -> dict:
    """Known exceptions to the cross-buy assumption, indexed for lookup.

    Sony's feeds cannot express whether a shared trophy list came with a shared
    entitlement, nor whether a set spanning three platforms is really one list
    or three — so this is hand-maintained reference data. See the _README in the
    file. Cached per process; a missing or malformed file degrades to "nothing
    known", never to a failed sync.
    """
    global _cross_buy_cache
    if _cross_buy_cache is not None:
        return _cross_buy_cache
    index: dict = {"by_npcomm": {}, "by_title": []}
    try:
        with open(_CROSS_BUY_PATH) as f:
            raw = json.load(f)
    except (OSError, ValueError):
        _logger.warning("PSN cross-buy reference unreadable at %s — proceeding with no known exceptions", _CROSS_BUY_PATH)
        _cross_buy_cache = index
        return index
    # Bulk confirmations first, so an explicit `titles` entry (which can carry
    # cross_buy=false) overwrites rather than being overwritten.
    for title in (raw.get("cross_buy_confirmed") or {}).get("titles") or []:
        index["by_title"].append(
            (
                titles.normalize_for_match(title),
                {"title": title, "shared_trophies": None, "cross_buy": True, "notes": "", "restricts": False},
            )
        )
    for row in raw.get("titles") or []:
        entry = {
            "title": row.get("title", ""),
            "shared_trophies": row.get("shared_trophies"),
            "cross_buy": row.get("cross_buy"),
            "notes": row.get("notes", ""),
        }
        # ONLY cross_buy=false restricts. Ownership is the criterion for putting
        # a row in the library, and separate trophy lists don't make you own the
        # game less — Axiom Verge and Bastion have per-platform lists AND
        # cross-buy, so you own both copies and both belong. shared_trophies is
        # kept as information (it decides which entry the trophy data actually
        # describes, for #136) but must not suppress an entry.
        entry["restricts"] = entry["cross_buy"] is False
        for npcomm in row.get("npcomm") or []:
            index["by_npcomm"][npcomm] = entry
        # `aliases` exist because one product ships under several names across
        # regions and re-releases (The Sly Trilogy / The Sly Collection).
        for name in [entry["title"], *(row.get("aliases") or [])]:
            if name:
                index["by_title"].append((titles.normalize_for_match(name), entry))
    _cross_buy_cache = index
    return index


# Store SKU prefixes. Not a general platform oracle — Sony reuses CUSA on a
# handful of Vita/PS3 listings — but for a row we know was PURCHASED it names
# the SKU that was bought, which is the only per-platform entitlement evidence
# the feeds carry once a trophy set has overwritten the platform string.
_TITLEID_PLATFORM = {"CUSA": "PS4", "PPSA": "PS5", "PCSA": "PSVITA", "PCSB": "PSVITA", "PCSE": "PSVITA", "PCSF": "PSVITA", "PCSG": "PSVITA"}


def purchased_platform(item: dict) -> str | None:
    """Platform of the SKU actually bought, or None when nothing was purchased."""
    if "purchased" not in (item.get("sources") or []):
        return None
    tid = str(item.get("titleId") or "")
    return _TITLEID_PLATFORM.get(tid[:4].upper())


def cross_buy_exception(item: dict) -> dict | None:
    """The reference entry for this item, or None when nothing is known.

    npCommunicationId wins when present — it identifies a trophy set exactly.
    Title matching falls back to the shared normalizer, so ™, casing, subtitles
    and edition suffixes don't have to be reproduced in the file.
    """
    index = _load_cross_buy()
    hit = index["by_npcomm"].get(item.get("npCommunicationId"))
    if hit:
        return hit
    name = item.get("displayName") or item.get("name")
    if not name:
        return None
    key = titles.normalize_for_match(name)
    # Exact beats fuzzy, and an explicit entry beats a bulk confirmation — a
    # curated cross_buy=false must never lose to the confirmed-cross-buy list.
    best = None
    for ref_key, entry in index["by_title"]:
        tier = titles.titles_match(key, ref_key)
        if not tier:
            continue
        if entry["notes"] or entry["cross_buy"] is False:
            return entry
        if best is None or tier == "exact":
            best = entry
    return best


def platform_candidates(item: dict) -> list[str]:
    """PlayStation platforms a trophy set covers, in display order
    (_PS_PLATFORM_RANK). PSPC dropped — that's a PC copy, handled separately
    by the Steam-duplicate skip."""
    raw = str(item.get("platform") or "")
    toks = {t.strip().upper() for t in raw.split(",") if t.strip()}
    toks.discard("PSPC")
    ranked = [p for p in _PS_PLATFORM_RANK if p in toks]
    return ranked + sorted(toks - set(ranked))


def _platform_of_category(category: str | None) -> str | None:
    c = str(category or "").lower()
    for prefix, platform in _CATEGORY_PLATFORM.items():
        if c.startswith(prefix):
            return platform
    return None


def played_platforms(item: dict) -> list[str]:
    """Every platform a played-feed item was played on, oldest console first.

    From all of its play categories, not the single `category` field, which only
    keeps the last record merged: a game played on PS4 and again on PS5 is on
    both, so a PS5 filter must find it (#227)."""
    found = {p for c in (item.get("playCategories") or [item.get("category")]) if (p := _platform_of_category(c))}
    ranked = [p for p in _PS_PLATFORM_RANK if p in found]
    return ranked + sorted(found - set(ranked))


def played_minutes_by_platform(item: dict) -> dict[str, int]:
    """Minutes played per platform, derived from the play records' categories."""
    out: dict[str, int] = {}
    for category, minutes in (item.get("playByCategory") or {}).items():
        platform = _platform_of_category(category)
        if platform:
            out[platform] = out.get(platform, 0) + (minutes or 0)
    return out


def review_verdict(cand, item: dict) -> dict:
    """What the sync WOULD have done — reported, not acted on (#180).

    Two independent questions, and a row is routinely certain about one and not
    the other: ELDEN RING is settled on both, while HITMAN 2 Expansion has
    exactly one platform and no IGDB identity at all. So "would auto-import"
    requires BOTH, and when it does not hold the badge names the half that is
    missing rather than saying a useless "not sure".

    Identity counts as settled only when IGDB returned an id AND had no rename
    to propose — a pending rename is a judgement call by definition, and a
    wrong id attaches wrong metadata quietly.

    NOTHING acts on this yet. It exists so the verdict can be watched being
    right across a real library before a single row is allowed to import on its
    own; flipping that on later is one branch on `auto`.
    """
    # Settled means the IMPORT would not have had to ask, which is candidate
    # COUNT — not resolve_platform_choice's confidence. Those disagree: a
    # cross-buy set with play time on one console reports a confident platform
    # while still being queued, because the question "which do you own" is not
    # answered by "where you played". Reporting that row as platform-settled
    # would promise automation the import would never actually perform.
    platform_ok = len(platform_candidates(item)) <= 1
    identity_ok = bool(cand.proposed_igdb_id) and not cand.proposed_title
    if platform_ok and identity_ok:
        return {"auto": True, "holdout": None, "label": "Would auto-import"}
    holdouts = []
    if not platform_ok:
        holdouts.append("platform")
    if not identity_ok:
        # A row IGDB has already identified is not an identity question — the
        # game is known and a better name is waiting for approval. Calling that
        # "identity" made rows reporting a perfectly good match read as if
        # nothing had been found.
        holdouts.append("name" if cand.proposed_igdb_id else "identity")
    holdout = " and ".join(holdouts)
    return {"auto": False, "holdout": holdout, "label": f"Needs you: {holdout}"}


def resolve_platform_choice(item: dict) -> tuple[str | None, str, bool]:
    """(platform, reason, confident) for a merged item.

    Confident results are applied on import; anything else is a *suggestion*
    the user confirms in the review list, because guessing wrong here creates a
    library entry on a console you never owned.
    """
    candidates = platform_candidates(item)
    if not candidates:
        return None, "No PlayStation platform reported", False
    if len(candidates) == 1:
        return candidates[0], "Only one platform on this trophy set", True

    played = {p: m for p, m in played_minutes_by_platform(item).items() if p in candidates}
    substantial = {p: m for p, m in played.items() if m >= _SUBSTANTIAL_MINUTES}

    if len(substantial) == 1:
        platform, minutes = next(iter(substantial.items()))
        return platform, f"Played {minutes // 60}h on {platform}", True
    if len(substantial) > 1:
        platform = max(substantial, key=lambda p: (substantial[p], _age(p)))
        others = ", ".join(f"{p} {substantial[p] // 60}h" for p in substantial if p != platform)
        return platform, f"Most played on {platform} ({substantial[platform] // 60}h vs {others})", False
    if played:
        # Only trivial playtime — enough to say WHERE, not enough to be sure.
        platform = max(played, key=lambda p: played[p])
        return platform, f"Only {played[platform]}m played, on {platform}", False

    # Trophy-only. The modern purchased feed doesn't cover PS3/Vita-era
    # purchases, so a set spanning that era with no purchase record is almost
    # certainly the handheld/older copy — but it's a guess either way.
    # Handheld first, then oldest console: the PS3/Vita cross-buy era is
    # where trophy-only sets come from, and the handheld copy is the better
    # guess. Was the last entry of the display list, which happened to be
    # the Vita; the display order no longer encodes that.
    guess = min(candidates, key=lambda p: (p not in ("PSVITA", "PSP"), _age(p)))
    return guess, f"No play history — trophy set covers {', '.join(candidates)}", False


def platform_for_item(db: Session, item: dict) -> int | None:
    """Merged item → platform row id.

    Cross-play trophy sets ("PS3,PSVITA") are resolved by play history rather
    than by taking the first token, which used to mislabel games (#163). An
    explicit user decision from the review list always wins.
    """
    chosen = item.get("platformDecision")
    if not chosen:
        candidates = platform_candidates(item)
        if candidates:
            chosen = resolve_platform_choice(item)[0]
    if not chosen:
        # Played-only rows carry no trophy platform string — fall back to the
        # played category.
        chosen = _platform_of_category(item.get("category") or "")
    if not chosen or chosen == "PSPC":
        return None
    return models.resolve_platform_id(db, chosen)


def _platform_label(db: Session, platform_id: int | None, item: dict) -> str:
    if platform_id:
        row = db.get(models.Platform, platform_id)
        if row:
            return row.display_name or row.name
    return item.get("platform") or "PSN"


def _import_one(db: Session, user: models.User, item: dict, platform_id: int, retitle: bool = True) -> str:
    """Upsert one merged item as Game/GameRelease/UserLibraryEntry (mirrors
    steam._import_owned_games row-for-row). Returns 'added' | 'updated' |
    'conflict'. Deliberately writes NO GameArtwork — SGDB is the agreed art
    source; PSN URLs stay in raw_data.

    retitle=False: an existing entry keeps its name. For re-syncs of games
    decided in review, whose name was settled there (IGDB's, or typed) --
    re-deriving it from Sony's raw item put Sony's name back on every sync.
    Sony's name stays on record in raw_data either way."""
    external_id = external_id_for(item)
    # Strip the trophy-set suffix here too, so an existing snapshot (whose
    # displayName was computed before this fix) still imports the clean name
    # without a re-fetch.
    title = _strip_trophy_suffix(item.get("displayName") or item.get("name") or external_id)
    # Scoped to the platform: one trophy set can legitimately become several
    # releases (cross-buy — Shovel Knight on PS4 *and* Vita). external_id is
    # not unique, only (game_id, platform) is.
    release = db.query(models.GameRelease).filter_by(source="psn", external_id=external_id, platform_id=platform_id).first()

    if release is None:
        cleaned = titles._clean_title(title)
        # By IGDB id first, when the item carries one. The title lookup below
        # joins through the user's library entries -- which the entry created a
        # moment ago for the OTHER platform has not reached yet. So confirming
        # PS4 and PS5 together with an accepted proposal made a second Game for
        # the same id. Any cross-play confirm with a proposal could hit this;
        # one row per game (#212) made it the common case.
        existing_game = None
        if item.get("igdbId"):
            same = db.query(models.Game).filter(models.Game.igdb_id == item["igdbId"])
            existing_game = same.order_by(models.Game.is_dlc, models.Game.id).first()
        if existing_game is None:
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
            if not game.display_name_user_set and game.display_name is None and cleaned != title:
                game.display_name = cleaned
            if item.get("igdbBundle") and not game.is_dlc and not game.is_collection_user_set:
                game.is_collection = True
        else:
            game = models.Game(
                title=title,
                display_name=cleaned if cleaned != title else None,
                is_dlc=False,
                # IGDB calling the match a bundle settles it (#235); the name
                # test is the fallback for everything IGDB didn't identify.
                is_collection=bool(item.get("igdbBundle")) or titles._infer_is_collection(title),
                # Present only when an IGDB proposal was accepted in review
                # (#180). It is the payload that later unblocks metadata (#161)
                # and the different-igdb_id match veto, which is inert today
                # because no PSN entry carries one.
                igdb_id=item.get("igdbId"),
            )
            db.add(game)
            db.flush()
        label = _platform_label(db, platform_id, item)
        # A different release already occupies this game+platform slot
        # (UNIQUE(game_id, platform)). Happens when two items share a display
        # title on the same platform — a beta + the real game, cross-region
        # editions, etc. Skip this one instead of letting the IntegrityError
        # abort the whole import.
        if db.query(models.GameRelease).filter_by(game_id=game.id, platform=label).first() is not None:
            return "conflict"
        release = models.GameRelease(
            game_id=game.id,
            platform=label,
            platform_id=platform_id,
            source="psn",
            external_id=external_id,
            raw_data=item,
        )
        db.add(release)
        db.flush()
    else:
        raw = dict(release.raw_data or {})
        raw.update(item)
        release.raw_data = raw
        # Re-derive the clean title on re-import so title fixes (trophy-suffix
        # stripping, etc.) reach already-imported entries without a rebuild.
        # Library search matches Game.title, so update the title itself — not
        # just the display_name override — to keep search clean. Mirrors the
        # fresh-import path above; respects a user-set display name.
        game = release.game
        if retitle and not game.display_name_user_set:
            cleaned = titles._clean_title(title)
            game.title = title
            game.display_name = cleaned if cleaned != title else None

    playtime = duration_to_minutes(item.get("playDuration"))
    last_played = _parse_played_at(item.get("lastPlayed"))

    entry = db.query(models.UserLibraryEntry).filter_by(user_id=user.id, release_id=release.id).first()
    if entry is None:
        db.add(
            models.UserLibraryEntry(
                user_id=user.id,
                release_id=release.id,
                playtime_minutes=playtime or 0,
                last_played_at=last_played,
                import_source="psn_import",
            )
        )
        # Flushed so a second title ID of the same copy, later in this sync,
        # finds this entry instead of making a duplicate (#235).
        db.flush()
        return "added"
    if playtime is not None:
        entry.playtime_minutes = playtime
    if last_played is not None:
        entry.last_played_at = last_played
    entry.updated_at = datetime.datetime.now(datetime.UTC)
    return "updated"


def _sku_play(raw: dict, item: dict) -> dict:
    """One copy's play stats across the title IDs that share its trophy set
    on one platform (#235): a demo whose progress carries into the game (Sony
    put FF XVI's demo on the game's trophy list; 3h there, 93h in the game),
    or a PS+ edition beside the bought one. One copy, so its time is the SUM.

    Kept per title ID in `playBySku`, so a re-sync replaces each ID's figure
    rather than adding it again, whichever order the IDs arrive in. Only
    title IDs count: a record keyed by its trophy set is the same game seen
    without an entitlement, not a second copy. Returns the keys to write onto
    the row -- playBySku, the summed playDuration, the latest lastPlayed --
    or nothing to change."""
    play = dict(raw.get("playBySku") or {})
    if not play and raw.get("titleId"):
        mine = duration_to_minutes(raw.get("playDuration"))
        if mine is not None:
            play[raw["titleId"]] = mine
    minutes = duration_to_minutes(item.get("playDuration"))
    if item.get("titleId") and minutes is not None:
        play[item["titleId"]] = minutes
    out: dict = {}
    if play:
        out["playBySku"] = play
        out["playDuration"] = f"PT{sum(play.values())}M"
    last = max((v for v in (raw.get("lastPlayed"), item.get("lastPlayed")) if v), default=None)
    if last:
        out["lastPlayed"] = last
    return out


def _fold_into_decided(db: Session, user: models.User, row: models.PsnReviewCandidate, item: dict, twin: bool) -> dict:
    """A crawled item that belongs to a row already decided in review: its
    own record, or (twin) a second title ID on the row's trophy set and
    platform. The decision stands; the row learns the ID and its playtime,
    and the item to re-import carries the row's identity with the copy's
    summed time -- so the existing entry is refreshed, not a second one made.

    A twin that already got a pending row of its own -- the lookup used to
    search pending rows only, so FF XVI's second ID landed back in the queue
    after the first was confirmed -- is folded away here."""
    raw = dict(row.raw_data or {})
    raw.update(_sku_play(raw, item))
    if twin:
        ext = external_id_for(item)
        raw["aliasIds"] = sorted(a for a in set(raw.get("aliasIds") or []) | {ext} if a is not None and a != row.external_id)
        for stale in (
            db.query(models.PsnReviewCandidate)
            .filter(
                models.PsnReviewCandidate.user_id == user.id,
                models.PsnReviewCandidate.status == "pending",
                models.PsnReviewCandidate.external_id == ext,
            )
            .all()
        ):
            db.delete(stale)
    row.raw_data = raw
    out = {**item, **{k: raw[k] for k in ("playDuration", "lastPlayed") if raw.get(k)}}
    if twin:
        out.update({k: raw.get(k) for k in ("titleId", "productId", "npCommunicationId")})
    return out


def _upsert_review_candidate(db: Session, user: models.User, item: dict, kind: str) -> models.PsnReviewCandidate | None:
    """Record a game the sync can't place as a review row, or refresh one.

    A decided row (confirmed/dismissed) keeps its status — that is how
    decisions survive a re-sync now, with no separate decisions file to carry
    across. Its crawl payload is still refreshed, since trophy progress and
    playtime move and the row is what the UI renders from.

    Returns the row only when it's pending, so callers can count real work.
    """
    ext_id = external_id_for(item)
    if not ext_id:
        return None
    incoming = item  # this ID's own play stats, before any join below
    row = (
        db.query(models.PsnReviewCandidate)
        .filter(models.PsnReviewCandidate.user_id == user.id, models.PsnReviewCandidate.external_id == ext_id)
        .first()
    )
    if row is None:
        # Not under its current primary id -- but a game's primary id CHANGES
        # between crawls. external_id_for prefers titleId, so a game seen as a
        # trophy set only (PS+ lapsed: no entitlement) was keyed NPWR; the next
        # crawl with the entitlement back keys the same game CUSA, missed the
        # NPWR row, and made a sibling. Same game, same trophy set, two rows
        # (#212). So look under every id the item carries, and under the set
        # itself for this platform, before deciding it is new. A found row is
        # re-keyed to the current primary rather than left under a stale one.
        aliases = {item.get(k) for k in ("titleId", "npCommunicationId", "productId")} - {None, ext_id}
        found = None
        if aliases:
            found = (
                db.query(models.PsnReviewCandidate)
                .filter(
                    models.PsnReviewCandidate.user_id == user.id,
                    models.PsnReviewCandidate.external_id.in_(list(aliases)),
                )
                .first()
            )
        same_set = None
        if found is None and item.get("npCommunicationId"):
            plat = (item.get("platform") or "").upper()
            for cand in (
                db.query(models.PsnReviewCandidate)
                .filter(models.PsnReviewCandidate.user_id == user.id, models.PsnReviewCandidate.status == "pending")
                .all()
            ):
                raw = cand.raw_data or {}
                if raw.get("npCommunicationId") == item["npCommunicationId"] and (raw.get("platform") or "").upper() == plat:
                    same_set = cand
                    break
        if found is not None:
            # The same record under a new primary id: re-key it.
            row = found
            rekeyed_from = row.external_id
            row.external_id = ext_id
        elif same_set is not None:
            # A SECOND SKU for a set already in the queue on this platform --
            # the PS+ edition arriving after the bought copy. It joins that row
            # rather than replacing it: the existing key stays (it is what the
            # entry will be created from), the new id becomes an alias, and the
            # sources are the union so play evidence on either SKU counts.
            row = same_set
            rekeyed_from = ext_id
            ext_id = row.external_id
            old_raw = row.raw_data or {}
            item = {
                **old_raw,
                **item,
                "titleId": old_raw.get("titleId") or item.get("titleId"),
                "sources": sorted(set(old_raw.get("sources") or []) | set(item.get("sources") or [])),
            }
        else:
            row = models.PsnReviewCandidate(user_id=user.id, external_id=ext_id, kind=kind, status="pending")
            db.add(row)
            rekeyed_from = None
    else:
        rekeyed_from = None
    # Every id this row has been known by, so the next crawl finds it under
    # any of them and nothing about where an entry came from is lost.
    alias_ids = set((row.raw_data or {}).get("aliasIds") or [])
    if rekeyed_from:
        alias_ids.add(rekeyed_from)
    alias_ids.discard(ext_id)
    # Cleaned here rather than trusting the merge to have done it: the queue is
    # where a human reads the name, and "God of War II Trophies" is exactly the
    # trophy-set noise this review exists to strip (#180).
    row.title = _display_name(item.get("displayName") or item.get("name")) or ext_id
    row.kind = kind
    # The crawl payload is refreshed wholesale — trophy progress and playtime
    # move — but three keys live on this blob and are NOT crawl data:
    #
    #   storeTitle       the store/concept fetch cache. Losing it re-fetches
    #                    hundreds of pages on every sync.
    #   rejectedTitle    the name you already turned down. Losing it means a
    #                    resync silently re-asks a refused question, which is
    #                    the exact treadmill the refusal memory exists to stop.
    #   proposalVersion  which matcher produced the current proposal.
    #   igdbMeta         what IGDB said about the match, for the review card.
    #                    Losing it while keeping proposalVersion left rows
    #                    stamped current with nothing to show, and nothing
    #                    ever fetched it again.
    #   searchProfile    the one-off re-check of "no match" rows (#235) ran.
    #                    Losing it re-asks every unmatched row every sync.
    carried = {
        k: v
        for k, v in (row.raw_data or {}).items()
        if k in ("storeTitle", "rejectedTitle", "proposalVersion", "searchProfile", "matchedVia", "artForTitle", "artForYear", "igdbMeta")
    }
    # The shared set's link (#242) comes from a lookup that can fail on its own;
    # the last answer stands until a newer one replaces it.
    shared = (row.raw_data or {}).get(PC_SET_KEY)
    if shared and PC_SET_KEY not in item:
        carried[PC_SET_KEY] = shared
    # Playtime is per title ID and summed (#235), so a joined SKU's time
    # survives its sibling's refresh -- see _sku_play.
    play = _sku_play(row.raw_data or {}, incoming)
    row.raw_data = {**item, **carried, **({"aliasIds": sorted(alias_ids)} if alias_ids else {}), **play}
    return row if row.status == "pending" else None


def retire_non_game_candidates(db: Session, user: models.User, demo_ids: set[str] | frozenset[str] = frozenset()) -> int:
    """Dismiss pending review rows the non-game filter now recognises.

    The filter runs on the crawl, so a rule added later stops NEW rows of that
    kind arriving -- and does nothing about the one already in the queue,
    which the crawl no longer touches. "God of War Digital Comic - Issue #0"
    sat pending for a month after "digital comic" joined the rule, and was
    matched to the game whose store page it shares. `demo_ids` (from
    demo_title_ids) catches a demo's play row, which carries the franchise's
    name and so passes the name test. Returns how many went.
    """
    gone = 0
    for cand in db.query(models.PsnReviewCandidate).filter_by(user_id=user.id, status="pending").all():
        is_demo_play = cand.kind == "played_only" and (cand.external_id in demo_ids or (cand.raw_data or {}).get("titleId") in demo_ids)
        if is_demo_play or is_non_game(cand.raw_data or {}) or is_non_game({"name": cand.title}):
            cand.status = "dismissed"
            cand.reviewed_at = datetime.datetime.now(datetime.UTC)
            gone += 1
    if gone:
        db.commit()
    return gone


def import_merged(db: Session, user: models.User, merged: list[dict]) -> dict:
    """Add every game whose platform PSN settles; route the rest to review.

    PS_PLUS included — completability is the criterion (user decision
    2026-07-18). INSERTS ONLY for existing library data; re-runs update the psn
    rows idempotently. Cross-play games PSN can't settle become review rows
    rather than guesses: import creates entries and has no way to un-create
    them, so a wrong platform would need manual cleanup. Played-only activity
    likewise. Ends by chaining the match-review scan so overlaps with
    manual/historical entries surface immediately.

    Takes the merged crawl in memory rather than reading it back off disk. The
    snapshot file was a proof-of-concept staging area from when a crawl was
    forbidden to touch the library; keeping it in the read path let it drift
    from the library it described (#157).
    """

    added = updated = 0
    skipped_no_platform = 0
    skipped_no_id = 0
    skipped_non_game = 0
    skipped_conflict = 0
    skipped_pc_dupe = 0
    pc_set_attached = 0
    pc_set_unmatched = 0
    needs_review = 0
    reopened = 0  # decided rows Sony can now tell us more about (#180)
    played_only = 0
    # Only hold back rows that would be NEWLY created. A trophy-only entry
    # already in the library still needs its re-sync refresh — diverting it to
    # review would not un-import it, just stop it updating (#180).
    existing_psn_ids = {
        ext
        for (ext,) in db.query(models.GameRelease.external_id)
        .join(models.UserLibraryEntry, models.UserLibraryEntry.release_id == models.GameRelease.id)
        .filter(models.UserLibraryEntry.user_id == user.id, models.GameRelease.source == "psn")
        .distinct()
        .all()
        if ext
    }
    # One query, not one per game — this loop runs over ~1000 items.
    decided = {
        r.external_id: r
        for r in db.query(models.PsnReviewCandidate)
        .filter(models.PsnReviewCandidate.user_id == user.id, models.PsnReviewCandidate.status != "pending")
        .all()
    }
    # A decided row also answers for every id it has carried, and for any
    # other title ID on its trophy set and platform (#235): FF XVI's 93-hour
    # copy arrived under a second ID after the first was confirmed and went
    # back into the queue as if new. A confirmed row speaks for the set over
    # a dismissed one (a group's consumed second SKU is dismissed).
    decided_alias: dict[str, models.PsnReviewCandidate] = {}
    decided_set: dict[tuple[str, str], models.PsnReviewCandidate] = {}
    for r in decided.values():
        raw = r.raw_data or {}
        for alias in raw.get("aliasIds") or []:
            decided_alias.setdefault(alias, r)
        if raw.get("npCommunicationId"):
            key = (raw["npCommunicationId"], (raw.get("platform") or "").upper())
            if key not in decided_set or (r.status == "confirmed" and decided_set[key].status != "confirmed"):
                decided_set[key] = r
    # Identity vetting needs somewhere to check identity AGAINST. With no IGDB
    # credentials the queue would ask questions nothing can answer, so the
    # pre-creation review only switches on when a lookup is actually available.
    vetting = bool(user.twitch_client_id and user.twitch_client_secret)
    steam_by_title = _steam_entries_by_title(db, user.id)
    for item in merged:
        if is_played_only(item):
            if _upsert_review_candidate(db, user, item, "played_only") is not None:
                played_only += 1
            continue
        # Belt-and-suspenders: the non-game filter runs at crawl time, but
        # never import a beta/demo regardless of what reaches here.
        if is_non_game(item):
            skipped_non_game += 1
            continue
        # A set played through PSN's PC integration is shown on the Steam copy
        # it was earned on -- PS5 play or not; Spider-Man 2 is played on both.
        # (The unlocks are recorded per account either way, see sync_library.)
        if is_pc_set(item):
            if attach_pc_trophy_set(db, item, steam_by_title):
                pc_set_attached += 1
            else:
                pc_set_unmatched += 1
        # A PC copy with no PlayStation evidence (Stellar Blade, MARVEL Tokon,
        # the Until Dawn remake) gets no PlayStation entry: it would be a
        # phantom. Its trophies still count; they just belong to the Steam game.
        if is_pc_copy(item):
            skipped_pc_dupe += 1
            continue
        ext_id = external_id_for(item)
        if not ext_id:
            skipped_no_id += 1
            continue
        # An already-decided cross-play game re-imports its chosen platforms, so
        # a re-sync refreshes their playtime like any other psn row. A dismissed
        # one has an empty list and so imports nothing.
        row = decided.get(ext_id)
        # Sony's data improves over time — a lapsed PS+ that gets renewed puts
        # purchases back in the feed. When that gives us a way to identify
        # something we could not before, the sync has a change to propose, so
        # the row returns to the queue instead of sitting wrong forever.
        if row is not None and vetting and _can_do_better_now(row, item):
            _reopen_for_better_data(row, item)
            reopened += 1
            continue
        twin = False
        if row is None:
            row = decided_alias.get(ext_id)
        # "" for a record with no set: the map holds only rows that have one.
        set_row = decided_set.get((item.get("npCommunicationId") or "", (item.get("platform") or "").upper()))
        # No row of its own, or only the dismissed one a group's confirm left
        # behind for its second SKU: it is the confirmed copy's other ID.
        if set_row is not None and set_row is not row and (row is None or (row.status == "dismissed" and set_row.status == "confirmed")):
            row, twin = set_row, True
        if row is not None:
            item = _fold_into_decided(db, user, row, item, twin)
        if row is None and len(platform_candidates(item)) > 1:
            if _upsert_review_candidate(db, user, item, "cross_play") is not None:
                needs_review += 1
            continue
        # Trophy-only rows are named after their trophy SET, and those names are
        # frequently wrong — localized, abbreviated, or missing a franchise
        # prefix. Sony can never improve them: no store record exists for these
        # generations (#181) and there is no playtime or metadata to fall back
        # on. Importing one silently is how "SF3: Online Edition" became a
        # library entry nobody knew was wrong.
        #
        # So they are held back for review rather than created. The entry is
        # made on confirm, under whichever name the user approves — there is no
        # rename path because nothing is written under the bad name first.
        if row is None and external_id_for(item) not in existing_psn_ids and is_media_app(item):
            if _upsert_review_candidate(db, user, item, "media_app") is not None:
                needs_review += 1
            continue
        # EVERY new title is vetted before it lands, not just trophy-only ones.
        #
        # The original rule here was `is_trophy_only(...)`, on the theory that
        # Sony's STORE names are fine and only trophy-set names go wrong. The
        # PS4/PS5 import disproved that: "Ghost of Tsushima" arrived named
        # "Ghost of Tsushima Legends" because Sony retitled the store page,
        # "Mass Effect: Andromeda - Super Deluxe Edition" arrived with edition
        # words nobody wants, and "ELDEN RING Adventure Guide" arrived as if it
        # were a game. All three are store-backed, and all three used to import
        # silently — leaving the user to find them in their own library and
        # clean up by hand.
        #
        # So identity is settled BEFORE creation, for everything. Confirming
        # creates the entry under the approved name; nothing is ever written
        # under a name we already suspect. Rows that are obviously right still
        # cost a click today — that is deliberate (shadow mode), so the verdict
        # can be watched being correct before any of it is automated.
        #
        # WITHOUT IGDB credentials none of that is possible, so none of it is
        # imposed: there is nothing to check the name against, Sony's name is
        # the only name there is, and parking the whole library behind a click
        # would buy the user clicking and no information. They get the direct
        # import, exactly as it behaved before this change. Adding credentials
        # later is not a dead end either — the "IGDB match" job walks entries
        # that are already in the library and catches them up.
        # Trophy-only rows are held back either way: their names come from a
        # trophy SET, Sony has no store record to improve them from (#181), and
        # that was true before IGDB was ever in the picture. IGDB only widens
        # the net to store-backed titles.
        held_back = vetting or is_trophy_only(external_id_for(item))
        if held_back and row is None and external_id_for(item) not in existing_psn_ids:
            if _upsert_review_candidate(db, user, item, "title_fix") is not None:
                needs_review += 1
            continue
        if row is not None:
            for choice in row.chosen_platforms or []:
                platform_id = models.resolve_platform_id(db, choice)
                if platform_id is None:
                    skipped_no_platform += 1
                    continue
                # Refresh playtime/trophies/raw data, but the name was decided
                # in review: Sony's item must not overwrite it.
                outcome = _import_one(db, user, item, platform_id, retitle=False)
                if outcome == "added":
                    added += 1
                elif outcome == "conflict":
                    skipped_conflict += 1
                else:
                    updated += 1
            continue

        platform_id = platform_for_item(db, item)
        if platform_id is None:
            skipped_no_platform += 1
            continue
        outcome = _import_one(db, user, item, platform_id)
        if outcome == "added":
            added += 1
        elif outcome == "conflict":
            skipped_conflict += 1
        else:
            updated += 1
    db.commit()

    from . import match_review

    scan = match_review.scan_for_matches(db, user)
    db.commit()

    return {
        "added": added,
        "updated": updated,
        "skipped_no_platform": skipped_no_platform,
        "skipped_no_id": skipped_no_id,
        "skipped_non_game": skipped_non_game,
        "skipped_conflict": skipped_conflict,
        "skipped_pc_dupe": skipped_pc_dupe,
        "pc_set_attached": pc_set_attached,
        "pc_set_unmatched": pc_set_unmatched,
        "needs_review": needs_review,
        "reopened": reopened,
        "played_only_pending": played_only,
        "match_candidates": scan.get("candidates_added", 0),
    }


def sync_library(db: Session, user: models.User) -> dict:
    """Crawl PSN and add what it can place, in one step — Steam sync for PSN.

    The crawl stays in memory and goes straight into the library; the only
    thing written to disk is a debug dump of the raw feeds, which nothing in
    the app reads back. That ordering is the point of #157: the old flow
    staged a crawl in a JSON file and then read the app's state back out of it,
    which is not how any other integration here works and let the file drift
    from the library it claimed to describe.

    Returns the import's result with the crawl's report folded in, so one job
    completion can report the library delta AND every review queue.
    """
    merged, report, raw = crawl(db, user)
    # Every set on the account, before anything decides what goes in the
    # library: trophies count whether or not a game shows them (#222).
    record_trophy_sets(db, user, raw.get("trophy_titles") or [])
    result = import_merged(db, user, merged)
    result["retired_non_game"] = retire_non_game_candidates(db, user, demo_title_ids(raw.get("purchased") or []))
    # The lookup belongs HERE, not behind a second button. A row that says only
    # "held back for review" is a chore, not a review: the user still has to
    # work out what the game actually is. Arriving with IGDB's answer already
    # attached is what makes the queue answerable in one pass — and the verdict
    # has nothing to report until this has run.
    #
    # Self-gating on credentials and on rows that already have a proposal, so a
    # re-sync costs nothing and a credential-less user skips it entirely.
    proposals = fill_review_proposals(db, user)
    result = {**result, "proposals": proposals}
    # Art last, because it searches on the name the lookup just settled. Self-
    # gating on rows that have none, so a re-sync costs nothing, and skipped
    # entirely without an SGDB key rather than failing the sync over artwork.
    if user.steamgriddb_api_key:
        try:
            from . import steamgriddb

            result = {**result, "review_art": steamgriddb.fill_psn_review_thumbnails(db, user)}
        except Exception:
            _logger.exception("SGDB review artwork pass failed for user %s", user.id)
    user.psn_last_sync_report = report
    user.psn_last_synced_at = datetime.datetime.now(datetime.UTC)
    db.commit()
    _write_debug_dump(user.id, report, merged, raw)
    return {**result, "report": report}


# ─── Trophies (#136) ───────────────────────────────────────────────────────

_TROPHY_SLEEP_S = 0.25


def _trophy_service(item: dict) -> str:
    """Which trophy API a set lives on. Carried by the crawl since #136; a
    release imported before that derives it -- every PS5 set is trophy2 and
    nothing else is (434 sets in the live feed, no exceptions). PSN's PC
    integration is PS5-era: a PSPC-only set (Stellar Blade came back that
    way once) is trophy2 as well."""
    return item.get("npServiceName") or ("trophy2" if _platforms_of(item) & {"ps5", "pspc"} else "trophy")


_TROPHY_RETRIES = 2
_TROPHY_RETRY_SLEEP_S = 2.0


def _trophy_get(token: str, url: str, service: str) -> dict:
    """One per-set call, retried on a server error or a dropped connection.
    Sony's trophy API drops one request in a few hundred (Novastrike, on the
    first full run); without this, that set waits for the next sync. Client
    errors are not retried -- a 401 or 429 means stop, and the caller does."""
    for attempt in range(_TROPHY_RETRIES + 1):
        try:
            return _bearer_get(token, url, params={"npServiceName": service})
        except httpx.HTTPStatusError as e:
            if e.response.status_code < 500 or attempt == _TROPHY_RETRIES:
                raise
        except httpx.TransportError:
            if attempt == _TROPHY_RETRIES:
                raise
        time.sleep(_TROPHY_RETRY_SLEEP_S * (attempt + 1))
    raise AssertionError("unreachable")


def _fetch_trophy_set(token: str, npwr: str, service: str) -> tuple[dict, dict[str, str]]:
    """The set as the game defines it: (payload, {group_id: group_name}).
    Group names cost a second call, spent only when the set has groups."""
    payload = _trophy_get(token, _TROPHY_SET_URL.format(npwr=npwr), service)
    groups: dict[str, str] = {}
    if payload.get("hasTrophyGroups"):
        time.sleep(_TROPHY_SLEEP_S)
        data = _trophy_get(token, _TROPHY_GROUPS_URL.format(npwr=npwr), service)
        for g in data.get("trophyGroups") or []:
            if g.get("trophyGroupId"):
                groups[str(g["trophyGroupId"])] = g.get("trophyGroupName") or ""
    return payload, groups


def _fetch_earned_trophies(token: str, account_id: str, npwr: str, service: str) -> list[dict]:
    data = _trophy_get(token, _USER_TROPHIES_URL.format(account_id=account_id, npwr=npwr), service)
    return data.get("trophies") or []


def _int_or_none(value) -> int | None:
    try:
        return int(value) if value not in (None, "") else None
    except (TypeError, ValueError):
        return None


def _parse_iso(value: str | None) -> datetime.datetime | None:
    if not value:
        return None
    try:
        return datetime.datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None


def _store_trophy_definitions(db: Session, npwr: str, payload: dict, groups: dict[str, str]) -> dict[str, models.AchievementDefinition]:
    """Upsert the set's definitions; returns them by trophyId. Rows Sony no
    longer lists are left alone -- a set version bump adds trophies, it does
    not retract them."""
    existing = _definitions_for(db, npwr)
    now = datetime.datetime.now(datetime.UTC)
    version = payload.get("trophySetVersion")
    for i, t in enumerate(payload.get("trophies") or []):
        ext = str(t.get("trophyId"))
        group_id = str(t.get("trophyGroupId") or "default")
        fields = {
            "name": t.get("trophyName") or f"Trophy {ext}",
            "description": t.get("trophyDetail"),
            "hidden": bool(t.get("trophyHidden")),
            "tier": t.get("trophyType"),
            "group_id": group_id,
            "group_name": groups.get(group_id),
            "icon_url": t.get("trophyIconUrl"),
            "sort_order": i,
            # The set version rides on each row so the freshness gate can read
            # it without another column.
            "raw_data": {**t, "_setVersion": version},
            "updated_at": now,
        }
        row = existing.get(ext)
        if row is None:
            row = models.AchievementDefinition(source="psn", set_id=npwr, external_id=ext, **fields)
            db.add(row)
            existing[ext] = row
        else:
            for k, v in fields.items():
                setattr(row, k, v)
    db.flush()
    return existing


def _definitions_for(db: Session, npwr: str) -> dict[str, models.AchievementDefinition]:
    return {d.external_id: d for d in db.query(models.AchievementDefinition).filter_by(source="psn", set_id=npwr).all()}


def _store_earned_trophies(db: Session, user_id: int, defs: dict[str, models.AchievementDefinition], earned: list[dict]) -> int:
    """Upsert this account's unlocks for the set; returns how many are
    earned. Rarity lives on the definition but only the per-user call reports
    it, so it is written here."""
    rows: dict[int, dict] = {}
    count = 0
    for t in earned:
        d = defs.get(str(t.get("trophyId")))
        if d is None:
            continue
        rate = t.get("trophyEarnedRate")
        if rate not in (None, ""):
            try:
                d.rarity_pct = float(rate)
            except (TypeError, ValueError):
                pass
        is_earned = bool(t.get("earned"))
        count += is_earned
        rows[d.id] = {
            "earned": is_earned,
            "earned_at": _parse_iso(t.get("earnedDateTime")) if is_earned else None,
            "progress_value": _int_or_none(t.get("progress")),
            "progress_target": _int_or_none((d.raw_data or {}).get("trophyProgressTargetValue")),
            "raw_data": t,
        }
    achievements.upsert_unlocks(db, user_id, rows)
    return count


_TROPHY_TIERS = ("platinum", "gold", "silver", "bronze")


def _set_item(title: dict) -> dict:
    """A raw trophy title in the shape the pass reads -- the same keys a
    merged item carries, so the freshness gates work on either."""
    return {
        "npCommunicationId": title.get("npCommunicationId"),
        "npServiceName": title.get("npServiceName"),
        "trophySetVersion": title.get("trophySetVersion"),
        "trophyLastUpdated": title.get("lastUpdatedDateTime"),
        "platform": (title.get("trophyTitlePlatform") or "").upper() or None,
        "name": title.get("trophyTitleName"),
        "trophies": title.get("definedTrophies"),
        "earnedTrophies": title.get("earnedTrophies"),
        "trophyProgress": title.get("progress"),
        "trophyIconUrl": title.get("trophyTitleIconUrl"),
    }


def record_trophy_sets(db: Session, user: models.User, trophy_titles: list[dict]) -> int:
    """Record every set on the account from Sony's trophy-titles feed (#222).

    The raw feed, before any filtering, because it IS the trophy profile: it
    adds up to the profile's own totals exactly. A PC copy with no Steam
    game yet, a game still in review, and a demo filtered out of the library
    all earned their trophies, and all of them count. Sets Sony stops
    listing are left alone. Does not commit.
    """
    recorded = 0
    for t in trophy_titles:
        npwr = t.get("npCommunicationId")
        if not npwr:
            continue
        item = _set_item(t)
        defined, got = item["trophies"] or {}, item["earnedTrophies"] or {}
        tiers = {tier: {"earned": int(got.get(tier) or 0), "total": int(defined.get(tier) or 0)} for tier in _TROPHY_TIERS}
        achievements.record_set(
            db,
            user.id,
            "psn",
            npwr,
            title=item["name"],
            platform=item["platform"],
            earned=sum(v["earned"] for v in tiers.values()),
            total=sum(v["total"] for v in tiers.values()),
            tiers=tiers,
            progress=_int_or_none(item["trophyProgress"]),
            last_earned_at=_parse_iso(item["trophyLastUpdated"]),
            raw_data=item,
        )
        recorded += 1
    return recorded


def _definitions_current(db: Session, npwr: str, item: dict) -> bool:
    """Definitions on file match the set version the crawl last saw. A record
    from before the version was carried has no baseline; whatever is on file
    counts until the next sync brings one."""
    d = db.query(models.AchievementDefinition).filter_by(source="psn", set_id=npwr).first()
    if d is None:
        return False
    want = item.get("trophySetVersion")
    return not want or (d.raw_data or {}).get("_setVersion") == want


def _earned_current(db: Session, user_id: int, npwr: str, item: dict) -> bool:
    """This account's unlocks for the set were fetched after Sony's
    last-earned stamp. The crawl refreshes the stamp every sync, so a new
    platinum shows up as a newer stamp than the rows on file."""
    fetched = achievements.unlocks_fetched_at(db, user_id, "psn", npwr)
    if fetched is None:
        return False
    stamp = _parse_iso(item.get("trophyLastUpdated"))
    return stamp is None or fetched >= stamp


def sync_trophies(db: Session, user: models.User, progress_callback=None, sleep: float = _TROPHY_SLEEP_S) -> dict:
    """Fetch every trophy set on the account: what the game defines, once
    per set, and what this account has earned, once per set (#136, #222).

    The work list is the account's recorded sets (record_trophy_sets), not
    the library: a game in review and a PC copy with no Steam game yet have
    trophies too, and they are fetched like any other. Which games SHOW a
    set is a separate question (achievements.owners).

    Self-gating on both halves. Definitions are re-fetched only when the set
    version the crawl reported has moved; unlocks only when Sony's
    last-earned stamp is newer than the rows on file. A re-run after a sync
    that changed nothing spends no calls. Background and rate-limited, since
    a library this size is several hundred calls the first time.
    """
    if not user.psn_npsso:
        return {"checked": 0, "fetched": 0, "skipped": 0, "errored": 0, "skipped_no_credentials": True}
    out = {"checked": 0, "fetched": 0, "skipped": 0, "errored": 0, "earned": 0, "sets": 0}
    work = db.query(models.UserAchievementSet).filter_by(user_id=user.id, source="psn").order_by(models.UserAchievementSet.id).all()

    token: str | None = None
    account_id: str | None = None
    for i, account_set in enumerate(work):
        npwr = account_set.set_id
        item = account_set.raw_data or {}
        label = account_set.title or npwr
        service = _trophy_service(item)
        out["checked"] += 1
        if progress_callback:
            progress_callback(i, len(work), label)
        need_defs = not _definitions_current(db, npwr, item)
        need_earned = need_defs or not _earned_current(db, user.id, npwr, item)
        if not need_defs and not need_earned:
            out["skipped"] += 1
            continue
        # Set together by the one sign-in; both checked so the types say so.
        if token is None or account_id is None:
            token, account_id = _sign_in(db, user)
        try:
            if need_defs:
                payload, groups = _fetch_trophy_set(token, npwr, service)
                time.sleep(sleep)
                if not payload.get("trophySetVersion"):
                    payload["trophySetVersion"] = item.get("trophySetVersion")
                defs = _store_trophy_definitions(db, npwr, payload, groups)
                out["sets"] += 1
            else:
                defs = _definitions_for(db, npwr)
            earned = _fetch_earned_trophies(token, account_id, npwr, service)
            time.sleep(sleep)
            out["earned"] += _store_earned_trophies(db, user.id, defs, earned)
            db.commit()
            out["fetched"] += 1
        except PsnNpssoExpiredError:
            raise
        except httpx.HTTPStatusError as e:
            db.rollback()
            out["errored"] += 1
            _logger.warning("Trophy fetch failed for %s (%s): HTTP %s", npwr, label, e.response.status_code)
            # Auth gone or rate-limited: every remaining set would fail the
            # same way. Stop and let the next run pick up where this left off.
            if e.response.status_code in (401, 403, 429):
                out["stopped"] = e.response.status_code
                break
        except (httpx.HTTPError, ValueError):
            db.rollback()
            out["errored"] += 1
            _logger.warning("Trophy fetch failed for %s (%s)", npwr, label, exc_info=True)
    return out


# ─── Played-only review actions ────────────────────────────────────────────


def decided_rows(db: Session, user_id: int) -> list[dict]:
    """Rows already confirmed or dismissed, so a decision can be revisited.

    The cross-play queue was the only review surface where a decision vanished:
    import review keeps a Confirmed tab, played-only leaves decided rows inline,
    and this one filtered them out with no way back. Dismissing something by
    mistake was unrecoverable from the UI (#180).
    """
    rows = (
        db.query(models.PsnReviewCandidate)
        .filter(
            models.PsnReviewCandidate.user_id == user_id,
            models.PsnReviewCandidate.kind.in_(_QUEUE_KINDS),
            models.PsnReviewCandidate.status != "pending",
        )
        .all()
    )
    out = []
    for cand in rows:
        out.append(
            {
                "key": cand.external_id,
                "external_id": cand.external_id,
                "name": cand.proposed_title or cand.title,
                "kind": cand.kind,
                "status": cand.status,
                "chosen_platforms": cand.chosen_platforms or [],
                # What the platform filter matches: what was chosen, or for a
                # dismissal, which chose nothing, the row's own platforms (#227).
                "platforms": cand.chosen_platforms or platform_candidates(cand.raw_data or {}),
                "image": cand.thumbnail_url,
                "hero": cand.hero_url or cand.thumbnail_url,
                "logo": cand.logo_url,
                "reviewed_at": cand.reviewed_at,
            }
        )
    out.sort(key=lambda r: (r["name"] or "").casefold())
    return out


def reopen_decision(db: Session, user: models.User, key: str) -> dict:
    """Put a decided row back in the queue.

    Only the row is reopened — entries the confirm created are left alone. A
    re-confirm upserts them rather than duplicating, and silently deleting
    library rows from an "undo" is a bigger surprise than leaving them.
    """
    cand = (
        db.query(models.PsnReviewCandidate)
        .filter(
            models.PsnReviewCandidate.user_id == user.id,
            models.PsnReviewCandidate.external_id == key,
            models.PsnReviewCandidate.kind.in_(_QUEUE_KINDS),
        )
        .first()
    )
    if cand is None:
        raise ValueError("That row is not in the PSN review queue.")
    cand.status = "pending"
    cand.chosen_platforms = None
    cand.reviewed_at = None
    db.commit()
    return {"name": cand.proposed_title or cand.title}


def played_only_rows(db: Session, user_id: int) -> list[dict]:
    """Played-only review rows: activity with no purchase or trophy behind it.

    A disc, a demo, someone else's account on your console — Sony's data can't
    tell them apart, so these are asked rather than guessed. Decided rows stay
    in the list showing what was chosen, since this queue lives inline on the
    PSN page rather than as its own queue.
    """
    rows = []
    for cand in (
        db.query(models.PsnReviewCandidate)
        .filter(models.PsnReviewCandidate.user_id == user_id, models.PsnReviewCandidate.kind == "played_only")
        .all()
    ):
        item = cand.raw_data or {}
        action, reason = played_only_suggestion(item)
        rows.append(
            {
                "external_id": cand.external_id,
                "name": cand.title,
                # Same art the cross-play rows get — these are rows of the same
                # table and the fill job never distinguished them; only the
                # templates did, which made one queue look unfinished.
                "image": cand.thumbnail_url or (item.get("image") or {}).get("url"),
                "hero": cand.hero_url or cand.thumbnail_url,
                "logo": cand.logo_url,
                "category": item.get("category"),
                "platforms": played_platforms(item),
                "service": item.get("service"),
                "minutes": duration_to_minutes(item.get("playDuration")) or 0,
                "play_count": item.get("playCount"),
                "first_played": (item.get("firstPlayed") or "")[:10],
                "last_played": (item.get("lastPlayed") or "")[:10],
                "suggested": action,
                "reason": reason,
                "decision": cand.chosen_platforms if cand.status != "pending" else None,
            }
        )
    return rows


def _trophy_hint_is_trustworthy(item: dict, sets_for_title: int) -> bool:
    """Whether an item's play history can be attributed to its trophy set.

    Two ways it can't. A name join means the play record reached this set on
    title alone, which is a guess. And a title with several sets makes the
    attribution unknowable regardless of how the join happened — the play
    record belongs to exactly one of them and nothing says which. Crimsonland
    fails both: its PS4 purchase and 56m of ps4_game play landed on the 90%
    set, which is the Vita one.

    The count test is the load-bearing one for snapshots fetched before
    `trophyJoin` existed, which have no join marker to check.
    """
    return item.get("trophyJoin") != "name" and sets_for_title < 2


# ─── One row per game (#212) ────────────────────────────────────────────────
# Sony hands out several records for one game: a trophy set, a store SKU per
# platform, sometimes two SKUs for one platform (the copy you bought and the
# PS+ edition both point at NPWR10261 for Nioh). Each became its own review row,
# so a PS+ resubscription put Balatro in the queue twice -- a PS4 SKU and a PS5
# SKU, no trophies, "set 1 of 2" -- and Nioh 2 three times.
#
# The queue used to say "one row per trophy set, not per game", on the theory
# that two sets are two progress records wanting two entries. That is still
# true of the ENTRIES. It was never a reason to ask the same question three
# times: one game is one decision, "PS4 and/or PS5?", and the entries are
# created per platform from whichever record owns that platform.
#
# Identity is the IGDB id once the row has one, because that is the only thing
# that knows two SKUs are one game and that Nioh 2 Remastered is not Nioh 2.
# Rows without one fall back to the normalized-name grouping that already drove
# "set N of M". The single exception is the Crimsonland shape: two DIFFERENT
# trophy sets both claiming the same platforms, with nothing saying which
# covers which. Merging those would guess, and a wrong guess silently drops a
# set as a (game, platform) conflict -- so they stay separate rows with the
# contested warning they already had.


def _set_id(cand) -> str | None:
    """The trophy set this record belongs to, or None for a store-only SKU.
    A row keyed by an NPWR id IS a trophy set even when the crawl block is
    missing -- the same rule is_trophy_only applies."""
    raw = cand.raw_data or {}
    if raw.get("npCommunicationId"):
        return raw["npCommunicationId"]
    return cand.external_id if is_trophy_only(cand.external_id) else None


def _shown_set_id(cand) -> str | None:
    """The set whose trophies the row DISPLAYS: its own, or the one it shares
    with another game (#242). Never for grouping -- that is _set_id's, and a
    shared list does not make two games one."""
    return _set_id(cand) or (trophy_item_in(cand.raw_data) or {}).get("npCommunicationId")


def _cand_sources(cand) -> list[str]:
    return list((cand.raw_data or {}).get("sources") or [])


def group_review_candidates(cands: list) -> list[dict]:
    """Partition pending candidates into one group per game.

    Returns [{key, members, igdb_id, norm, contested}], key being the smallest
    member external_id so it is stable for a given membership. Callers use the
    key wherever a row key was used before; the members are what confirm
    creates entries from.
    """
    by_igdb: dict[int, list] = {}
    by_name: dict[str, list] = {}
    for c in cands:
        norm = (c.raw_data or {}).get("normalizedName") or ""
        if c.proposed_igdb_id and c.proposal_status != "rejected":
            by_igdb.setdefault(c.proposed_igdb_id, []).append(c)
        else:
            by_name.setdefault(norm, []).append(c)

    # A record that has not resolved yet (a purchased-only SKU, say) joins the
    # resolved group for its name -- but only when exactly one such group
    # exists. Two IGDB ids sharing a name is IGDB disagreeing, and the
    # unresolved row cannot be assigned to either without guessing.
    norm_to_igdb: dict[str, set[int]] = {}
    for gid, members in by_igdb.items():
        for m in members:
            n = (m.raw_data or {}).get("normalizedName") or ""
            if n:
                norm_to_igdb.setdefault(n, set()).add(gid)
    buckets: list[tuple[int | None, str, list]] = []
    for norm, members in by_name.items():
        gids = norm_to_igdb.get(norm) or set()
        if norm and len(gids) == 1:
            by_igdb[next(iter(gids))].extend(members)
        elif norm:
            buckets.append((None, norm, members))
        else:
            # No name to group on: every one of these is alone.
            buckets.extend((None, "", [m]) for m in members)
    for gid, members in by_igdb.items():
        norm = next(((m.raw_data or {}).get("normalizedName") or "" for m in members), "")
        buckets.append((gid, norm, members))

    groups: list[dict] = []
    for gid, norm, members in buckets:
        # Split members whose DIFFERENT trophy sets compete for a platform.
        # Same set id (two SKUs, one set) never competes with itself.
        #
        # Trophy sets first, so the subs form around them; then the records
        # with no set. A bare copy joins the game's row -- Runner2's PS4
        # purchase beside its Vita set is one game, shown with a "--" line
        # for the platform whose set has not appeared yet -- UNLESS the sets
        # contest each other, in which case the copy cannot be placed with
        # either and stands alone: Crimsonland's PS5 SKU beside two
        # PS3/Vita/PS4 lists. Two set-bearing subs means contested.
        subs: list[list] = []
        with_set = sorted((m for m in members if _set_id(m)), key=lambda c: c.external_id or "")
        bare = sorted((m for m in members if not _set_id(m)), key=lambda c: c.external_id or "")
        for m in with_set:
            m_set = _set_id(m)
            m_plats = set(platform_candidates(m.raw_data or {}))
            for sub in subs:
                clash = any(_set_id(o) != m_set and (set(platform_candidates(o.raw_data or {})) & m_plats) for o in sub)
                if not clash:
                    sub.append(m)
                    break
            else:
                subs.append([m])
        if len(subs) == 1:
            subs[0].extend(bare)
        elif not subs:
            subs.append(list(bare))
        else:
            subs.extend([m] for m in bare)

        # Contested means two different SETS claim a platform -- not merely
        # that the game became several rows. A store copy split off on its
        # own has nothing to contest.
        def _set_plats(sub: list) -> set[str]:
            return {p for o in sub if _set_id(o) for p in platform_candidates(o.raw_data or {})}

        for sub in subs:
            mine = _set_plats(sub)
            contested = bool(mine) and any(other is not sub and (_set_plats(other) & mine) for other in subs)
            groups.append(
                {
                    "key": min(c.external_id for c in sub),
                    "members": sub,
                    "igdb_id": gid,
                    "norm": norm,
                    "contested": contested,
                }
            )
    return groups


def _platform_owner(members: list, platform: str):
    """Which record creates the entry for this platform.

    The trophy set covering it, if any -- with play or purchase evidence
    breaking a tie between SKUs of the same set. Otherwise the SKU actually
    bought for it. Otherwise whichever record offers it.
    """
    with_set = [m for m in members if _set_id(m) and platform in platform_candidates(m.raw_data or {})]
    if with_set:
        with_set.sort(key=lambda m: ("played" not in _cand_sources(m), "purchased" not in _cand_sources(m), m.external_id or ""))
        return with_set[0]
    bought = [m for m in members if purchased_platform(m.raw_data or {}) == platform]
    if bought:
        return bought[0]
    offering = [m for m in members if platform in platform_candidates(m.raw_data or {})]
    return offering[0] if offering else None


def _group_for(db: Session, user_id: int, key: str) -> dict | None:
    """The group containing the candidate with this external_id, over the
    user's pending queue. None when the key is not pending."""
    cands = (
        db.query(models.PsnReviewCandidate)
        .filter(
            models.PsnReviewCandidate.user_id == user_id,
            models.PsnReviewCandidate.kind.in_(_QUEUE_KINDS),
            models.PsnReviewCandidate.status == "pending",
        )
        .all()
    )
    for g in group_review_candidates(cands):
        if any(m.external_id == key for m in g["members"]):
            return g
    return None


def review_row_index(db: Session, user_id: int) -> list[dict]:
    """Every pending row reduced to what filtering and sorting need — no display
    rows built.

    The card view shows one row at a time out of ~570, but the page built all of
    them on every interaction to find the one it wanted. This is the ordered
    list the window is cut from: the total comes from len(), the position IS the
    index, and only the handful around it are built for real.

    Everything here is derivable from the candidate and its raw_data — the
    cross-play sorts are title, trophy progress and platform count — so it costs
    two queries and some pure Python rather than platform resolution, verdicts,
    sibling lookups and trophy tiers per row.
    """
    rows = (
        db.query(models.PsnReviewCandidate)
        .filter(
            models.PsnReviewCandidate.user_id == user_id,
            models.PsnReviewCandidate.kind.in_(_QUEUE_KINDS),
            models.PsnReviewCandidate.status == "pending",
        )
        .all()
    )
    # One light row per GROUP, using the same partition the builder uses, so the
    # position the card view holds refers to the same row the builder returns
    # for it (#212). Members with no platform options are dropped, and a group
    # left with none is skipped -- the builder does the same.
    out = []
    for g in group_review_candidates(rows):
        members = [m for m in g["members"] if platform_candidates(m.raw_data or {})]
        if not members:
            continue
        platforms: list[str] = []
        for m in members:
            for plat in platform_candidates(m.raw_data or {}):
                if plat not in platforms:
                    platforms.append(plat)
        out.append(
            {
                "key": g["key"],
                "name": _group_name(members),
                "platforms": platforms,
                "progress": max(((trophy_item_in(m.raw_data) or {}).get("trophyProgress") or 0) for m in members),
                "set_index": 1,
            }
        )
    return out


def _group_name(members: list) -> str:
    """The name a grouped row shows: a member carrying an IGDB proposal first,
    since that is the corrected one; otherwise the first member's title."""
    for m in members:
        if m.proposed_title and m.proposal_status in ("pending", "accepted"):
            return m.proposed_title
    return next((m.title for m in members if m.title), "") or ""


def page_counts(db: Session, user: models.User) -> dict:
    """The numbers the cards on the PSN page show -- and the Tools page's PSN
    review tile, so the two say the same thing. Counts, not rows: the review
    queue alone is 900 candidates and the page is rebuilt after every job."""
    games = (
        db.query(func.count(models.UserLibraryEntry.id))
        .join(models.GameRelease, models.UserLibraryEntry.release_id == models.GameRelease.id)
        .filter(models.UserLibraryEntry.user_id == user.id, models.GameRelease.source == "psn")
        .scalar()
        or 0
    )
    trophy_sets = (
        db.query(func.count(func.distinct(models.AchievementDefinition.set_id)))
        .filter(models.AchievementDefinition.source == "psn")
        .scalar()
        or 0
    )
    pending = db.query(models.PsnReviewCandidate).filter(
        models.PsnReviewCandidate.user_id == user.id, models.PsnReviewCandidate.status == "pending"
    )
    played_only = pending.filter(models.PsnReviewCandidate.kind == "played_only").count()
    last_added = pending.with_entities(func.max(models.PsnReviewCandidate.created_at)).scalar()
    if isinstance(last_added, str):
        last_added = datetime.datetime.fromisoformat(last_added)
    return {
        "psn_games": games,
        "psn_trophy_sets": trophy_sets,
        "import_review_count": count_pending_review_rows(db, user.id),
        "played_only_count": played_only,
        "review_last_added": last_added,
    }


def count_pending_review_rows(db: Session, user_id: int) -> int:
    """How many rows the queue would show, without building any of them.

    The tab badges refresh after every row action, and doing that by calling
    import_review_rows and taking len() meant rebuilding the whole queue —
    platform resolution, verdicts, sibling lookups and trophy tiers for 589
    rows — to produce one number, twice per click.

    Not a plain SQL COUNT: a candidate with no platform options is skipped by
    the builder, so counting rows in the table would overstate the badge.
    platform_candidates is pure and cheap, so the rule is applied here in
    Python over one query instead.
    """
    # One per group now (#212) -- the badge says how many DECISIONS are waiting,
    # and three records for Nioh 2 are one decision. Needs the candidates rather
    # than just raw_data, since grouping reads the IGDB proposal off the row.
    cands = (
        db.query(models.PsnReviewCandidate)
        .filter(
            models.PsnReviewCandidate.user_id == user_id,
            models.PsnReviewCandidate.kind.in_(_QUEUE_KINDS),
            models.PsnReviewCandidate.status == "pending",
        )
        .all()
    )
    return sum(1 for g in group_review_candidates(cands) if any(platform_candidates(m.raw_data or {}) for m in g["members"]))


def hero_video_for(hero_url: str | None) -> str | None:
    """SGDB's webm twin of an ANIMATED hero, or None for a still one.

    SGDB serves animated heroes as animated WebP. Chrome decodes those on a
    fast path; WKWebView decodes them frame by frame on the main thread, and an
    11MB hero (Beat Hazard Ultra's is 10,928,256 bytes) plays as a slideshow in
    the desktop shell while being fine in a browser. The same asset exists under
    hero_thumb as webm at roughly a third the size, and video goes through the
    media pipeline instead of image decode.

    Only .webp heroes are animated; stills are png/jpg and want a plain <img>.
    """
    if not hero_url or not hero_url.endswith(".webp") or "/hero/" not in hero_url:
        return None
    return hero_url.replace("/hero/", "/hero_thumb/").rsplit(".", 1)[0] + ".webm"


# IGDB's game_type, as a word for the review card. Only the ones a PSN row
# actually lands on; anything else shows no type rather than a number.
_IGDB_TYPE_LABELS = {
    0: "Main game",
    2: "Expansion",
    3: "Bundle",
    4: "Standalone expansion",
    6: "Episode",
    8: "Remake",
    9: "Remaster",
    10: "Expanded edition",
    11: "Port",
}


def _platinum_for(plats: dict, cand) -> dict | None:
    """The platinum of this row's trophy set, for display: its name and the
    description that often says which game this is ("Unlock all God of War®
    Trophies"). None when the set has no platinum -- most small PS3-era sets
    and every store-only row."""
    row = plats.get(_shown_set_id(cand))
    if row is None:
        return None
    return {"name": row.name, "description": row.description, "icon_url": row.icon_url}


def _igdb_facts(item: dict) -> dict | None:
    """What IGDB said about the match, for the card: the year and kind that
    tell an original from its remaster, and the slug that links out so the
    claim can be checked. Written by fill_review_proposals (#136)."""
    meta = (item or {}).get("igdbMeta") or {}
    if not meta:
        return None
    game_type = meta.get("game_type")
    return {
        "year": meta.get("year"),
        "type": _IGDB_TYPE_LABELS.get(game_type) if game_type is not None else None,
        "url": f"https://www.igdb.com/games/{meta['slug']}" if meta.get("slug") else None,
        # A bundle's games, as IGDB lists them (#235), each with its DLC.
        **_bundle_tree(meta.get("contains") or []),
    }


# IGDB game_types that are add-ons to a game rather than games: DLC,
# expansion, season, pack, update. A standalone expansion is a game.
_IGDB_ADDON_TYPES = {1, 2, 7, 13, 14}


def _bundle_tree(contains: list) -> dict:
    """A bundle's contents as games with their DLC under them, and the count
    for the expander ("3 games + 11 DLC").

    IGDB counts DLC as games, so a flat list made the Handsome Collection "14
    games". A DLC whose parent is in the bundle hangs under it, its name
    without the parent's prefix ("Borderlands 2: Tiny Tina's..." under
    Borderlands 2 reads "Tiny Tina's..."); one whose parent isn't stays at the
    top, flagged. Rows matched before the type was fetched stored bare names,
    which all read as games.
    """
    games: list[dict] = []
    by_id: dict = {}
    addons = []
    for c in contains:
        item = c if isinstance(c, dict) else {"name": c}
        if not item.get("name"):
            continue
        if item.get("game_type") in _IGDB_ADDON_TYPES:
            addons.append(item)
            continue
        node = {"name": item["name"], "dlc": [], "addon": False}
        games.append(node)
        if item.get("id"):
            by_id[item["id"]] = node
    for item in addons:
        parent = by_id.get(item.get("parent"))
        if parent:
            parent["dlc"].append(_without_prefix(item["name"], parent["name"]))
        else:
            games.append({"name": item["name"], "dlc": [], "addon": True})
    n_games = sum(not g["addon"] for g in games)
    n_dlc = len(addons)
    parts = []
    if n_games:
        parts.append(f"{n_games} game{'s' if n_games != 1 else ''}")
    if n_dlc:
        parts.append(f"{n_dlc} DLC")
    return {"contains": games, "contains_label": " + ".join(parts)}


def _without_prefix(name: str, parent: str) -> str:
    """A DLC's name without its game's, when it opens with it."""
    for sep in (": ", " - ", " – "):
        if name.startswith(parent + sep) and len(name) > len(parent + sep):
            return name[len(parent + sep) :]
    return name


def _could_be_same_game(a, b) -> bool:
    """Two same-named records are the same game unless IGDB identified both
    and disagrees."""
    return not (a.proposed_igdb_id and b.proposed_igdb_id and a.proposed_igdb_id != b.proposed_igdb_id)


def import_review_rows(db: Session, user_id: int, only_keys: list[str] | None = None) -> list[dict]:
    """Pending review rows — one per trophy set, one checkbox per platform.

    ONE queue. A row can be waiting on its platforms (cross_play), on its name
    (title_fix), or on both, and a row needing both must be decided once rather
    than chased through two lists (#180).

    A cross-play set covers several platforms and never says which you own, and
    cross-buy means the answer is usually ALL of them (Shovel Knight: Treasure
    Trove is a single PS3,PSVITA,PS4 set) — so platforms are checkboxes,
    pre-ticked with every platform in the set. Not filtered by hardware owned:
    one cross-buy purchase puts every version on the account whether or not the
    console was ever in the house. Narrowing comes from the two things that
    actually know something — a cross-buy exception (sold separately per
    platform) and an accepted IGDB proposal, which restricts to the platforms
    the game really shipped on. Unticking them all is the same as dismissing.

    **One row per trophy set, not per game.** Sony hands out several sets for
    one title — Crimsonland has NPWR06670 at 90% and NPWR06085 at 23%, both
    declaring the identical PS3,PSVITA,PS4 — and no field in any feed says
    which set covers which console. They are two real progress records wanting
    two library entries, so they are asked about separately and each row
    carries its trophy progress, the only thing that tells them apart.

    Confirming CREATES the entries, so a decided row leaves the list the way a
    merged pair leaves match review.
    """
    # ONE queue. A trophy set can need its name approved, its platforms chosen,
    # or BOTH — and a row needing both must be decided once, in one place.
    # Splitting them would mean a game required visiting two queues to import,
    # with no ordering guarantee between them (#180).
    #
    # Every status, one query: siblings and claimed_by below need decided rows
    # too, and the grouping needs the pending ones.
    all_cands = (
        db.query(models.PsnReviewCandidate)
        .filter(models.PsnReviewCandidate.user_id == user_id, models.PsnReviewCandidate.kind.in_(_QUEUE_KINDS))
        .all()
    )
    pending = [c for c in all_cands if c.status == "pending"]
    groups = group_review_candidates(pending)
    group_of = {m.external_id: g for g in groups for m in g["members"]}
    # Callers that want a FEW rows: the edit modal wants one, the card view a
    # window of five. Building all of them and discarding the rest cost ~5s on
    # a 589-row queue, because every row pays for platform resolution, a
    # verdict, sibling lookup and trophy tiers. Keys are GROUP keys (#212), so
    # a wanted key expands to every member of its group.
    if only_keys is not None:
        wanted = set(only_keys)
        candidates = [c for c in pending if group_of[c.external_id]["key"] in wanted]
    else:
        candidates = pending

    # Every platinum for the sets in play, in one query. Per-row lookups would
    # be ~900 of them for the list view, and the card view asks for five rows
    # at a time -- so this is scoped to the candidates actually being built.
    set_ids = [sid for sid in (_shown_set_id(c) for c in candidates) if sid]
    platinums = {
        d.set_id: d
        for d in (
            db.query(models.AchievementDefinition)
            .filter(
                models.AchievementDefinition.source == "psn",
                models.AchievementDefinition.tier == "platinum",
                models.AchievementDefinition.set_id.in_(set_ids),
            )
            .all()
            if set_ids
            else []
        )
    }

    # Siblings = every cross-play set sharing a normalized title, DECIDED ONES
    # INCLUDED. Two things need them:
    #
    #   1. "Set 1 of 2" has to keep saying 2 after one is confirmed, or the
    #      surviving row stops explaining why it looked like a duplicate.
    #   2. A platform a sibling already claimed is spoken for. Both Crimsonland
    #      sets declare the identical PS3,PSVITA,PS4 — nothing distinguishes
    #      them — so without this both could claim the same platform and
    #      _import_one would silently drop the second as a (game, platform)
    #      conflict. That's how the 90% set's data vanished and Vita ended up
    #      showing 23%.
    #
    # Scoped to EVERY queue kind, not just cross_play. It used to filter to
    # cross_play, which was fine while that was the only kind a multi-set title
    # could land in — but once the sync began holding every new title back as
    # title_fix, both of the things below silently stopped working: Big Sky
    # Infinity showed as two identical rows with nothing saying why, and the
    # claim guard stopped guarding.
    siblings: dict[str, list] = {}
    for cand in all_cands:
        # A row with no normalized name cannot be anyone's sibling. Bucketing
        # them all under "" made unrelated titles count as several sets for one
        # title, which suppresses their playtime as unattributable.
        norm = (cand.raw_data or {}).get("normalizedName")
        if not norm:
            continue
        siblings.setdefault(norm, []).append(cand)
    for group in siblings.values():
        group.sort(key=lambda c: c.external_id or "")

    claimed_by: dict[str, dict[str, str]] = {}
    for name, group in siblings.items():
        for pos, cand in enumerate(group):
            if cand.status == "pending":
                continue
            for platform in cand.chosen_platforms or []:
                claimed_by.setdefault(name, {})[platform] = f"set {pos + 1}"

    rows = []
    for cand in candidates:
        item = cand.raw_data or {}
        options = platform_candidates(item)
        if not options:
            continue
        name = item.get("normalizedName") or ""
        # Same name, but IGDB says two different games: "God of War" (2018)
        # and "God of War" (2009), "God of War III" and its Remastered -- the
        # normaliser folds the edition word away, and only the id tells them
        # apart. A sibling with no id of its own still counts, since nothing
        # says it is not this game.
        group = [c for c in siblings.get(name, []) if _could_be_same_game(c, cand)]
        # "Set n of m" counts DISTINCT TROPHY SETS. A store SKU beside a
        # trophy set is another record of the game, not another set -- Alan
        # Wake's PS4 purchase next to its confirmed PS5 set read "Set 1 of 2"
        # with a dash in the trophy column -- and two SKUs sharing one NPWR
        # are one set. Only Crimsonland's shape counts: two different lists
        # both claiming the same platforms. A row that is not a set gets no
        # chip (set_index 0).
        set_ids = list(dict.fromkeys(sid for sid in (_set_id(c) for c in group) if sid))
        sets_for_title = len(set_ids) or 1
        mine = _set_id(cand)
        set_index = set_ids.index(mine) + 1 if mine in set_ids else 0
        taken = {
            p: label
            for p, label in claimed_by.get(name, {}).items()
            if any(c.status != "pending" and p in (c.chosen_platforms or []) for c in group)
        }

        trusted = _trophy_hint_is_trustworthy(item, sets_for_title)
        minutes = played_minutes_by_platform(item) if trusted else {}
        if trusted:
            _resolved, reason, _confident = resolve_platform_choice(item)
        elif sets_for_title > 1:
            # Say what's known rather than quoting a play stat that may belong
            # to the other trophy set for the same game.
            reason = f"{sets_for_title} trophy sets for this title — PSN doesn't say which platform each covers"
        else:
            # NOT "PSN gives no platform" — every trophy set names its
            # platforms, and claiming otherwise invented a Sony failure that
            # does not exist. What is unknown is whether the PLAY RECORD
            # belongs to this set: it reached it on title alone.
            reason = "Matched by title only — playtime can't be attributed to this set"

        # A pending IGDB proposal NARROWS the choice to the platforms that game
        # actually shipped on. Shinovi Versus' trophy set claims PS3,PSVITA and
        # IGDB says Vita — the phantom PS3 vanishing is the correction, so
        # offering it anyway would be offering the bad data back.
        #
        # Rejecting restores the full set: the proposal was stored alongside
        # options, never over them.
        proposed_opts = [p for p in options if _platform_in_igdb_set(db, p, cand.proposed_platforms)]
        if cand.proposal_status in ("pending", "matched") and proposed_opts:
            options = proposed_opts

        # Default: EVERY platform the trophy set covers.
        #
        # Not filtered by hardware owned. A cross-buy purchase puts every
        # version on the account whether or not you ever had the console — the
        # PS3 copy of a PS3/PS4/Vita set is yours either way — so "do you own a
        # PS3" is the wrong question and answering it narrowed the pre-ticks
        # for no reason.
        #
        # Ambiguity is handled by the two mechanisms that actually know
        # something: a cross-buy EXCEPTION (sold separately per platform)
        # restricts to evidenced platforms below, and an accepted IGDB proposal
        # narrows the options to the platforms that game genuinely shipped on.
        default = list(options)
        # Never pre-tick a platform a sibling set already took. It stays
        # offered — you might know something the data doesn't — but choosing it
        # is now a deliberate override rather than the path of least resistance.
        default = [p for p in default if p not in taken] or [p for p in options if p not in taken]

        # ...unless the reference file knows this title breaks that assumption:
        # separate trophy lists (so this set covers ONE platform) or separate
        # purchases (so owning one implies nothing). Then only platforms with
        # actual play evidence are pre-ticked, and the row says why — a wrong
        # reference entry must be visible and correctable, never silent.
        exception = cross_buy_exception(item)
        if exception and exception["restricts"]:
            # Evidence here means an entitlement or play time on THAT platform —
            # a purchase names the SKU bought, which is the only per-platform
            # ownership signal left once a trophy set has overwritten the
            # platform string. Without it a bought-on-PS4 row pre-ticks nothing.
            bought = purchased_platform(item)
            default = [p for p in options if minutes.get(p) or p == bought]
            why = "Sold separately per platform"
            reason = f"{why} — {exception['notes']}" if exception["notes"] else f"{why} — tick only what you own"

        # The reason line has to answer "why is THIS row in front of me". It
        # only ever reported platform reasoning, so a media app read "Only one
        # platform on this trophy set" — true, and not remotely why it is here.
        # The queue became multi-kind; this text never did.
        if cand.kind == "media_app":
            reason = "Looks like a media app rather than a game"
        elif cand.kind == "igdb_link":
            # Already in the library — confirming UPDATES it rather than
            # creating anything, so the row must not read like a new import.
            reason = "Already in your library — confirming links it to IGDB"
        elif cand.kind == "title_fix" and len(options) <= 1:
            reason = "Confirming what this is before it lands in your library"

        # Sets only COMPETE when they claim the same platform. Big Sky Infinity
        # has two sets naming PS3 and PSVITA — distinct, so each is already
        # determined and there is nothing to warn about. Crimsonland has two
        # both declaring PS3,PSVITA,PS4, where nothing says which covers which
        # and picking wrong silently drops one as a (game, platform) conflict.
        # Warning on set_count alone cried wolf on every ordinary cross-gen
        # pair, which is most of them.
        contested = any(
            sib.external_id != cand.external_id and (set(options) & set(platform_candidates(sib.raw_data or {}))) for sib in group
        )

        verdict = review_verdict(cand, item)
        trophies = trophy_item_in(item) or item
        earned = trophies.get("earnedTrophies") or {}
        defined = trophies.get("trophies") or {}
        platinum = _platinum_for(platinums, cand)
        rows.append(
            {
                "key": cand.external_id,
                "external_id": cand.external_id,
                "name": cand.title,
                "reason": reason,
                # Shadow mode: what the sync would have done on its own.
                "verdict_auto": verdict["auto"],
                # SGDB grid first — PSN's own image is a square icon0.png, the
                # wrong shape for a review card's hero.
                "image": cand.thumbnail_url or (item.get("image") or {}).get("url") or item.get("trophyIconUrl"),
                # Card view shows a hero with the logo over it, like every other
                # review card. Falls back to the grid so a row whose hero fetch
                # failed still renders something rather than an empty box.
                "hero": cand.hero_url or cand.thumbnail_url or (item.get("image") or {}).get("url"),
                "hero_video": hero_video_for(cand.hero_url),
                "logo": cand.logo_url,
                "trophy_progress": trophies.get("trophyProgress"),
                "trophy_earned": sum(v or 0 for v in earned.values()),
                "trophy_defined": sum(v or 0 for v in defined.values()),
                # Per-tier, Sony's own order. The feed already carries this and
                # a summed chip threw it away — it's also the shape trophy
                # tracking (#136) needs, so surfacing it now is a step toward
                # that rather than decoration.
                "trophy_tiers": [
                    {"tier": tier, "earned": earned.get(tier) or 0, "defined": defined.get(tier) or 0}
                    for tier in ("platinum", "gold", "silver", "bronze")
                    if defined.get(tier)
                ],
                "trophy_last_updated": (trophies.get("trophyLastUpdated") or "")[:10],
                # The set's platinum (#136) and what IGDB said about the match
                # -- the two pieces of evidence for "which game is this".
                "platinum": platinum,
                "igdb": _igdb_facts(item),
                "set_index": set_index,
                "set_count": sets_for_title,
                "contested": contested,
                "last_played": (item.get("lastPlayed") or "")[:10] if trusted else "",
                "total_minutes": sum(minutes.values()),
                # One queue, two kinds of question: a row can be here for its
                # PLATFORMS (cross_play), its NAME (title_fix), or both, and
                # nothing else on the row tells them apart -- a name-only row
                # can have a single platform option exactly like a settled one.
                # Was a kind_is_title_fix boolean; the value itself is the same
                # information without pre-deciding which comparison matters.
                "kind": cand.kind,
                # ── IGDB name proposal (#180) ──────────────────────────────
                # "pending" = a suggestion to accept or reject.
                # "none"    = looked up and NOT identified. Still shown: an
                #             unidentified row kept invisible is exactly how
                #             "SF3: Online Edition" reached the library.
                "proposal_status": cand.proposal_status,
                "proposed_title": cand.proposed_title,
                "proposed_igdb_id": cand.proposed_igdb_id,
                "options": [
                    {"platform": p, "selected": p in default, "minutes": minutes.get(p, 0), "claimed_by": taken.get(p)} for p in options
                ],
            }
        )
    # Fold the per-record rows into one per game (#212). Each record's row was
    # built exactly as before -- platform narrowing, verdict, claims -- and the
    # fold only decides which record's answer is shown for which platform.
    by_key = {r["key"]: r for r in rows}
    merged = []
    for g in groups:
        member_rows = [by_key[m.external_id] for m in g["members"] if m.external_id in by_key]
        if member_rows:
            merged.append(_fold_group_rows(g, member_rows, by_key))
    merged.sort(key=lambda r: ((r["name"] or "").casefold(), r["set_index"]))
    return merged


def _fold_group_rows(g: dict, member_rows: list[dict], by_key: dict) -> dict:
    """One display row for a group, from its members' rows.

    A single-member group is its row, plus the two fields the templates read on
    every row now: members and sets. A multi-member group takes the primary's
    row and overrides what the group changes -- name from the member carrying
    the IGDB proposal, art from whichever has it, and the platform options as
    the union, each option copied from the record that OWNS that platform so
    the pre-tick, playtime and claim shown are the ones that will be used.
    """
    primary = next((r for r in member_rows if r["key"] == g["key"]), member_rows[0])
    row = dict(primary)
    row["key"] = g["key"]
    row["members"] = [r["key"] for r in member_rows]
    row["contested"] = bool(row.get("contested")) or g["contested"]
    if len(member_rows) == 1:
        # Same shape as a folded row, so nothing downstream branches on size.
        row["options"] = [{**o, "owner": row["key"]} for o in row["options"]]
        row["sets"] = []
        return row

    named = next((r for r in member_rows if r["proposed_title"] and r["proposal_status"] in ("pending", "accepted")), None)
    if named is not None:
        for k in ("name", "proposed_title", "proposed_igdb_id", "proposal_status", "igdb"):
            row[k] = named[k]
    elif not row.get("proposed_igdb_id"):
        # A member IGDB identified without a rename ("matched": its name is
        # already right) still identifies the group. Without this the row
        # showed the primary's "No IGDB match" -- THPS 1 + 2's PS5 record had
        # matched while its PS4 one hadn't -- though confirming attaches the id.
        matched = next((r for r in member_rows if r["proposal_status"] == "matched" and r["proposed_igdb_id"]), None)
        if matched is not None:
            for k in ("proposed_igdb_id", "proposal_status", "igdb"):
                row[k] = matched[k]
    # The row's own IGDB facts come from whichever member has any, so a group
    # whose primary was never matched still shows the year and the link.
    if not row.get("igdb"):
        row["igdb"] = next((r["igdb"] for r in member_rows if r.get("igdb")), None)
    for k in ("image", "hero", "hero_video", "logo"):
        row[k] = next((r[k] for r in member_rows if r.get(k)), None)

    options: dict[str, dict] = {}
    for r in member_rows:
        for o in r["options"]:
            plat = o["platform"]
            if plat in options:
                continue
            owner = _platform_owner(g["members"], plat)
            owner_key = owner.external_id if owner is not None else r["key"]
            src = by_key.get(owner_key) or r
            src_opt = next((x for x in src["options"] if x["platform"] == plat), o)
            options[plat] = {**src_opt, "owner": owner_key}
    rank = {p: i for i, p in enumerate(_PS_PLATFORM_RANK)}
    row["options"] = [options[p] for p in sorted(options, key=lambda p: rank.get(p, len(rank)))]

    # One line per record that owns a platform. Two SKUs of one set collapse
    # to one line; a cross-gen single set is one line listing both platforms;
    # Nioh 2's PS4 set and the PS5 Remastered set are two lines, which is the
    # whole point of showing them. A bare copy -- Runner2's PS4 purchase
    # beside its Vita set -- is a line too, showing "--": the row must not
    # let the neighbour's figures stand for a platform no set covers.
    sets = []
    for owner_key in dict.fromkeys(o["owner"] for o in row["options"]):
        orow = by_key.get(owner_key)
        if not orow:
            continue
        sets.append(
            {
                "key": owner_key,
                "platforms": [o["platform"] for o in row["options"] if o["owner"] == owner_key],
                "earned": orow["trophy_earned"],
                "defined": orow["trophy_defined"],
                "progress": orow["trophy_progress"],
                "tiers": orow["trophy_tiers"],
                "platinum": orow.get("platinum"),
            }
        )
    # One line per owner whenever there are several, dashes included: the
    # checkboxes stack one per platform on every such row, and the progress
    # column matches them line for line.
    row["sets"] = sets
    row["trophy_progress"] = max((r["trophy_progress"] or 0) for r in member_rows)
    row["total_minutes"] = sum(o.get("minutes") or 0 for o in row["options"])
    row["last_played"] = max((r["last_played"] or "" for r in member_rows), default="")
    row["set_index"], row["set_count"] = 1, 1
    row["reason"] = f"{len(member_rows)} PSN records for this game — one entry per platform you tick"
    return row


def review_thumbnail_gaps(db: Session, user_id: int) -> list[dict]:
    """Pending review rows with no art yet — {external_id, title} each.

    Fed to the SGDB placeholder fill. These rows have no library entry to
    borrow art from (entries exist only once a row is confirmed), which is
    exactly ImportCandidate's position — hence the same thumbnail_url column.
    """
    # Search the BEST name we hold, not Sony's. A sparse feed name is exactly
    # the case SGDB cannot resolve — "Batman" returns nothing usable — and it is
    # also exactly the case IGDB has already corrected on this row. Looking up
    # the raw name meant the rows most in need of art were the ones guaranteed
    # not to get any.
    rows = (
        db.query(models.PsnReviewCandidate)
        .filter(
            models.PsnReviewCandidate.user_id == user_id,
            models.PsnReviewCandidate.status == "pending",
        )
        .all()
    )
    gaps = []
    for c in rows:
        if not c.title:
            continue
        best = c.proposed_title or c.title
        year = _int_or_none(((c.raw_data or {}).get("igdbMeta") or {}).get("year"))
        # hero_url too: rows cached before the card used hero art have a
        # thumbnail but no hero, and would otherwise never be topped up.
        missing = c.thumbnail_url is None or c.hero_url is None
        # And art fetched under a name the row no longer has is wrong, not
        # merely stale — "Batman" art on a row that now reads "Batman: The
        # Telltale Series" is a different game's cover. Same for the year:
        # art picked before IGDB's year was known may be the other "God of
        # War" (#215).
        raw = c.raw_data or {}
        moved_on = raw.get("artForTitle") not in (None, best) or (year and raw.get("artForYear") != year)
        if missing or moved_on:
            gaps.append({"external_id": c.external_id, "title": best, "year": year})
    return gaps


def save_review_thumbnails(db: Session, user_id: int, art: dict[str, dict]) -> int:
    """Cache SGDB art onto the review rows. Values are {thumbnail_url, hero_url,
    logo_url} — the list view wants the grid, the card wants hero + logo."""
    if not art:
        return 0
    written = 0
    for cand in (
        db.query(models.PsnReviewCandidate)
        .filter(models.PsnReviewCandidate.user_id == user_id, models.PsnReviewCandidate.external_id.in_(list(art)))
        .all()
    ):
        row = art[cand.external_id]
        cand.thumbnail_url = row.get("thumbnail_url") or cand.thumbnail_url
        cand.hero_url = row.get("hero_url") or cand.hero_url
        cand.logo_url = row.get("logo_url") or cand.logo_url
        # Remember the name it was fetched under. A later lookup can rename the
        # row — "Batman" becomes "Batman: The Telltale Series" — and art found
        # for the old name is then confidently wrong, which is worse than none.
        cand.raw_data = {
            **(cand.raw_data or {}),
            "artForTitle": cand.proposed_title or cand.title,
            "artForYear": _int_or_none(((cand.raw_data or {}).get("igdbMeta") or {}).get("year")),
        }
        written += 1
    db.commit()
    return written


def review_pending_count(db: Session, user_id: int) -> int:
    """Decisions still waiting, across both queues.

    The review queue counts GROUPS (#212): three records for Nioh 2 are one
    decision, and a badge saying 3 would be back to the thing being fixed.
    Played-only rows are not grouped and count one each.
    """
    pending = (
        db.query(models.PsnReviewCandidate)
        .filter(models.PsnReviewCandidate.user_id == user_id, models.PsnReviewCandidate.status == "pending")
        .all()
    )
    queue = [c for c in pending if c.kind in _QUEUE_KINDS]
    other = len(pending) - len(queue)
    return len(group_review_candidates(queue)) + other


# The review queue holds two kinds and they act identically: a row can be
# waiting on its platforms, its name, or both (#180). Confirm/dismiss/reject
# must reach either, or the title_fix rows — the large majority — silently fail
# on click with "no longer in the queue".
_QUEUE_KINDS = ("cross_play", "title_fix", "media_app", "igdb_link")


def _pending_candidate(db: Session, user_id: int, key: str, kind: str | tuple[str, ...] = _QUEUE_KINDS):
    kinds = (kind,) if isinstance(kind, str) else kind
    return (
        db.query(models.PsnReviewCandidate)
        .filter(
            models.PsnReviewCandidate.user_id == user_id,
            models.PsnReviewCandidate.external_id == key,
            models.PsnReviewCandidate.kind.in_(kinds),
            models.PsnReviewCandidate.status == "pending",
        )
        .first()
    )


def rename_candidate(db: Session, user: models.User, key: str, title: str, igdb_id: int | None = None) -> dict:
    """Set the name a review row will be created under (#180).

    Stored as the proposal so confirm picks it up through the existing path —
    there is one place that decides the final name, not two.

    Marked "accepted" because a name the user typed is, by definition, decided.
    The igdb_id is dropped unless the typed name IS the suggestion: overruling
    the match means its metadata belongs to a different game.
    """
    cand = _pending_candidate(db, user.id, key)
    if cand is None:
        raise ValueError("That trophy set is not in the PSN review queue.")
    typed = (title or "").strip()
    if not typed:
        raise ValueError("A name is required.")
    # An id picked from the modal's IGDB search is a deliberate CORRECTION of the
    # automatic match and wins outright. Otherwise the existing id survives only
    # while the name still matches what it was for — a hand-typed name that
    # overrules the match must not keep metadata for a different game.
    if igdb_id is not None:
        cand.proposed_igdb_id = igdb_id
    else:
        keeps_id = bool(cand.proposed_igdb_id) and (
            titles.normalize_for_match(typed) == titles.normalize_for_match(cand.proposed_title or cand.title)
        )
        if not keeps_id:
            cand.proposed_igdb_id = None
    cand.proposed_title = None if titles.normalize_for_match(typed) == titles.normalize_for_match(cand.title) else typed
    cand.proposal_status = "accepted" if cand.proposed_title else ("matched" if cand.proposed_igdb_id else "none")
    db.commit()
    return {"name": cand.proposed_title or cand.title}


def reject_proposal(db: Session, user: models.User, key: str) -> dict:
    """Reject an IGDB suggestion — the row reverts to raw PSN data (#180).

    The whole match goes, not just the name. A lookup that got the name wrong
    has no claim to be right about the platforms it returned: a bad match for
    "閃乱カグラ SHINOVI VERSUS" could plausibly return some Shinobi title on
    PS3, and honouring its platform list would then map the row to the wrong
    name AND the wrong platform — worse than the trophy data we started with,
    and harder to spot because it looks authoritative.

    Lossless by construction: the proposal was only ever stored alongside the
    raw title and its original platform options, never applied over them.
    """
    cand = _pending_candidate(db, user.id, key)
    if cand is None:
        raise ValueError("That trophy set is not in the PSN review queue.")
    # The row is a group (#212) and the proposal being refused is shown from
    # whichever member carries it -- not necessarily the key's. Refusing it on
    # one member while another still held it would leave the row showing the
    # name that was just turned down. So every member's proposal goes; that is
    # what "this IGDB match is wrong for this game" means.
    group = _group_for(db, user.id, key) or {"members": [cand]}
    for m in group["members"]:
        m.proposed_title = None
        m.proposed_igdb_id = None
        m.proposed_platforms = None
        m.proposal_status = "rejected"
    db.commit()
    return {"name": cand.title}


class ConfirmCreatedNothing(Exception):
    """A confirm whose every ticked platform already holds this game (#235).
    The row stays in the queue; the caller says why."""


def confirm_entry_decision(
    db: Session,
    user: models.User,
    key: str,
    platforms: list[str],
    custom_title: str = "",
) -> dict:
    """Confirm one review row: create its entries and retire the row.

    The review IS the action — match review merges on click, import review
    confirms on click. An empty platform list is a real decision ("own it on
    nothing"), which is exactly what Dismiss sends.
    """
    cand = _pending_candidate(db, user.id, key)
    if cand is None:
        raise ValueError("That trophy set is not in the PSN review queue.")

    # An igdb_link row is ALREADY in the library — it imported cleanly and only
    # its identity is in question. Confirming attaches the id to the existing
    # entry; there is nothing to create, and creating would duplicate it (#180).
    if cand.kind == "igdb_link":
        chosen = cand.proposed_igdb_id
        rel = (
            db.query(models.GameRelease)
            .join(models.UserLibraryEntry, models.UserLibraryEntry.release_id == models.GameRelease.id)
            .filter(
                models.UserLibraryEntry.user_id == user.id,
                models.GameRelease.source == "psn",
                models.GameRelease.external_id == cand.external_id,
            )
            .first()
        )
        if rel is not None and rel.game is not None and chosen:
            rel.game.igdb_id = chosen
        cand.status = "confirmed"
        cand.proposal_status = "accepted"
        cand.reviewed_at = datetime.datetime.now(datetime.UTC)
        db.commit()
        return {"name": cand.title, "created": 0, "platforms": [], "siblings_stale": False}

    # The row is a GROUP (#212): every pending record for this game -- the
    # trophy set, the store SKU per platform, sometimes two SKUs for one set.
    # One decision covers them all, and each ticked platform's entry is created
    # from the record that owns that platform, so the trophy data, ids and store
    # link on the entry are that record's. A key that is not pending was caught
    # above; a group is never None here.
    group = _group_for(db, user.id, key) or {"members": [cand]}
    members = group["members"]

    # Name resolution, most specific first:
    #   1. a name typed in the review row — when Sony's trophy-set name AND the
    #      IGDB suggestion are both wrong, the fix belongs here. Otherwise the
    #      only route is accepting a name you know is bad to create the entry,
    #      then editing it in the library afterwards.
    #   2. the accepted IGDB suggestion
    #   3. Sony's own trophy-set name
    # Applied AT CREATION in every case, so a bad name is never written.
    #
    # The suggestion is read off whichever member carries it -- the row shows
    # that member's name, so it is the name being confirmed -- and off the ROW,
    # not off the request. This used to come from a use_proposed form field,
    # which stopped being sent the moment accept/reject became an inline
    # decision stored on the candidate, so every confirm silently fell back to
    # Sony's name while the card showed IGDB's. A proposal stands unless it was
    # turned down: reject_proposal nulls the title outright, and a re-refused
    # row keeps its title but carries "rejected", so both halves matter.
    typed = (custom_title or "").strip()
    proposer = next((m for m in members if m.proposed_title and m.proposal_status != "rejected"), None)
    accepted = proposer is not None
    matched = next((m for m in members if m.proposal_status == "matched" and m.proposed_igdb_id), None)
    same_as_proposed = proposer is not None and titles.normalize_for_match(typed) == titles.normalize_for_match(proposer.proposed_title)

    def _named(item: dict) -> dict:
        """The record's own data, under the name and id being confirmed."""
        item = dict(item)
        # A "matched" row has no rename to approve — IGDB knows the game and
        # our name is already right — but its id is the payload and must attach.
        if matched is not None and not typed:
            item["igdbId"] = matched.proposed_igdb_id
        if typed:
            item["displayName"] = typed
            item["name"] = typed
            # The id only travels with the name IGDB actually proposed. A typed
            # name is the user overruling the match, so claiming its id would
            # attach metadata for a game they just said this isn't.
            if same_as_proposed and proposer is not None:
                item["igdbId"] = proposer.proposed_igdb_id
        elif proposer is not None:
            item["displayName"] = proposer.proposed_title
            item["name"] = proposer.proposed_title
            item["igdbId"] = proposer.proposed_igdb_id
        # The id being attached is an IGDB bundle: the game is a collection
        # (#235), whatever its name says. Only when that id actually travels.
        source = proposer if accepted and (not typed or same_as_proposed) else (matched if not typed else None)
        if item.get("igdbId") and source is not None and ((source.raw_data or {}).get("igdbMeta") or {}).get("game_type") == _IGDB_BUNDLE:
            item["igdbBundle"] = True
        return item

    # Only platforms some record actually covers. A stale page can post
    # anything, and an entry on a platform Sony never listed is a wrong row
    # this function has no way to take back.
    allowed: set[str] = set()
    for m in members:
        allowed.update(platform_candidates(m.raw_data or {}))
    chosen = [p for p in platforms if p in allowed]

    created = 0
    owned: dict[str, list[str]] = {m.external_id: [] for m in members}
    # Records whose platform was already taken by this game. Nothing was made
    # for them, so they must not be marked done (#235): five Sam & Max episode
    # sets all resolve to the season's IGDB id, the first confirm takes PS3,
    # and the other four used to be marked confirmed while creating nothing.
    blocked: set[str] = set()
    for platform in chosen:
        platform_id = models.resolve_platform_id(db, platform)
        if platform_id is None:
            continue
        owner = _platform_owner(members, platform) or cand
        named = _named(owner.raw_data or {})
        result = _import_one(db, user, named, platform_id)
        if result == "conflict":
            blocked.add(owner.external_id)
            continue
        if result == "added":
            created += 1
        art_from = next((m for m in (owner, cand, *members) if m.thumbnail_url or m.hero_url or m.logo_url), None)
        if art_from is not None:
            _carry_review_art(db, user, art_from, named, platform_id)
        owned.setdefault(owner.external_id, []).append(platform)

    if blocked and not any(owned.values()):
        db.rollback()
        raise ConfirmCreatedNothing(cand.title)

    # Every member is decided by this one click. A record that created an entry
    # is confirmed with the platforms it created; one that owned nothing -- the
    # second SKU of a set, say -- is consumed rather than left asking again. A
    # record that was blocked stays in the queue.
    now = datetime.datetime.now(datetime.UTC)
    for m in members:
        mine = owned.get(m.external_id, [])
        if not mine and m.external_id in blocked:
            continue
        m.status = "confirmed" if mine else "dismissed"
        m.chosen_platforms = mine
        m.reviewed_at = now
    if accepted:
        proposer.proposal_status = "accepted"
    db.commit()

    # Sibling sets for the same title are already rendered, and their platform
    # options just changed — what this row claimed is no longer free. The caller
    # refreshes those rows rather than leaving them offering platforms that are
    # now spoken for -- by key, so the list can swap them where they sit
    # instead of re-rendering the whole queue and losing your place.
    name = ((cand.raw_data or {}).get("normalizedName") or "").strip()
    stale_keys: list[str] = []
    if name:
        pending = (
            db.query(models.PsnReviewCandidate)
            .filter(
                models.PsnReviewCandidate.user_id == user.id,
                models.PsnReviewCandidate.kind.in_(_QUEUE_KINDS),
                models.PsnReviewCandidate.status == "pending",
            )
            .all()
        )
        siblings = {c.external_id for c in pending if c.kind == "cross_play" and (c.raw_data or {}).get("normalizedName") == name}
        if siblings:
            stale_keys = [g["key"] for g in group_review_candidates(pending) if any(m.external_id in siblings for m in g["members"])]
    shown = proposer.proposed_title if accepted else cand.title
    return {
        "name": typed or shown,
        "created": created,
        "platforms": chosen,
        "siblings_stale": bool(stale_keys),
        "stale_keys": stale_keys,
    }


# Review-row art column -> the library's artwork type for it.
_REVIEW_ART_TYPES = (("thumbnail_url", "cover_h"), ("hero_url", "hero"), ("logo_url", "logo"))


def _carry_review_art(db: Session, user: models.User, cand, item: dict, platform_id: int) -> int:
    """Give a just-confirmed entry the SGDB art its review row already shows.

    The review queue fetches a grid, hero and logo for every row, under the
    IGDB-corrected name. Confirming used to drop all of it: the entry arrived
    in the library bare and waited for the next sync's artwork fill (after
    confirms that fill only ran once the whole queue was empty). Written as
    UserArtwork with source "sgdb", exactly what that fill writes, and never
    over art the entry already has. No vertical cover -- the queue doesn't
    fetch one -- so grid-v still comes from the pane or the fill.

    Returns the number of art rows written.
    """
    # Art fetched under a different name is a different game's art (#215's
    # "Batman" vs "Batman: The Telltale Series") -- worse than none.
    art_for = (cand.raw_data or {}).get("artForTitle")
    name = item.get("displayName") or item.get("name") or ""
    if art_for and titles.normalize_for_match(art_for) != titles.normalize_for_match(name):
        return 0
    db.flush()  # _import_one adds the entry without flushing; the app's sessions don't autoflush
    entry = (
        db.query(models.UserLibraryEntry)
        .join(models.GameRelease, models.UserLibraryEntry.release_id == models.GameRelease.id)
        .filter(
            models.UserLibraryEntry.user_id == user.id,
            models.GameRelease.source == "psn",
            models.GameRelease.external_id == external_id_for(item),
            models.GameRelease.platform_id == platform_id,
        )
        .first()
    )
    if entry is None:
        return 0
    have = {ua.artwork_type for ua in entry.user_artwork if ua.url}
    written = 0
    for column, art_type in _REVIEW_ART_TYPES:
        url = getattr(cand, column)
        if not url or art_type in have:
            continue
        # A row with no wide grid borrows its hero as the thumbnail; that crop
        # is fine for a review list, not as the entry's cover.
        if art_type == "cover_h" and url == cand.hero_url:
            continue
        db.add(models.UserArtwork(user_id=user.id, entry_id=entry.id, artwork_type=art_type, source="sgdb", url=url))
        written += 1
    return written


def dismiss_entry_decision(db: Session, user: models.User, key: str) -> dict:
    """Dismiss one review row — records "own it on nothing" so it stops asking,
    and creates nothing."""
    return confirm_entry_decision(db, user, key, [])


def _record_decision(db: Session, user_id: int, external_id: str, decision: dict) -> None:
    """Retire a played-only row with what was decided about it."""
    cand = (
        db.query(models.PsnReviewCandidate)
        .filter(
            models.PsnReviewCandidate.user_id == user_id,
            models.PsnReviewCandidate.external_id == external_id,
            models.PsnReviewCandidate.kind == "played_only",
        )
        .first()
    )
    if cand is None:
        raise ValueError("Played-only entry is not in the review queue.")
    cand.status = "dismissed" if decision.get("action") == "skipped" else "confirmed"
    # Reuses chosen_platforms as the decision record: for played-only the
    # answer is an action, not a platform list, and a second JSON column for
    # one variant is not worth a migration.
    cand.chosen_platforms = decision
    cand.reviewed_at = datetime.datetime.now(datetime.UTC)
    db.commit()


def _find_played_only(db: Session, user_id: int, external_id: str) -> dict | None:
    cand = (
        db.query(models.PsnReviewCandidate)
        .filter(
            models.PsnReviewCandidate.user_id == user_id,
            models.PsnReviewCandidate.external_id == external_id,
            models.PsnReviewCandidate.kind == "played_only",
        )
        .first()
    )
    return (cand.raw_data or {}) if cand else None


def import_played_only(db: Session, user: models.User, external_id: str) -> str:
    """User-clicked: import one played-only row as a library entry."""
    item = _find_played_only(db, user.id, external_id)
    if not item:
        raise ValueError("Played-only entry is not in the review queue.")
    platform_id = platform_for_item(db, item)
    if platform_id is None:
        raise ValueError("Cannot resolve a platform for this entry.")
    if _import_one(db, user, item, platform_id) != "conflict":
        cand = (
            db.query(models.PsnReviewCandidate)
            .filter(
                models.PsnReviewCandidate.user_id == user.id,
                models.PsnReviewCandidate.external_id == external_id,
                models.PsnReviewCandidate.kind == "played_only",
            )
            .first()
        )
        if cand is not None:
            _carry_review_art(db, user, cand, item, platform_id)
    db.commit()
    _record_decision(db, user.id, external_id, {"action": "imported"})
    return item.get("displayName") or item.get("name") or external_id


def skip_played_only(db: Session, user: models.User, external_id: str) -> None:
    """User-clicked: record a skip so the row stops asking."""
    _record_decision(db, user.id, external_id, {"action": "skipped"})


def attach_played_only(db: Session, user: models.User, external_id: str, entry_id: int) -> str:
    """User-clicked: attach a played-only row's play stats to an existing
    library entry (the DMC5-SE-on-disc case — activity row and the owned
    game wear different Sony names). Explicit user action, so mutating the
    chosen entry's play stats is the point."""
    item = _find_played_only(db, user.id, external_id)
    if not item:
        raise ValueError("Played-only entry is not in the review queue.")
    entry = (
        db.query(models.UserLibraryEntry).filter(models.UserLibraryEntry.id == entry_id, models.UserLibraryEntry.user_id == user.id).first()
    )
    if entry is None:
        raise ValueError("Library entry not found.")
    playtime = duration_to_minutes(item.get("playDuration"))
    last_played = _parse_played_at(item.get("lastPlayed"))
    if playtime is not None:
        entry.playtime_minutes = playtime
    if last_played is not None:
        entry.last_played_at = last_played
    release = entry.release
    raw = dict(release.raw_data or {})
    raw["psn_played"] = {
        k: item.get(k) for k in ("titleId", "playCount", "playDuration", "firstPlayed", "lastPlayed", "service", "category")
    }
    release.raw_data = raw
    db.commit()
    _record_decision(db, user.id, external_id, {"action": "attached", "entry_id": entry_id})
    game = release.game
    return game.display_name or game.title


# ─────────────────────────────────────────────────────────────────────────────
# IGDB title proposals for trophy-only entries (#180)
# ─────────────────────────────────────────────────────────────────────────────

# A trophy-only row's external_id is an npCommunicationId. Those rows have no
# store record behind them — the purchased feed can never return PS3/Vita/PSP
# entitlements (#181) — so their name comes from the trophy SET, and trophy set
# names are frequently localized, abbreviated, or missing a franchise prefix.
_TROPHY_ONLY_PREFIX = "NPWR"

# Latin letters/digits/punctuation. Used to pull the searchable run out of a
# mixed-script title: IGDB returns NOTHING for "閃乱カグラ SHINOVI VERSUS" but
# matches "SHINOVI VERSUS" exactly. Verified against the live API 2026-08-07.
_LATIN_RUN_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9 '&:!.\-]*")


def is_trophy_only(external_id: str | None) -> bool:
    """True for rows named after a trophy set rather than a store listing."""
    return bool(external_id) and str(external_id).upper().startswith(_TROPHY_ONLY_PREFIX)


def search_terms(title: str) -> list[str]:
    """Search terms to try for a title, most-specific first.

    The raw title first. Then, only if the title mixes scripts, its Latin run —
    because IGDB's search returns zero results for a mixed Japanese/Latin string
    and an exact hit for the Latin part alone. Splitting is free; romanizing the
    non-Latin run would need a transliteration dependency and buys nothing until
    a title turns up with no Latin run at all.
    """
    if not title:
        return []
    terms = [title.strip()]
    latin = " ".join(m.group(0).strip() for m in _LATIN_RUN_RE.finditer(title)).strip()
    # Only a fallback when it is genuinely a SUBSET — for a pure-Latin title the
    # run equals the title and retrying it would just repeat the same query.
    if latin and latin.casefold() != title.strip().casefold() and len(latin) >= 3:
        terms.append(latin)

    # Punctuation-spaced variant. Sony writes "NieR:Automata" with no space
    # after the colon, and IGDB's search returns ZERO results for that while
    # matching "NieR Automata" exactly — the words never get tokenized apart.
    # Cheap to add and it only fires when the title actually has punctuation
    # jammed against a word.
    spaced = re.sub(r"\s+", " ", re.sub(r"[^\w\s]", " ", title)).strip()
    if spaced and spaced.casefold() not in {t.strip().casefold() for t in terms} and len(spaced) >= 3:
        terms.append(spaced)

    # A number glued to the end of a word. Sony writes "LittleBigPlanet2" and
    # "Crysis2"; IGDB's search finds neither and finds "LittleBigPlanet 2" at
    # once. Trailing only -- a digit inside a word is part of the name
    # (Left4Dead), and a sequel number at the end is not.
    unglued = _TRAILING_DIGIT_RE.sub(r"\1 \2", title).strip()
    if unglued.casefold() not in {t.strip().casefold() for t in terms}:
        terms.append(unglued)
    return terms


_TRAILING_DIGIT_RE = re.compile(r"([A-Za-z])(\d+)$")


def igdb_platform_ids(db: Session, platform_tokens: list[str]) -> list[int]:
    """Trophy platform tokens ("PS3", "PSVITA") -> IGDB platform ids.

    Goes through resolve_platform_id and the platforms table's own igdb_id
    rather than matching names: the app's platform rows already carry IGDB ids
    (74 of 75; the exception is the Steam construct), so there is nothing to map.
    """
    out: list[int] = []
    for token in platform_tokens:
        pid = models.resolve_platform_id(db, token)
        if not pid:
            continue
        row_igdb = models.platform_index(db).igdb_by_id.get(pid)
        if row_igdb and row_igdb not in out:
            out.append(row_igdb)
            # Sony has no VR platform: a PSVR game's trophy set and purchase
            # both report PS4. IGDB DOES model it separately, so Moss
            # (platforms 165/390/163/…, no 48) was excluded from its own search
            # and the row got whatever else mentioned "moss" — "Where Moss
            # Grows". ASTRO BOT Rescue Mission came back unidentified the same
            # way. The filter is "any of", so widening only lets the real game
            # back in.
            for headset in _IGDB_VR_COMPANIONS.get(row_igdb, ()):
                if headset not in out:
                    out.append(headset)
    return out


# IGDB platform ids for the headsets Sony reports as the console they plug into.
_IGDB_VR_COMPANIONS = {
    48: (165,),  # PS4  -> PlayStation VR
    167: (390,),  # PS5 -> PlayStation VR2
}


# IGDB's own game_type. Authoritative where guessing from the title was not:
# a hand-rolled word list called "Devil May Cry HD Collection" a different
# product (right) and "Assassin's Creed Chronicles Trilogy Pack" one too
# (wrong), because both contain "collection"/"pack". IGDB just says which is a
# bundle.
_IGDB_MAIN_GAME = 0
# An episode of an episodic game. Resolves to its series via parent_game.
_IGDB_EPISODE = 6
# Things you buy on top of a game you already own, or that package several: not
# a better NAME for one trophy set. "Metal Gear Solid 4 Database" is type 1 and
# was outranking "Metal Gear Solid 4: Guns of the Patriots" purely because it
# added fewer words to the title.
_IGDB_NOT_A_GAME_ON_ITS_OWN = {1, 2, 3, 5, 7, 13, 14}
# Types that, WITH a version_parent, mean "the same game in a different box":
# main (a plain edition), bundle, port, pack. Collapse them onto the parent.
#
# Deliberately excludes expanded/expansion/standalone: those carry a
# version_parent too but are genuinely more game — Devil May Cry 5: Special
# Edition is `expanded` and must keep its own identity. Requiring `main` alone
# was too narrow, and let "Nier: Automata - Game of the Yorha Edition" (bundle),
# "Gone Home: Console Edition" (port) and "Nioh 2: The Complete Edition"
# (bundle) survive as proposed renames of the games they repackage.
_IGDB_REPACKAGED = {0, 3, 11, 13}
_IGDB_BUNDLE = 3

# The PSN search profile (#235). Left out of the IGDB query itself: DLC,
# expansion, mod, season, update -- never a match for anything Sony lists, and
# for "Cities: Skylines" on PS4 all ten results were DLC, so the game's own
# editions never made the window. Bundles and packs stay in: a purchase can BE
# a bundle (Amnesia Collection).
_PSN_EXCLUDED_TYPES = (1, 2, 5, 7, 14)
_PSN_SEARCH_WINDOW = 10

# A store name that leads with a brand the IGDB entry leaves off: "Disney Epic
# Mickey: Rebrushed" is "Epic Mickey: Rebrushed" on IGDB. Tried only when the
# full names find nothing, and accepted only when the brand is the sole
# difference -- not a general drop-the-first-word retry. Add brands as they
# turn up.
_BRAND_PREFIX_RE = re.compile(
    r"^\s*(?:disney\s*[•·/&]?\s*pixar|disney|marvel['’]?s|tom\s+clancy['’]?s|sid\s+meier['’]?s)\b[\s:\-–—]+(?=\S)",
    re.IGNORECASE,
)


def _is_same_game(searched: str, found: str) -> bool:
    """Is `found` a better NAME for `searched`, or a different thing entirely?

    Title-shape check only — what KIND of release it is now comes from IGDB's
    game_type, which is authoritative. This just stops an unrelated title
    sneaking through when IGDB's search reaches for something loosely similar.

    Accepted:
      * the same title once folded (differing only in punctuation/case)
      * the found title EXTENDS the searched one — "Senran Kagura: Shinovi
        Versus" for "SHINOVI VERSUS", "Grand Theft Auto IV" for "GTA IV"
    """
    a = titles.normalize_for_match(searched)
    b = titles.normalize_for_match(found)
    if not a or not b:
        return False
    if a == b or a.replace(" ", "") == b.replace(" ", ""):
        return True
    a_toks, b_toks = a.split(), b.split()
    # A numeral appended DIRECTLY after our title is a different installment,
    # not a fuller name for the same game: "Stealth Inc." -> "Stealth Inc 2: A
    # Game of Clones". Position is what distinguishes it from a franchise
    # prefix, which puts its numeral BEFORE our words — "Skyrim" -> "The Elder
    # Scrolls V: Skyrim" is the same game and must survive.
    if len(b_toks) > len(a_toks) and b_toks[: len(a_toks)] == a_toks and b_toks[len(a_toks)].isdigit():
        return False
    if set(a_toks).issubset(set(b_toks)):
        return True
    # The reverse: IGDB returned the CANONICAL name where ours was the
    # abbreviation ("GTA IV" -> "Grand Theft Auto IV"). Nothing to compare
    # token-wise, so require the numerals to agree at least.
    a_nums = [t for t in a_toks if t.isdigit()]
    b_nums = [t for t in b_toks if t.isdigit()]
    return bool(a_nums) and a_nums == b_nums


def _added_words(searched: str, found: str) -> int:
    """How many words `found` adds to `searched`, both ALREADY normalized.

    A ranking signal, not a similarity score. A canonical name is SUPPOSED to
    add words — "Call of Duty: Modern Warfare 2" for "Modern Warfare 2" — so
    scoring by overlap would punish the corrections we want. Used only to
    separate candidates of the same game_type.
    """
    return len(set(found.split()) - set(searched.split()))


def _collapse_edition(hit: dict) -> dict:
    """Fold an IGDB *edition* back onto the game it repackages (#180).

    IGDB has two parent links and they do not mean the same thing:

      version_parent + game_type main -> the same game in a different box.
        "Mass Effect: Andromeda - Super Deluxe Edition" IS Mass Effect:
        Andromeda, and the edition words are noise nobody wants in a library.

      parent_game -> derived but genuinely distinct. "Devil May Cry 5: Special
        Edition" (expanded) and "Ghost of Tsushima: Legends" (standalone
        expansion) are their own products and keep their own names and ids.

    Collapsing here rather than filtering means the rest of the matcher sees
    the parent, so an edition hit can exact-match a plain trophy title instead
    of being discarded. The old `version_parent = null` query filter could not
    make this distinction: it hid editions correctly but also hid DMC5SE, which
    is why that game reported "no IGDB match" while existing on IGDB.
    """
    parent = hit.get("version_parent")
    if hit.get("game_type") in _IGDB_REPACKAGED and isinstance(parent, dict) and parent.get("id") and parent.get("name"):
        return {
            **hit,
            "id": parent["id"],
            "name": parent["name"],
            # It now REPRESENTS the parent, so it takes the parent's nature. A
            # collapsed bundle that keeps game_type=bundle is then thrown out by
            # the not-a-game filter — the fold succeeds and the result is
            # discarded, which is worse than not folding at all. Same reason the
            # episode branch below inherits its series' type.
            "game_type": _IGDB_MAIN_GAME,
            "collapsed_from": hit.get("name"),
            "collapsed_from_id": hit.get("id"),
            # The edition's slug/date describe the edition, not the parent we
            # just became: the parent's own, when the search fetched them.
            **_parent_facts(parent),
        }

    # An EPISODE resolves to the series it belongs to. A concept page names the
    # current SKU, and for an episodic game that is episode one — searched
    # verbatim, IGDB returns only "Batman: The Telltale Series - Episode 1:
    # Realm of Shadows" and we would propose one chapter as the whole game.
    #
    # Following IGDB's own parent_game rather than stripping "Episode N" off
    # the string: the relationship is authoritative, and it cannot misfire on a
    # title where "Episode" is genuinely part of the name (Episode Gladiolus,
    # Episode Prologue). Verified on Telltale Batman episodes 1 and 5, both of
    # which point at the same series id.
    if hit.get("game_type") == _IGDB_EPISODE:
        series = hit.get("parent_game")
        if isinstance(series, dict) and series.get("id") and series.get("name"):
            return {
                **hit,
                "id": series["id"],
                "name": series["name"],
                # Inherit the parent's type so ranking treats the resolved hit
                # as the main game it now is, not as the episode it came from.
                "game_type": series.get("game_type", _IGDB_MAIN_GAME),
                "collapsed_from": hit.get("name"),
                "collapsed_from_id": hit.get("id"),
                **_parent_facts(series),
            }
    return hit


def _parent_facts(parent: dict) -> dict:
    """slug/released/year for a hit that now stands for its parent. The
    search fetches the parent's slug and date alongside its name; absent
    those (an older stub, a parent with no date), nothing rather than the
    edition's -- the card shows no link sooner than a link to the wrong
    record."""
    released = None
    ts = parent.get("first_release_date")
    if ts:
        released = datetime.datetime.fromtimestamp(ts, datetime.UTC).date().isoformat()
    return {"slug": parent.get("slug"), "released": released, "year": released[:4] if released else None}


# A platinum's description usually names the game -- "Unlock all God of War®
# Trophies" -- after some boilerplate about collecting everything. That name is
# worth having when Sony's own title is ambiguous: "God of War" on PS3 matches
# Ascension as readily as the game itself.
_PLAT_VERB = r"(?:unlock|collect|obtain|earn|acquire|gain|complete|finish)(?:ed|s)?"
_PLAT_LEAD_RE = re.compile(
    rf"^\W*{_PLAT_VERB}\b(?:\s+(?:all|every|each|the|other|of|them|available|\d+))*"
    r"\s*(?:trophies|trophy)?\s*(?:\b(?:in|for|from|of)\b\s+)?(?:the\s+)?",
    re.IGNORECASE,
)
_PLAT_TRAIL_RE = re.compile(r"\s*(?:trophies|trophy)\b\W*$", re.IGNORECASE)
# What follows the boilerplate is a sentence about you, not a title.
_PLAT_STOP_RE = re.compile(r"^(?:when|to|you|and|it|this|that|so|which|congratulations)\b", re.IGNORECASE)
_PLAT_GENERIC = {"game", "games", "the game", "this game", "story", "all"}


def platinum_game_name(description: str | None) -> str | None:
    """The game named by a platinum's description, if it names one.

    Strictly additive: the result is offered to IGDB as ANOTHER name the game
    might be known by, never as grounds to reject a match. Measured over 283
    platinums, 69 yield a name; as a veto the same text would have rejected
    four correct renames (Call of Duty: Modern Warfare 2, two Sly titles, a
    Director's Cut) to catch one wrong one.
    """
    if not description:
        return None
    # First sentence only: "Earn all Trophies in DARIUSBURST Chronicle
    # Saviours. Great work!" -- the congratulation is not part of the name.
    text = re.sub(r"[®™]", "", re.split(r"[.!?\n]", description.strip())[0])
    m = _PLAT_LEAD_RE.match(text)
    if not m or m.end() == 0:
        return None
    rest = _PLAT_TRAIL_RE.sub("", text[m.end() :]).strip(" .,:-—")
    if len(rest) < 3 or len(rest.split()) > 7 or _PLAT_STOP_RE.match(rest):
        return None
    # Still talking about trophies means it never reached a title.
    if re.search(r"\btroph", rest, re.IGNORECASE) or rest.casefold() in _PLAT_GENERIC:
        return None
    return rest


def platinum_name_for_set(db: Session, set_id: str | None) -> str | None:
    """platinum_game_name for a trophy set's platinum, if we have the set."""
    if not set_id:
        return None
    row = db.query(models.AchievementDefinition).filter_by(source="psn", set_id=set_id, tier="platinum").first()
    return platinum_game_name(row.description) if row else None


def _hit_meta(hit: dict) -> dict:
    """The parts of an IGDB hit the review card shows. Kept in the proposal
    payload rather than fetched again at render time -- the queue is ~900 rows
    and the card is rebuilt on every page."""
    return {
        "year": hit.get("year") or ((hit.get("released") or "")[:4] or None),
        "released": hit.get("released"),
        "game_type": hit.get("game_type"),
        "slug": hit.get("slug"),
        "platform_ids": hit.get("platform_ids") or [],
    }


def build_proposal(
    title: str,
    trophy_platforms: list[str],
    igdb_ids: list[int],
    search_fn,
    store_title: str = "",
    earned_before: str | None = None,
    also_known_as: str | None = None,
    allow_bundles: bool = False,
    page_size: int | None = None,
) -> dict | None:
    """Ask IGDB what this trophy set really is. Returns None when unsure.

    allow_bundles: a PURCHASE may be a bundle (#235) -- Sony saying you bought
    "Amnesia Collection" means the bundle is the right match. A trophy set
    always belongs to one game, so trophy-set rows keep refusing bundles.

    page_size: when a term's first page is full and holds nothing usable, ask
    search_fn for the next page (search_fn(term, ids, page=1)) before moving on.

    search_fn(term, platform_ids) -> [{id, name, platform_ids}], so the network
    call is injectable and this stays testable.

    Considers EVERY hit and takes the closest, rather than the first that
    passes. IGDB's relevance ranking is not identity: searching "ELDEN RING"
    returns "Elden Ring Nightreign" above the real game, and first-match logic
    proposed renaming the library entry to the spin-off. Scanning all hits also
    means an exact match anywhere in the results correctly yields NO proposal —
    the name is already right.

    Acceptance is platform OVERLAP, never equality. A trophy set claiming
    "PS3,PSVITA" against an IGDB entry listing only Vita is the NORMAL shape for
    that era, and the vanishing PS3 is the correction.

    No confident answer means no proposal. A row left raw is recoverable; a
    confident wrong rename looks authoritative and is not.

    earned_before: ISO date the trophies were last updated. A hit released
    after it is not this game, whatever its name looks like -- Sony's "God of
    War" set, completed January 2010, was proposed as God of War: Ascension,
    which came out in March 2013. Title search cannot see that; the date can.
    Vetoed hits fall through, so the right game further down the results still
    wins (#212).
    """
    if not igdb_ids:
        return None

    def _impossible(hit: dict) -> bool:
        rel = hit.get("released")
        return bool(earned_before and rel and rel > earned_before)

    def _refused(gtype) -> bool:
        return gtype in _IGDB_NOT_A_GAME_ON_ITS_OWN and not (allow_bundles and gtype == _IGDB_BUNDLE)

    # We may hold TWO names for the same game and neither is reliably better.
    # Sony's feed name can be uselessly sparse ("Batman") where the store page
    # names it properly ("Batman: The Telltale Series"); the store SKU can be
    # repurposed ("Ghost of Tsushima" -> a page titled "Ghost of Tsushima:
    # Legends") where the feed name is right. Picking a winner up front means
    # being wrong half the time, so both are offered to IGDB and IGDB arbitrates
    # — an exact match beats a near-miss, and a main game beats a derivative.
    ours = titles.normalize_for_match(title)
    ours_variants = {ours}
    if store_title and store_title.strip():
        ours_variants.add(titles.normalize_for_match(store_title))
    # A third name for the same game, from the platinum's description. It joins
    # the names we hold, so a hit matching it exactly wins the same way a hit
    # matching Sony's name does -- and is searched for, in case neither of the
    # other two finds the game at all.
    if also_known_as and also_known_as.strip():
        ours_variants.add(titles.normalize_for_match(also_known_as))
    best = None
    exact_best = None
    terms = search_terms(title) + (search_terms(store_title) if store_title.strip() else [])
    if also_known_as and also_known_as.strip():
        seen = {t.casefold() for t in terms}
        terms += [t for t in search_terms(also_known_as) if t.casefold() not in seen]
    for term in terms:
        page = 0
        while True:
            hits = (search_fn(term, igdb_ids) if page == 0 else search_fn(term, igdb_ids, page=page)) or []
            usable = 0
            for hit in hits:
                if _impossible(hit):
                    continue
                hit = _collapse_edition(hit)
                name = (hit.get("name") or "").strip()
                hit_ids = [p for p in (hit.get("platform_ids") or []) if p in igdb_ids]
                if not name or not hit_ids:
                    continue
                # A collapsed hit matched the search under its ORIGINAL name, and
                # the link to its parent is IGDB's own assertion rather than a
                # fuzzy guess. So both names count as "what this hit is".
                #
                # Without this, an episode resolved to its series is then REJECTED
                # for being shorter than the term that found it — the Telltale
                # Batman episode resolves to "Batman: The Telltale Series", fails
                # the similarity gate against the episode-length term, and the
                # dart-throw match for the sparse name "Batman" wins instead.
                matched_as = hit.get("collapsed_from") or name
                theirs = titles.normalize_for_match(name)
                theirs_variants = {theirs, titles.normalize_for_match(matched_as)}
                # The name we already have is right — found anywhere in the results,
                # not just in first place. NOT a dead end: the id is the whole
                # point. Discarding it here threw away the match for ~279 rows whose
                # only "problem" was already being correctly named, and reported
                # them as "not identified" — the opposite of what happened.
                spaceless_ours = {v.replace(" ", "") for v in ours_variants}
                if (theirs_variants & ours_variants) or ({t.replace(" ", "") for t in theirs_variants} & spaceless_ours):
                    # COLLECT, don't return. Several hits can match exactly, and the
                    # first one back is not necessarily the right one: "Ghost of
                    # Tsushima" (main game) and "Ghost of Tsushima: Legends"
                    # (standalone expansion) are both exact matches for a name we
                    # hold, and returning whichever IGDB listed first is how the
                    # spin-off wins. A main game beats a derivative; ties keep the
                    # earlier hit, so behaviour is stable when nothing distinguishes
                    # them.
                    # The ranked path below rejects these; an exact match must not
                    # be exempt, or a bundle that happens to match the store name
                    # wins before the check is ever reached. (A purchase may match
                    # a bundle -- allow_bundles.)
                    if _refused(hit.get("game_type")):
                        continue
                    usable += 1
                    rank = 0 if hit.get("game_type") == _IGDB_MAIN_GAME else 1
                    if exact_best is None or rank < exact_best[0]:
                        exact_best = (
                            rank,
                            hit.get("id"),
                            hit_ids,
                            term,
                            name,
                            hit.get("collapsed_from"),
                            hit.get("collapsed_from_id"),
                            _hit_meta(hit),
                        )
                    continue
                # One of our names is a name IGDB records for this game -- a
                # former title, usually. "Fall Guys: Ultimate Knockout" is that
                # for "Fall Guys", and the same-game gate below refuses a hit
                # shorter than the term, so this is the only way it matches.
                # IGDB asserting it, not a fuzzy guess, so it counts as exact
                # -- but ranks below any hit matching under its real name, so
                # a sparse name can't be claimed by some other game's alias.
                alt_names = {titles.normalize_for_match(a) for a in hit.get("alt_names") or []}
                if alt_names & ours_variants and not _refused(hit.get("game_type")):
                    usable += 1
                    if exact_best is None:
                        exact_best = (
                            2,
                            hit.get("id"),
                            hit_ids,
                            term,
                            name,
                            hit.get("collapsed_from"),
                            hit.get("collapsed_from_id"),
                            _hit_meta(hit),
                        )
                    continue
                if not _is_same_game(term, matched_as):
                    continue
                gtype = hit.get("game_type")
                # A DLC, bundle or pack is never a better name for a trophy set.
                if _refused(gtype):
                    continue
                usable += 1
                # Rank: a main game beats a remaster/port/expanded edition, and
                # within the same kind the fewest added words wins. This is what
                # picks "Guns of the Patriots" over the "Database" companion, and
                # the original "Marvel vs. Capcom 3" over "Ultimate".
                score = (0 if gtype == _IGDB_MAIN_GAME else 1, _added_words(titles.normalize_for_match(term), theirs))
                if best is None or score < best[0]:
                    best = (
                        score,
                        name,
                        hit.get("id"),
                        hit_ids,
                        term,
                        hit.get("collapsed_from"),
                        hit.get("collapsed_from_id"),
                        _hit_meta(hit),
                    )
            # One more page when this one was full and none of it was usable: the
            # right edition can sit just past the window (#235).
            if usable or not page_size or len(hits) < page_size or page >= 1:
                break
            page += 1
    # Nothing under any of our names: maybe the store name leads with a brand
    # IGDB leaves off. Accepted only when the brand is the only difference.
    if exact_best is None and best is None:
        branded = _brand_stripped_match([title, store_title, also_known_as or ""], igdb_ids, search_fn, _impossible, _refused)
        if branded is not None:
            return branded
    # An exact match still beats any ranked near-miss — the name we hold is
    # already right and the id is the payload.
    if exact_best is not None:
        _rank, igdb_id, hit_ids, term, name, folded, folded_id, meta = exact_best
        # An exact match on the STORE name is still a rename for us: the row is
        # held under Sony's feed name, and that sparse name is what the library
        # would otherwise show. Matching our own name proposes nothing.
        rename = None if titles.normalize_for_match(name) == ours else name
        return {
            "proposed_title": rename,
            "proposed_igdb_id": igdb_id,
            "proposed_platforms": hit_ids,
            "matched_term": term,
            "exact": True,
            # What IGDB says about the match, for the review card to show: a
            # year and a game type are how you tell an original from its
            # remaster, and the slug is the link that makes the claim checkable.
            "meta": meta,
            # Which IGDB entry was folded to get here, if any. "NieR: Automata"
            # via "Game of the Yorha Edition" is a different fact from matching
            # NieR: Automata outright — the edition is what you actually own,
            # and it is the record that survives Sony renaming a store page.
            "matched_via": {"name": folded, "igdb_id": folded_id} if folded else None,
        }
    if best is None:
        return None
    _score, name, igdb_id, hit_ids, term, folded, folded_id, meta = best
    return {
        "proposed_title": name,
        "proposed_igdb_id": igdb_id,
        "proposed_platforms": hit_ids,
        "matched_term": term,
        "matched_via": {"name": folded, "igdb_id": folded_id} if folded else None,
        "meta": meta,
    }


def _brand_stripped_match(names: list[str], igdb_ids: list[int], search_fn, impossible, refused) -> dict | None:
    """A match for a name once a leading brand is dropped (#235).

    "Disney Epic Mickey: Rebrushed" finds nothing; IGDB knows it as "Epic
    Mickey: Rebrushed". Each of our names that starts with a known brand is
    searched without it, and a hit counts only when it IS that remainder
    (punctuation, case and spacing aside) -- so the brand is the one
    difference. The result is a rename to IGDB's name, for approval like any
    other.
    """
    tried: set[str] = set()
    for name in names:
        m = _BRAND_PREFIX_RE.match(name or "")
        if not m:
            continue
        rest = name[m.end() :].strip()
        want = titles.normalize_for_match(rest).replace(" ", "")
        if not want or want in tried:
            continue
        tried.add(want)
        for hit in search_fn(rest, igdb_ids) or []:
            if impossible(hit):
                continue
            hit = _collapse_edition(hit)
            found = (hit.get("name") or "").strip()
            hit_ids = [p for p in (hit.get("platform_ids") or []) if p in igdb_ids]
            if not found or not hit_ids or refused(hit.get("game_type")):
                continue
            as_found = {titles.normalize_for_match(n).replace(" ", "") for n in (found, hit.get("collapsed_from") or found)}
            if want not in as_found:
                continue
            folded = hit.get("collapsed_from")
            return {
                "proposed_title": found,
                "proposed_igdb_id": hit.get("id"),
                "proposed_platforms": hit_ids,
                "matched_term": rest,
                "matched_via": {"name": folded, "igdb_id": hit.get("collapsed_from_id")} if folded else None,
                "meta": _hit_meta(hit),
            }
    return None


def _igdb_search_adapter(client_id: str, client_secret: str):
    """search_fn for build_proposal, bound to real IGDB credentials.

    Filters on platform in the query itself (`where platforms=(9,46)`). That is
    not a nicety: an unfiltered search for "Modern Warfare 2" returns the 2022
    PS4/PS5 game FIRST and the 2009 PS3 one second, so the top proposal would be
    the wrong game. With the filter, the wrong one is not returned at all.
    """
    from . import igdb

    def search(term: str, platform_ids: list[int], page: int = 0) -> list[dict]:
        # Ten, not five. build_proposal scans every hit and picks the closest,
        # so a wider window costs nothing in precision -- but a narrow one
        # costs the answer outright: "God of War" on PS3 returns Ascension
        # first and the 2009 HD remaster SEVENTH, and at five the right game
        # was never seen. The trophy-date veto then cleared the top five and
        # correctly proposed nothing, which is worse than useless when the
        # answer is two rows further down (#212).
        #
        # The PSN search profile (#235): the types the matcher would throw away
        # are left out of the query, so they can't fill the window -- and
        # build_proposal asks for page 1 when page 0 held nothing it could use.
        rows = igdb.search_games_on_platforms(
            client_id,
            client_secret,
            term,
            platform_ids,
            limit=_PSN_SEARCH_WINDOW,
            exclude_types=_PSN_EXCLUDED_TYPES,
            offset=page * _PSN_SEARCH_WINDOW,
        )
        return [
            {
                "id": r["id"],
                "name": r["name"],
                "platform_ids": r.get("platform_ids") or [],
                "game_type": r.get("game_type"),
                # BOTH parent links have to survive the reshape. Dropping them
                # here silently disabled _collapse_edition in production while
                # every test still passed, because tests hand-build hits with
                # the fields present. An edition never collapsed onto its game
                # and an episode never resolved to its series.
                "version_parent": r.get("version_parent"),
                "parent_game": r.get("parent_game"),
                # Same lesson: the trophy-date veto reads this, and a reshape
                # that dropped it would disable the veto with every test green.
                "released": r.get("released"),
                # Same lesson again: the review card links out by slug.
                "slug": r.get("slug"),
                # And again: build_proposal's alternative-name match reads it.
                "alt_names": r.get("alt_names") or [],
            }
            for r in rows
        ]

    return search


def _proposal_by_concept(user: models.User, item: dict, igdb_ids: list[int]) -> dict | None:
    """An exact proposal from the store concept id, when the row has one.

    IGDB records Sony's concept id -- the number in the store URL -- as an
    external id, so a store-backed row can be identified outright instead of
    searched for. No title fuzz, and none of the misses it produces. Only
    entitlement rows carry a concept id; trophy-only sets never do, so this is
    a first step, not a replacement for the search (#212).

    Same shape as build_proposal's result so everything downstream is shared.
    """
    from . import igdb

    concept = item.get("conceptId")
    if not concept or not igdb_ids or not (user.twitch_client_id and user.twitch_client_secret):
        return None
    try:
        hit = igdb.lookup_by_ps_concept(user.twitch_client_id, user.twitch_client_secret, concept)
    except Exception:
        _logger.exception("IGDB concept lookup failed for concept %s", concept)
        return None
    if not hit or not hit.get("name"):
        return None
    # The same fold the search path applies: an edition or port stands for
    # the game it repackages, so a store SKU and its trophy set -- found by
    # concept and by search -- land on the same id and group into one row.
    hit = _collapse_edition(hit)
    hit_ids = [p for p in (hit.get("platform_ids") or []) if p in igdb_ids]
    if not hit_ids:
        return None
    our_name = item.get("displayName") or item.get("name") or ""
    ours = titles.normalize_for_match(our_name)
    name = hit["name"].strip()
    folded = hit.get("collapsed_from")
    # A concept id is an identity link, but Sony's identities are not always
    # one game: "Uncharted: The Lost Legacy" is filed under Uncharted 4's
    # concept, and IGDB maps that concept to Uncharted 4 -- so the link
    # renamed a standalone expansion to the game it expands. The same gate
    # the search path applies: the hit must be a fuller name for OURS (or
    # for the store's), judged by the name it was found under when it was
    # folded onto a parent. A different game falls through to the search,
    # where the platinum's own words can speak.
    matched_as = folded or name
    store_name = item.get("storeTitle") or ""
    if not (_is_same_game(our_name, matched_as) or (store_name and _is_same_game(store_name, matched_as))):
        return None
    return {
        "proposed_title": None if titles.normalize_for_match(name) == ours else name,
        "proposed_igdb_id": hit["id"],
        "proposed_platforms": hit_ids,
        "matched_term": f"concept:{concept}",
        "exact": True,
        "matched_via": {"name": folded, "igdb_id": hit.get("collapsed_from_id")} if folded else None,
        # Same evidence the search path keeps; a store-backed row is the
        # common case, and it was the one arriving on the card with nothing.
        "meta": _hit_meta(hit),
    }


def _can_do_better_now(cand, item: dict) -> bool:
    """Has Sony handed us something since this row was decided? (#180)

    The upsert case. A game confirmed under a sparse name — "Batman" — gets no
    better until Sony gives us a way to look it up. Renewing PS+ puts the
    purchase back in the feed, which restores a productId, which unlocks a
    store name, which unlocks an IGDB match. The sync then genuinely wants to
    change something, so the row goes back in the queue as a proposed change
    rather than requiring the user to know a relink button exists.

    Deliberately narrow, because a queue that re-asks settled questions is
    worse than one that misses a few:
      - a DISMISSAL is an answer, not a gap. Dismissed rows stay dismissed.
      - a row that already carries an IGDB id is identified. Nothing to add.
      - only a store source we did NOT have before counts as new. Re-running a
        sync with the same data must never resurface anything.
    """
    if cand.status != "confirmed" or cand.proposed_igdb_id:
        return False
    raw = cand.raw_data or {}
    # Same keys the store lookup uses, or this silently stops noticing that
    # Sony can now identify something.
    had = bool(raw.get("productId") or raw.get("conceptId"))
    now = bool(item.get("productId") or item.get("conceptId"))
    return now and not had


def _reopen_for_better_data(cand, item: dict) -> None:
    """Put a decided row back in the queue, carrying its refusals forward.

    A name the user already turned down must survive being reopened, or the
    next lookup proposes it again and the rejection is silently undone.
    """
    refused = cand.proposed_title if cand.proposal_status == "rejected" else (cand.raw_data or {}).get("rejectedTitle")
    raw = dict(item)
    if refused:
        raw["rejectedTitle"] = refused
    cand.raw_data = raw
    cand.status = "pending"
    cand.proposal_status = None
    cand.proposed_title = None


def _store_title_for(cand, sleep: float = 1.0) -> str:
    """Sony's own store name for a review row, fetched once and cached (#180).

    This is the second name IGDB arbitrates against — the one that rescues a
    sparse feed name like "Batman". It is fetched HERE, during the sync, rather
    than by the store-metadata job, because that job works on library ENTRIES
    and these rows are not entries yet. Waiting until after import is what
    forced a correct-then-relink dance across three buttons.

    Cached on the row (including a cached miss) so a re-sync spends nothing.
    Transient failures are NOT cached, so a flaky fetch retries next time
    instead of permanently deciding this game has no store name. Rows with no
    productId — trophy-only generations, and anything that left the purchased
    feed when PS+ lapsed — simply have no store page to ask about.
    """
    raw = dict(cand.raw_data or {})
    if "storeTitle" in raw:
        return raw["storeTitle"] or ""
    product_id = raw.get("productId")
    # No productId means no purchase — a trophy-only generation, or a game that
    # dropped out of the purchased feed when PS+ lapsed. Those are exactly the
    # rows with the sparsest names, so falling back to the CONCEPT page is what
    # stops the neediest cases getting nothing. Sony's PS4 "Batman" has no
    # product but concept 221667 names it "Batman: The Telltale Series".
    concept_id = raw.get("conceptId")
    if not product_id and not concept_id:
        return ""
    try:
        if product_id:
            meta = psn_store.fetch_product(product_id)
        else:
            meta = psn_store.fetch_concept(concept_id)
        name = psn_store._clean_store_title(meta.get("name"))
    except psn_store.ProductNotFound:
        name = ""  # delisted: a real answer, worth caching
    except Exception:
        _logger.exception("PS Store lookup failed for %s", product_id or f"concept {concept_id}")
        return ""  # transient — leave uncached so a later sync retries
    raw["storeTitle"] = name
    cand.raw_data = raw
    if sleep:
        time.sleep(sleep)
    return name


# Bumped whenever the matcher changes what it would decide. A pending row
# whose proposal came from an older matcher is looked up again on the next
# sync, so an improvement reaches rows that were already asked about —
# otherwise the self-gating that makes re-syncs cheap also freezes every
# bad answer in place, and fixing them means hand-written SQL.
#
# 2: version_parent/parent_game classification, store+concept second name,
#    episodes resolved to their series.
# 3: bundles/ports collapse onto their parent too, exact matches are no longer
#    exempt from the not-a-game filter, punctuation-spaced search terms, and
#    PSVR games searched on the headset as well as the console.
# 4: the concept-id path, a ten-result window and the trophy-date veto -- all
#    of which shipped under #212 WITHOUT a bump, so no pending row had ever
#    been re-proposed with them (God of War's set, completed 2010, still read
#    "God of War: Ascension", a 2013 game, because the veto never ran and the
#    right hit was seventh). Plus the platinum's name as a third name for the
#    game, and IGDB's year/type/slug kept for the review card.
_PROPOSAL_VERSION = 4

# NOT a _PROPOSAL_VERSION bump, which would re-ask IGDB about every pending row:
# the search profile, bundle purchases and the brand retry (#235) can only turn
# a "no match" into a match, so only those rows are looked up again -- once,
# stamped with this.
# 2: IGDB's alternative names count as an exact match (Fall Guys, renamed from
#    "Fall Guys: Ultimate Knockout" when it went free to play).
_SEARCH_PROFILE = 2


def fill_review_proposals(db: Session, user: models.User, progress_callback=None, store_sleep: float = 1.0) -> dict:
    """Ask IGDB what each suspect trophy-set name really is (#180), phase 1.

    Operates on pending review CANDIDATES — rows the sync held back rather than
    imported. Nothing in the library is touched and nothing is renamed: the
    entry is created on confirm under whichever name the user approves.

    (Phase 2 — walking the existing PSN library to attach igdb_ids to entries
    that are already there — is #161 and is a button, not part of sync.)

    Self-gating: decided rows and rows already looked up are skipped, so a
    re-sync spends nothing on settled work.
    """
    if not (user.twitch_client_id and user.twitch_client_secret):
        return {"checked": 0, "proposed": 0, "no_match": 0, "errored": 0, "skipped_no_credentials": True}

    search = _igdb_search_adapter(user.twitch_client_id, user.twitch_client_secret)
    # Never looked up, OR looked up by an older matcher. The second half is what
    # lets an improvement reach rows that were already asked about: without it
    # the self-gating freezes every bad answer in place, and revisiting them
    # means hand-written SQL against the candidates table.
    #
    # Cheap to re-run because storeTitle survives the crawl refresh, so store
    # and concept pages are not fetched again.
    rows = [
        r
        for r in db.query(models.PsnReviewCandidate)
        .filter(
            models.PsnReviewCandidate.user_id == user.id,
            models.PsnReviewCandidate.status == "pending",
        )
        .all()
        if r.proposal_status is None
        or (r.raw_data or {}).get("proposalVersion") != _PROPOSAL_VERSION
        # Matched, but the card has nothing to show for it: the crawl once
        # dropped igdbMeta while keeping the version stamp. Self-healing.
        or (r.proposed_igdb_id and not (r.raw_data or {}).get("igdbMeta"))
        # Or the facts are a folded hit's from before the parent lookup: no
        # year and no slug, which a real record never lacks together.
        or (
            r.proposed_igdb_id
            and (r.raw_data or {}).get("igdbMeta")
            and not ((r.raw_data or {}).get("igdbMeta") or {}).get("slug")
            and not ((r.raw_data or {}).get("igdbMeta") or {}).get("year")
        )
        # Or a concept-id match that landed on a repackaging -- a bundle or a
        # port -- from before the concept path folded those onto their parent.
        or (
            (r.raw_data or {}).get("conceptId")
            and (((r.raw_data or {}).get("igdbMeta") or {}).get("game_type") in _IGDB_REPACKAGED - {_IGDB_MAIN_GAME})
        )
        # Or unidentified under a title the search ladder has since gained a
        # rung for ("LittleBigPlanet2"), so the new term reaches it without
        # re-asking about the other thousand rows.
        or (r.proposal_status == "none" and _TRAILING_DIGIT_RE.search(r.title or ""))
        # Or unidentified before the PSN search profile, bundle purchases and
        # the brand retry (#235). Once: the stamp below records it.
        or (r.proposal_status == "none" and (r.raw_data or {}).get("searchProfile") != _SEARCH_PROFILE)
        # Or a concept-id rename to a name that is not a fuller form of ours
        # -- the Lost Legacy shape -- from before the concept path had the
        # same-game gate.
        or (
            (r.raw_data or {}).get("conceptId")
            and r.proposed_title
            and not _is_same_game(r.title or "", r.proposed_title)
            and not _is_same_game((r.raw_data or {}).get("storeTitle") or "", r.proposed_title)
        )
    ]
    # EVERY pending row is looked up, not just trophy-only ones. This used to
    # filter to `is_trophy_only`, on the theory that a store-backed row "got its
    # name from a store listing and is fine as-is" — the same assumption the
    # PS4/PS5 import disproved (Ghost of Tsushima arriving as Legends, edition
    # suffixes, a bonus guide arriving as a game). With the sync now holding
    # store-backed rows back too, leaving that filter in place would queue them
    # and then never ask IGDB anything about them.

    out = {"checked": 0, "proposed": 0, "matched": 0, "no_match": 0, "errored": 0}
    for i, cand in enumerate(rows):
        if progress_callback:
            progress_callback(i, len(rows), cand.title)
        item = cand.raw_data or {}
        tokens = [t for t in str(item.get("platform") or item.get("trophyTitlePlatform") or "").split(",") if t.strip()]
        igdb_ids = igdb_platform_ids(db, tokens)
        out["checked"] += 1
        try:
            proposal = _proposal_by_concept(user, item, igdb_ids)
            if proposal is None:
                proposal = build_proposal(
                    cand.title,
                    tokens,
                    igdb_ids,
                    search,
                    store_title=_store_title_for(cand, store_sleep),
                    earned_before=(item.get("trophyLastUpdated") or "")[:10] or None,
                    # The platinum's own description, when the set is on file
                    # and it names a game (#136). Sony's "God of War" on PS3
                    # matches Ascension as readily as the game itself; the
                    # platinum says which one it is.
                    also_known_as=platinum_name_for_set(db, _set_id(cand)),
                    # A purchase may be a bundle; a trophy set never is (#235).
                    allow_bundles=_set_id(cand) is None,
                    page_size=_PSN_SEARCH_WINDOW,
                )
            if proposal and (proposal.get("meta") or {}).get("game_type") == _IGDB_BUNDLE:
                proposal["meta"] = {**proposal["meta"], "contains": _bundle_contents(user, proposal["proposed_igdb_id"])}
        except Exception:
            _logger.exception("IGDB proposal lookup failed for %s", cand.external_id)
            out["errored"] += 1
            continue
        if proposal:
            # Which IGDB entry was folded to reach this match, when one was.
            # Kept because the EDITION is what the user actually owns — "Game of
            # the Yorha Edition" bundles content the base game does not — and it
            # rides raw_data onto the library entry at confirm.
            if proposal.get("matched_via"):
                cand.raw_data = {**(cand.raw_data or {}), "matchedVia": proposal["matched_via"]}
            # What IGDB says about the match — year, kind, slug — for the review
            # card. In raw_data rather than columns: it is display evidence for
            # one decision, thrown away with the row when it is confirmed.
            cand.raw_data = {**(cand.raw_data or {}), "igdbMeta": proposal.get("meta") or None}
            cand.proposed_title = proposal["proposed_title"]
            cand.proposed_igdb_id = proposal["proposed_igdb_id"]
            cand.proposed_platforms = proposal["proposed_platforms"]
            # "matched" = IGDB knows this game and our name is already right, so
            # there is nothing to approve — but the id still attaches on confirm.
            # "pending" = a rename is being suggested and needs a decision.
            # "matched" means IGDB knows the game AND our name is already
            # right. An exact match can still yield a rename — Sony's
            # "BattleWorldsKronos" matches "Battle Worlds: Kronos" once
            # spacing is ignored — and calling that matched made the modal
            # say "the name is already right" while proposing to change it.
            if proposal.get("exact") and not proposal["proposed_title"]:
                cand.proposal_status = "matched"
                out["matched"] = out.get("matched", 0) + 1
            elif proposal["proposed_title"] and proposal["proposed_title"] == item.get("rejectedTitle"):
                # Already turned this exact name down. Re-asking it every sync
                # is how a queue becomes noise you learn to ignore — and then a
                # row reappearing stops meaning anything changed.
                cand.proposal_status = "rejected"
                out["re_refused"] = out.get("re_refused", 0) + 1
            else:
                cand.proposal_status = "pending"
                out["proposed"] += 1
        else:
            # "none" is distinct from NULL (never looked up), so a re-sync does
            # not pay for the same miss again. The row still shows in the queue —
            # an unidentified row kept invisible is the original problem.
            cand.proposal_status = "none"
            out["no_match"] += 1
        # Stamp what produced this answer, so a later matcher knows to redo it.
        cand.raw_data = {**(cand.raw_data or {}), "proposalVersion": _PROPOSAL_VERSION, "searchProfile": _SEARCH_PROFILE}
        db.commit()
        time.sleep(_PAGE_SLEEP_S)
    out["bundles_refreshed"] = _refresh_bundle_contents(db, user, exclude=set(map(id, rows)))
    return out


def _refresh_bundle_contents(db: Session, user: models.User, exclude: set) -> int:
    """Re-fetch the contents of matched bundles stored as bare names, from
    before the list carried each entry's type and parent (DLC counted as
    games). The list alone -- one call per bundle, not a re-proposal -- and
    once, since the refreshed list is no longer bare. `exclude` holds the rows
    the proposal pass just looked up, which fetched theirs already."""
    stale = [
        r
        for r in db.query(models.PsnReviewCandidate).filter_by(user_id=user.id, status="pending").all()
        if id(r) not in exclude
        and r.proposed_igdb_id
        and ((r.raw_data or {}).get("igdbMeta") or {}).get("game_type") == _IGDB_BUNDLE
        and any(isinstance(c, str) for c in (((r.raw_data or {}).get("igdbMeta") or {}).get("contains") or []))
    ]
    refreshed = 0
    for r in stale:
        contents = _bundle_contents(user, r.proposed_igdb_id)
        if not contents:
            continue
        raw = r.raw_data or {}
        r.raw_data = {**raw, "igdbMeta": {**(raw.get("igdbMeta") or {}), "contains": contents}}
        db.commit()
        refreshed += 1
        time.sleep(_PAGE_SLEEP_S)
    return refreshed


def _bundle_contents(user: models.User, bundle_id) -> list[dict]:
    """What IGDB says a matched bundle contains, for the review card (#235).
    Display only, so a failed lookup is an empty list, not a failed row."""
    from . import igdb

    if not (user.twitch_client_id and user.twitch_client_secret):
        return []
    try:
        return igdb.bundle_contents(user.twitch_client_id, user.twitch_client_secret, int(bundle_id))
    except Exception:
        _logger.exception("IGDB bundle contents lookup failed for %s", bundle_id)
        return []


def _platform_in_igdb_set(db: Session, token: str, igdb_ids: list | None) -> bool:
    """Is this Sony platform token one of the IGDB platform ids on a proposal?

    Goes through the platforms table's own igdb_id rather than comparing names —
    the rows already carry IGDB's ids, so there is nothing to map (#180).
    """
    if not igdb_ids:
        return False
    pid = models.resolve_platform_id(db, token)
    if not pid:
        return False
    # Straight off the session's platform index -- this used to be its own
    # SELECT, once per platform per row, on top of the resolve above (#196).
    igdb_id = models.platform_index(db).igdb_by_id.get(pid)
    if not igdb_id:
        return False
    # The headset counts as its console, or accepting a proposal would strike
    # out the only platform a VR game has: Moss is on IGDB 165 and not on 48,
    # while Sony reports the trophy set as PS4. Without this the picker empties
    # and confirming creates nothing.
    accepted = {igdb_id, *_IGDB_VR_COMPANIONS.get(igdb_id, ())}
    return bool(accepted & set(igdb_ids))


def link_igdb_ids(db: Session, user: models.User, progress_callback=None) -> dict:
    """Phase 2: attach an IGDB id to PSN entries already in the library (#180).

    Phase 1 handles trophy-only rows, which are held back and named on confirm.
    These are store-backed entries that imported directly — Sony's store name is
    fine, so there is nothing to rename, but without an id there is no metadata
    (#161) and the different-igdb_id match veto stays inert.

    A confident match attaches silently. An ambiguous one becomes a review row
    (kind="igdb_link") asking you to confirm which game it is, rather than
    guessing — same contract as everything else in that queue.

    Confident means IGDB returned a name that matches ours exactly once the
    titles are folded. Anything else is a judgement call: a wrong id attaches
    wrong metadata, which is quiet and only visible if you go looking.

    Self-gating on game.igdb_id and on an existing candidate, so a re-run costs
    nothing.
    """
    if not (user.twitch_client_id and user.twitch_client_secret):
        return {"checked": 0, "linked": 0, "queued": 0, "no_match": 0, "errored": 0, "skipped_no_credentials": True}

    search = _igdb_search_adapter(user.twitch_client_id, user.twitch_client_secret)
    releases = (
        db.query(models.GameRelease)
        .join(models.UserLibraryEntry, models.UserLibraryEntry.release_id == models.GameRelease.id)
        .join(models.Game, models.Game.id == models.GameRelease.game_id)
        .filter(
            models.UserLibraryEntry.user_id == user.id,
            models.GameRelease.source == "psn",
            models.Game.igdb_id.is_(None),
        )
        .all()
    )
    seen_ext: set[str | None] = {
        c.external_id for c in db.query(models.PsnReviewCandidate).filter(models.PsnReviewCandidate.user_id == user.id).all()
    }

    out = {"checked": 0, "linked": 0, "queued": 0, "no_match": 0, "errored": 0}
    for i, rel in enumerate(releases):
        if rel.external_id in seen_ext:
            continue
        title = (rel.game.display_name or rel.game.title) if rel.game else ""
        if not title:
            continue
        if progress_callback:
            progress_callback(i, len(releases), title)
        item = rel.raw_data or {}
        tokens = [t for t in str(item.get("platform") or "").split(",") if t.strip()]
        igdb_ids = igdb_platform_ids(db, tokens)
        out["checked"] += 1
        try:
            hits = search(title, igdb_ids) if igdb_ids else []
        except Exception:
            _logger.exception("IGDB link lookup failed for %s", rel.external_id)
            out["errored"] += 1
            continue

        ours = titles.normalize_for_match(title).replace(" ", "")
        exact = [
            h
            for h in hits
            if titles.normalize_for_match(h.get("name") or "").replace(" ", "") == ours
            and h.get("game_type") not in _IGDB_NOT_A_GAME_ON_ITS_OWN
        ]
        if len(exact) == 1:
            rel.game.igdb_id = exact[0]["id"]
            out["linked"] += 1
            db.commit()
            time.sleep(_PAGE_SLEEP_S)
            continue

        best = next((h for h in hits if h.get("game_type") not in _IGDB_NOT_A_GAME_ON_ITS_OWN), None)
        if not best:
            out["no_match"] += 1
            db.commit()
            time.sleep(_PAGE_SLEEP_S)
            continue

        # Ambiguous — several exact matches, or the closest is only a near miss.
        # Ask rather than guess.
        db.add(
            models.PsnReviewCandidate(
                user_id=user.id,
                external_id=rel.external_id,
                title=title,
                kind="igdb_link",
                status="pending",
                proposed_title=None,
                proposed_igdb_id=best["id"],
                proposed_platforms=[p for p in (best.get("platform_ids") or []) if p in igdb_ids],
                proposal_status="pending",
                raw_data=item or None,
            )
        )
        seen_ext.add(rel.external_id)
        out["queued"] += 1
        db.commit()
        time.sleep(_PAGE_SLEEP_S)
    return out
