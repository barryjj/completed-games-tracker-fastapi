"""IGDB / Twitch API integration.

Authentication uses the Twitch Client Credentials flow — no user login required.
The access token is fetched on demand and cached in-process (expires after 1 hour;
we re-fetch when the cache is stale rather than implementing refresh tokens since
client credentials tokens are cheap to replace).

Public API surface:
  get_token(client_id, client_secret)  → bearer token string (cached)
  search_games(client_id, secret, query, limit) → list of game dicts
  fetch_cover_url(client_id, secret, igdb_game_id) → cover URL or None
  save_igdb_cover(db, entry, igdb_game_id, client_id, secret) → GameArtwork or None
  fetch_game_details(client_id, secret, igdb_game_id) → metadata dict
  save_igdb_metadata(db, release, igdb_game_id, client_id, secret) → None
"""

import datetime
import logging

import httpx

from . import models

logger = logging.getLogger(__name__)

_TWITCH_TOKEN_URL = "https://id.twitch.tv/oauth2/token"
_IGDB_BASE = "https://api.igdb.com/v4"

# In-process token cache keyed by (client_id, client_secret).
# Each entry: {"token": str, "expires_at": datetime}
_token_cache: dict[tuple[str, str], dict] = {}

# Buffer: treat the token as expired 60s before Twitch says it is, to avoid
# racing the clock between the cache check and the actual API call.
_EXPIRY_BUFFER_SECONDS = 60


# ---------------------------------------------------------------------------
# Token management
# ---------------------------------------------------------------------------


def get_token(client_id: str, client_secret: str) -> str:
    """Return a valid Twitch bearer token, fetching a new one if needed."""
    key = (client_id, client_secret)
    cached = _token_cache.get(key)
    now = datetime.datetime.now(datetime.UTC)
    if cached and cached["expires_at"] > now:
        return cached["token"]

    resp = httpx.post(
        _TWITCH_TOKEN_URL,
        params={
            "client_id": client_id,
            "client_secret": client_secret,
            "grant_type": "client_credentials",
        },
        timeout=10,
    )
    resp.raise_for_status()
    data = resp.json()
    token = data["access_token"]
    expires_in = data.get("expires_in", 3600)
    expires_at = now + datetime.timedelta(seconds=expires_in - _EXPIRY_BUFFER_SECONDS)
    _token_cache[key] = {"token": token, "expires_at": expires_at}
    logger.debug("IGDB: fetched new Twitch token (expires in %ds)", expires_in)
    return token


def _igdb_headers(client_id: str, token: str) -> dict:
    return {
        "Client-ID": client_id,
        "Authorization": f"Bearer {token}",
    }


# ---------------------------------------------------------------------------
# Game search
# ---------------------------------------------------------------------------


def search_games(
    client_id: str,
    client_secret: str,
    query: str,
    limit: int = 10,
) -> list[dict]:
    """Search IGDB for games matching `query`.

    Returns a list of dicts with keys: id, name, cover_url, platforms, year.
    Results are sorted by IGDB's relevance score.
    """
    token = get_token(client_id, client_secret)
    body = (
        f'search "{query}"; '
        f"fields id, name, cover.url, platforms.name, first_release_date, version_parent; "
        f"where version_parent = null; "  # exclude regional/hardware variants from search
        f"limit {limit};"
    )
    resp = httpx.post(
        f"{_IGDB_BASE}/games",
        headers=_igdb_headers(client_id, token),
        content=body,
        timeout=10,
    )
    resp.raise_for_status()
    games = resp.json()

    results = []
    for g in games:
        cover_url = None
        raw_cover = g.get("cover")
        if raw_cover and raw_cover.get("url"):
            # IGDB returns protocol-relative URLs like //images.igdb.com/...
            # and thumbnail sizes. We want the full 720p cover (t_cover_big).
            cover_url = _igdb_image_url(raw_cover["url"], "t_cover_big")

        year = None
        ts = g.get("first_release_date")
        if ts:
            year = datetime.datetime.fromtimestamp(ts, tz=datetime.UTC).year

        platforms = [p["name"] for p in (g.get("platforms") or [])]

        results.append(
            {
                "id": g["id"],
                "name": g["name"],
                "cover_url": cover_url,
                "platforms": platforms,
                "year": year,
            }
        )
    return results


# IGDB's name for the source whose uid is Sony's store concept id -- the
# number in store.playstation.com/concept/232977. Verified 2026-09-13: the
# Castlevania Requiem record carries exactly that uid under this source, and a
# reverse lookup on a concept id from the live queue returned the right game.
_PS_STORE_SOURCE = "Playstation Store US"


def lookup_by_ps_concept(client_id: str, client_secret: str, concept_id: str | int) -> dict | None:
    """The IGDB game for a PlayStation Store concept id, or None.

    An identity link, not a search: no title fuzz, no relevance ranking. Only
    store-backed rows carry a concept id -- trophy-only sets never do, and IGDB
    has never seen an NPWR id -- so this covers entitlements exactly and PS3-era
    trophy sets not at all.

    Returns the same shape as a search hit so the proposer can use it in place
    of one.
    """
    token = get_token(client_id, client_secret)
    body = (
        f"fields game.id, game.name, game.slug, game.platforms, game.first_release_date, game.game_type, "
        f"game.version_parent.name, game.version_parent.slug, game.version_parent.first_release_date, "
        f"game.parent_game.name, game.parent_game.slug, game.parent_game.first_release_date, game.parent_game.game_type, "
        f"external_game_source.name; "
        f'where uid = "{int(concept_id)}" & external_game_source.name = "{_PS_STORE_SOURCE}"; limit 1;'
    )
    resp = httpx.post(f"{_IGDB_BASE}/external_games", headers=_igdb_headers(client_id, token), content=body, timeout=15)
    resp.raise_for_status()
    rows = resp.json()
    if not rows or not rows[0].get("game"):
        return None
    g = rows[0]["game"]
    released = None
    if g.get("first_release_date"):
        released = datetime.datetime.fromtimestamp(g["first_release_date"], datetime.UTC).date().isoformat()
    return {
        "id": g.get("id"),
        "name": g.get("name"),
        "slug": g.get("slug"),
        "platform_ids": g.get("platforms") or [],
        "year": int(released[:4]) if released else None,
        "released": released,
        "game_type": g.get("game_type"),
        # The parent links, so the concept path can fold an edition onto the
        # game it repackages the way the search path does. Without them the
        # two paths disagreed about the same game: the store SKU "Gone Home:
        # Console Edition" stayed the port while its trophy set, found by
        # search, collapsed to Gone Home -- two rows for one PS4 game.
        "version_parent": g.get("version_parent"),
        "parent_game": g.get("parent_game"),
    }


def search_games_on_platforms(
    client_id: str,
    client_secret: str,
    query: str,
    platform_ids: list[int],
    limit: int = 5,
    exclude_types: tuple[int, ...] = (),
    offset: int = 0,
) -> list[dict]:
    """Search IGDB restricted to specific platforms (#180).

    exclude_types: game_type values left out by the query itself, so they
    don't use up the window (#235). "Cities: Skylines" on PS4 returned ten
    DLC and no game; with DLC/expansions/mods/seasons/updates excluded the
    PS4 edition comes back. offset: for fetching the next page of the same
    search.

    Apicalypse reads `where platforms=(9,46);` as "any of", which is the
    overlap semantics PSN trophy sets need — a set claiming PS3,PSVITA against
    an IGDB entry listing only Vita is the normal shape for that era.

    The filter is load-bearing, not a refinement. Unfiltered, "Modern Warfare 2"
    returns the 2022 PS4/PS5 game FIRST and the 2009 PS3 one second, so the top
    hit would be the wrong game entirely. Filtered to PS3, the 2022 entry is not
    returned at all.

    Returns {id, name, platform_ids, year} — platform_ids rather than names,
    since the caller intersects against ids it already resolved.
    """
    if not platform_ids:
        return []
    token = get_token(client_id, client_secret)
    ids = ",".join(str(int(p)) for p in platform_ids)
    where = f"platforms=({ids})"
    if exclude_types:
        where += f" & game_type != ({','.join(str(int(t)) for t in exclude_types)})"
    body = (
        f'search "{query}"; '
        f"fields id, name, slug, platforms, first_release_date, game_type, "
        f"version_parent.name, version_parent.slug, version_parent.first_release_date, "
        f"parent_game.name, parent_game.slug, parent_game.first_release_date, parent_game.game_type, "
        f"alternative_names.name; "
        f"where {where}; "
        f"limit {limit};" + (f" offset {int(offset)};" if offset else "")
    )
    resp = httpx.post(
        f"{_IGDB_BASE}/games",
        headers=_igdb_headers(client_id, token),
        content=body,
        timeout=15,
    )
    resp.raise_for_status()
    out = []
    for g in resp.json():
        year = None
        released = None
        if g.get("first_release_date"):
            dt = datetime.datetime.fromtimestamp(g["first_release_date"], datetime.UTC)
            year, released = dt.year, dt.date().isoformat()
        out.append(
            {
                "id": g.get("id"),
                "name": g.get("name"),
                # igdb.com/games/<slug> -- the only way to link a match out to
                # the record it came from, so a proposal can be checked rather
                # than taken on trust.
                "slug": g.get("slug"),
                "platform_ids": g.get("platforms") or [],
                "year": year,
                # ISO date. A trophy set completed in January 2010 cannot be a
                # game released in March 2013, and the year alone cannot see a
                # release in December against trophies from that January.
                "released": released,
                # IGDB's own classification — 0 main game, 1 dlc/addon, 3 bundle,
                # 9 remaster, 10 expanded, 11 port. Authoritative where guessing
                # from the title is not (#180).
                "game_type": g.get("game_type"),
                # IGDB has TWO parent links and they mean different things.
                # version_parent is a repackaging of the same game ("Super
                # Deluxe Edition"); parent_game is derived-but-distinct content
                # ("Legends", "Director's Cut"). We used to filter
                # `version_parent = null`, which hid editions (right) but also
                # hid Devil May Cry 5: Special Edition, making it unfindable,
                # while leaving parent_game rows like Ghost of Tsushima:
                # Legends to out-rank the game they derive from. Both are
                # returned now and classified by the caller.
                "version_parent": g.get("version_parent"),
                "parent_game": g.get("parent_game"),
                # Other names IGDB records for this game -- a former title
                # ("Fall Guys: Ultimate Knockout" before it went free to play),
                # a regional one. IGDB's own assertion of identity, which is
                # what lets a store name match a game renamed since.
                "alt_names": [a["name"] for a in (g.get("alternative_names") or []) if isinstance(a, dict) and a.get("name")],
            }
        )
    return out


def bundle_contents(client_id: str, client_secret: str, bundle_id: int, limit: int = 100) -> list[dict]:
    """What IGDB lists as part of a bundle (#235): id, name, game_type and
    parent_game id of each.

    IGDB records the link on the GAME (its `bundles` field names the bundles
    it's sold in), not on the bundle, so this asks for the games pointing at
    it. Oldest first, which is usually the series order. DLC are "games" to
    IGDB too -- the Handsome Collection is 3 games and 11 DLC -- so the type
    and parent come along for the review card to tell them apart.
    """
    token = get_token(client_id, client_secret)
    body = (
        f"fields name, first_release_date, game_type, parent_game; where bundles = ({int(bundle_id)}); "
        f"sort first_release_date asc; limit {int(limit)};"
    )
    resp = httpx.post(f"{_IGDB_BASE}/games", headers=_igdb_headers(client_id, token), content=body, timeout=15)
    resp.raise_for_status()
    return [
        {"id": g.get("id"), "name": g["name"], "game_type": g.get("game_type"), "parent": g.get("parent_game")}
        for g in resp.json()
        if g.get("name")
    ]


def _igdb_image_url(raw_url: str, size: str) -> str:
    """Convert an IGDB image URL to the requested size variant.

    IGDB returns URLs like //images.igdb.com/igdb/image/upload/t_thumb/co1234.jpg.
    We replace the size slug and ensure https://.
    """
    url = raw_url.lstrip("/")
    if not url.startswith("http"):
        url = "https://" + url
    # Replace whatever size slug IGDB gave us with the one we want.
    import re

    url = re.sub(r"/t_[^/]+/", f"/{size}/", url)
    return url


# ---------------------------------------------------------------------------
# Direct game lookup (by ID)
# ---------------------------------------------------------------------------


def fetch_game_brief(
    client_id: str,
    client_secret: str,
    igdb_game_id: int,
) -> dict | None:
    """Fetch name/cover/platforms for a single game by IGDB ID.

    Returns a dict with the same shape as each item in search_games results:
    {id, name, cover_url, platforms, year}.  Returns None if not found.
    Used by the "paste ID → Lookup" flow so users can confirm a game before linking.
    """
    token = get_token(client_id, client_secret)
    body = f"fields id, name, cover.url, platforms.name, first_release_date; where id = {igdb_game_id}; limit 1;"
    resp = httpx.post(
        f"{_IGDB_BASE}/games",
        headers=_igdb_headers(client_id, token),
        content=body,
        timeout=10,
    )
    resp.raise_for_status()
    games = resp.json()
    if not games:
        return None
    g = games[0]

    cover_url = None
    raw_cover = g.get("cover")
    if raw_cover and raw_cover.get("url"):
        cover_url = _igdb_image_url(raw_cover["url"], "t_cover_big")

    year = None
    ts = g.get("first_release_date")
    if ts:
        year = datetime.datetime.fromtimestamp(ts, tz=datetime.UTC).year

    platforms = [p["name"] for p in (g.get("platforms") or [])]

    return {
        "id": g["id"],
        "name": g["name"],
        "cover_url": cover_url,
        "platforms": platforms,
        "year": year,
    }


# ---------------------------------------------------------------------------
# Platform list
# ---------------------------------------------------------------------------

# IGDB platform category IDs → human-readable label.
_PLATFORM_CATEGORIES = {
    1: "console",
    2: "arcade",
    3: "platform",
    4: "operating_system",
    5: "portable_console",
    6: "computer",
}


def fetch_platforms(client_id: str, client_secret: str) -> list[dict]:
    """Return IGDB's full platform list sorted by id.

    Each dict has: id, name, category (human label), generation (int or None).
    Fetches up to 500 rows — IGDB's platform catalogue is well under that.
    """
    token = get_token(client_id, client_secret)
    body = "fields id, name, category, generation; sort id asc; limit 500;"
    resp = httpx.post(
        f"{_IGDB_BASE}/platforms",
        headers=_igdb_headers(client_id, token),
        content=body,
        timeout=15,
    )
    resp.raise_for_status()
    platforms = resp.json()
    return [
        {
            "id": p["id"],
            "name": p.get("name", ""),
            "category": _PLATFORM_CATEGORIES.get(p.get("category"), "unknown"),
            "generation": p.get("generation"),
        }
        for p in platforms
    ]


# ---------------------------------------------------------------------------
# Cover art
# ---------------------------------------------------------------------------


def fetch_cover_url(
    client_id: str,
    client_secret: str,
    igdb_game_id: int,
    size: str = "t_cover_big",
) -> str | None:
    """Fetch the cover art URL for an IGDB game ID. Returns None if not found."""
    token = get_token(client_id, client_secret)
    body = f"fields url; where game = {igdb_game_id}; limit 1;"
    resp = httpx.post(
        f"{_IGDB_BASE}/covers",
        headers=_igdb_headers(client_id, token),
        content=body,
        timeout=10,
    )
    resp.raise_for_status()
    covers = resp.json()
    if not covers:
        return None
    return _igdb_image_url(covers[0]["url"], size)


def save_igdb_cover(
    db,
    entry: "models.UserLibraryEntry",
    igdb_game_id: int,
    client_id: str,
    client_secret: str,
) -> "models.GameArtwork | None":
    """Fetch IGDB cover art for a game and write it to GameArtwork.

    Writes a vertical cover (cover_v) since IGDB covers are portrait-oriented
    (roughly 3:4). Skips if a valid cover_v already exists from any source.
    Returns the GameArtwork row on success, None if no cover found.
    """
    release = entry.release
    # Don't overwrite an existing valid cover.
    existing = next(
        (a for a in release.artwork if a.artwork_type == "cover_v" and a.is_valid and a.source != "igdb"),
        None,
    )
    if existing:
        return None

    url = fetch_cover_url(client_id, client_secret, igdb_game_id, size="t_cover_big")
    if not url:
        return None

    # Upsert: update existing igdb row or insert a new one.
    art = next(
        (a for a in release.artwork if a.artwork_type == "cover_v" and a.source == "igdb"),
        None,
    )
    if art:
        art.url = url
        art.is_valid = True
        art.verified_at = datetime.datetime.now(datetime.UTC)
    else:
        art = models.GameArtwork(
            release_id=release.id,
            game_id=release.game_id,
            artwork_type="cover_v",
            source="igdb",
            url=url,
            is_valid=True,
            verified_at=datetime.datetime.now(datetime.UTC),
        )
        db.add(art)

    db.commit()
    db.refresh(art)
    logger.debug("IGDB: saved cover_v for release %d from IGDB game %d", release.id, igdb_game_id)
    return art


# ---------------------------------------------------------------------------
# Rich metadata
# ---------------------------------------------------------------------------


def fetch_game_details(
    client_id: str,
    client_secret: str,
    igdb_game_id: int,
) -> dict:
    """Fetch rich metadata for a single IGDB game.

    Returns a dict with keys:
        summary      – plain-text description (may be "")
        genres       – list of genre name strings (may be [])
        year         – release year int or None
        released     – ISO date string or None (the full first_release_date;
                       `year` is kept for the templates that only want that)
        developers   – company names with the developer role
        publishers   – company names with the publisher role
        themes       – e.g. ["Action", "Fantasy"]: IGDB keeps these separate
                       from genres, and a store's "Action" is usually one of
                       these rather than a genre
        game_modes   – e.g. ["Single player"]
        perspectives – e.g. ["Side view"]
        game_type    – IGDB's kind-of-release enum, see GAME_TYPES; 3 = bundle,
                       which is the collection signal the app otherwise infers
        franchises   – e.g. ["Castlevania"]
        websites     – plain URLs; IGDB lists the game's store pages here
        artwork_urls – list of landscape artwork URLs (1080p, may be [])

    This used to request four fields, and the comparison that produced
    ("2018" against the store's "Oct 26, 2018", no publisher at all) made IGDB
    look far thinner than it is. The full date, the companies, and the bundle
    flag were all there for the asking.
    """
    token = get_token(client_id, client_secret)
    body = (
        "fields summary, genres.name, first_release_date, artworks.url, "
        "themes.name, game_modes.name, player_perspectives.name, "
        "involved_companies.company.name, involved_companies.developer, involved_companies.publisher, "
        "game_type, franchises.name, websites.url; "
        f"where id = {igdb_game_id}; limit 1;"
    )
    resp = httpx.post(
        f"{_IGDB_BASE}/games",
        headers=_igdb_headers(client_id, token),
        content=body,
        timeout=10,
    )
    resp.raise_for_status()
    games = resp.json()
    if not games:
        return {}
    g = games[0]

    year = None
    ts = g.get("first_release_date")
    if ts:
        year = datetime.datetime.fromtimestamp(ts, tz=datetime.UTC).year

    genres = [genre["name"] for genre in (g.get("genres") or [])]

    artwork_urls = []
    for art in g.get("artworks") or []:
        if art.get("url"):
            artwork_urls.append(_igdb_image_url(art["url"], "t_1080p"))

    released = datetime.datetime.fromtimestamp(ts, tz=datetime.UTC).date().isoformat() if ts else None
    developers = [c["company"]["name"] for c in g.get("involved_companies") or [] if c.get("developer") and c.get("company")]
    publishers = [c["company"]["name"] for c in g.get("involved_companies") or [] if c.get("publisher") and c.get("company")]

    def _names(key: str) -> list[str]:
        return [x["name"] for x in (g.get(key) or []) if x.get("name")]

    return {
        "summary": (g.get("summary") or "").strip(),
        "genres": genres,
        "year": year,
        "released": released,
        "developers": developers,
        "publishers": publishers,
        "themes": _names("themes"),
        "game_modes": _names("game_modes"),
        "perspectives": _names("player_perspectives"),
        "game_type": g.get("game_type"),
        "franchises": _names("franchises"),
        "websites": [w["url"] for w in (g.get("websites") or []) if w.get("url")],
        "artwork_urls": artwork_urls,
    }


# IGDB's game_type enum. Only the ones that change how the app should treat
# an entry are named; anything else falls through as None.
GAME_TYPES = {
    0: "main game",
    1: "dlc",
    2: "expansion",
    3: "bundle",
    4: "standalone expansion",
    8: "remake",
    9: "remaster",
    11: "port",
    13: "pack",
}


def save_igdb_metadata(
    db,
    release: "models.GameRelease",
    igdb_game_id: int,
    client_id: str,
    client_secret: str,
) -> None:
    """Fetch IGDB metadata for a game and persist it on the release.

    Writes:
      - summary  → release.description (only if not already set)
      - genres, year → release.raw_data['igdb']
      - first landscape artwork → GameArtwork(type='hero', source='igdb')

    Commits to DB if anything changed. Skips gracefully on empty IGDB response.
    """
    details = fetch_game_details(client_id, client_secret, igdb_game_id)
    if not details:
        return

    changed = False

    # Summary → release.description (don't overwrite user-provided descriptions).
    if details["summary"] and not release.description:
        release.description = details["summary"]
        changed = True

    # Everything descriptive → release.raw_data['igdb']. Written wholesale
    # rather than field-by-field, so a re-fetch can also REMOVE something IGDB
    # no longer says; year stays alongside the full date for the readers that
    # only want that.
    stored = {
        k: details[k]
        for k in (
            "genres",
            "year",
            "released",
            "developers",
            "publishers",
            "themes",
            "game_modes",
            "perspectives",
            "game_type",
            "franchises",
            "websites",
        )
        if details.get(k) not in (None, [], "")
    }
    if stored:
        raw = dict(release.raw_data or {})
        raw["igdb"] = {**dict(raw.get("igdb", {})), **stored}
        release.raw_data = raw
        changed = True

    # IGDB landscape artwork is not used for hero images — aspect ratio and
    # quality are poor compared to SteamGridDB hero art. Any existing IGDB
    # hero records are invalidated so they don't surface as fallbacks.

    if changed:
        db.commit()
        db.refresh(release)
        logger.debug(
            "IGDB: saved metadata for release %d (igdb game %d) — summary=%s genres=%s hero=%s",
            release.id,
            igdb_game_id,
            bool(details["summary"]),
            details["genres"],
            bool(details["artwork_urls"]),
        )


# ---------------------------------------------------------------------------
# Credential test
# ---------------------------------------------------------------------------


def test_credentials(client_id: str, client_secret: str) -> tuple[bool, str]:
    """Try fetching a token and making a trivial API call.

    Returns (ok: bool, message: str).
    """
    try:
        token = get_token(client_id, client_secret)
    except httpx.HTTPStatusError as e:
        return False, f"Token fetch failed: {e.response.status_code}"
    except Exception as e:
        return False, f"Token fetch error: {e}"

    try:
        resp = httpx.post(
            f"{_IGDB_BASE}/games",
            headers=_igdb_headers(client_id, token),
            content="fields id, name; where id = 1942; limit 1;",  # The Witcher 3
            timeout=10,
        )
        resp.raise_for_status()
        games = resp.json()
        if games:
            return True, f"Connected — IGDB is responding (found: {games[0]['name']})"
        return True, "Connected — IGDB is responding"
    except httpx.HTTPStatusError as e:
        return False, f"IGDB query failed: {e.response.status_code}"
    except Exception as e:
        return False, f"IGDB query error: {e}"


# ---------------------------------------------------------------------------
# What's in a collection (#153)
# ---------------------------------------------------------------------------

# DLC, expansion, mod, season, pack, update: IGDB files them in bundles too.
_NOT_GAMES = {1, 2, 5, 7, 13, 14}


def _collection_games(client_id: str, client_secret: str, where: str) -> list[dict]:
    token = get_token(client_id, client_secret)
    body = (
        "fields name, game_type, first_release_date, cover.url, platforms, release_dates.date, release_dates.platform; "
        f"where {where}; sort first_release_date asc; limit 200;"
    )
    resp = httpx.post(f"{_IGDB_BASE}/games", headers=_igdb_headers(client_id, token), content=body, timeout=15)
    resp.raise_for_status()
    out = []
    for g in resp.json():
        if not g.get("name") or g.get("game_type") in _NOT_GAMES:
            continue
        ts = g.get("first_release_date")
        # Each platform's own first date, oldest first; undated ones follow.
        dates: dict[int, int] = {}
        for d in g.get("release_dates") or []:
            pid, date = d.get("platform"), d.get("date")
            if pid and date:
                dates[pid] = min(int(date), dates.get(pid) or int(date))
        platforms: list[tuple[int, int | None]] = [(pid, date) for pid, date in sorted(dates.items(), key=lambda x: x[1])]
        platforms += [(pid, None) for pid in g.get("platforms") or [] if pid not in dates]
        cover = (g.get("cover") or {}).get("url")
        out.append(
            {
                "id": g["id"],
                "name": g["name"],
                "game_type": g.get("game_type"),
                "year": datetime.datetime.fromtimestamp(ts, tz=datetime.UTC).year if ts else None,
                "cover_url": _igdb_image_url(cover, "t_cover_small") if cover else None,
                "platforms": platforms,
            }
        )
    return out


def games_in_collection(client_id: str, client_secret: str, collection_id: int) -> list[dict]:
    """The games IGDB says are in a collection, oldest first, without its DLC.

    `platforms` is [(IGDB platform id, first release there or None)], oldest first.
    """
    return _collection_games(client_id, client_secret, f"bundles = ({int(collection_id)})")


def games_by_id(client_id: str, client_secret: str, ids: list[int]) -> list[dict]:
    """The same shape as games_in_collection, for games picked by hand."""
    return _collection_games(client_id, client_secret, f"id = ({','.join(str(int(i)) for i in ids)})") if ids else []


def ids_for_steam_apps(client_id: str, client_secret: str, app_ids: list[str]) -> dict[str, set[int]]:
    """IGDB game ids by Steam app id. An app IGDB doesn't know is left out."""
    apps = [a for a in app_ids if a.isdigit()]
    if not apps:
        return {}
    token = get_token(client_id, client_secret)
    uids = ",".join(f'"{a}"' for a in apps)
    body = f"fields uid, game; where external_game_source = 1 & uid = ({uids}); limit 500;"
    resp = httpx.post(f"{_IGDB_BASE}/external_games", headers=_igdb_headers(client_id, token), content=body, timeout=15)
    resp.raise_for_status()
    found: dict[str, set[int]] = {}
    for row in resp.json():
        if row.get("game"):
            found.setdefault(str(row["uid"]), set()).add(row["game"])
    return found
