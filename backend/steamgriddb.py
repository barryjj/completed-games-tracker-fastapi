"""Thin SteamGridDB API client. Used by the integration to look up cover art
candidates for library entries that don't have Steam-CDN art or have ugly art.

API docs: https://www.steamgriddb.com/api/v2
Auth: Bearer token (the user's API key).
"""

from __future__ import annotations

import datetime
import logging
import re
from urllib.parse import quote

import httpx
from sqlalchemy.orm import Session, joinedload

from . import models, titles

logger = logging.getLogger(__name__)

_BASE = "https://www.steamgriddb.com/api/v2"

# SGDB returns multiple aspect ratios. We restrict each search to the one that
# matches our two cover orientations so we don't show the user a wall of
# squished thumbnails they'd never pick.
_DIMENSIONS_V = "600x900"  # portrait library art (matches Steam library_600x900)
_DIMENSIONS_H = "460x215,920x430"  # landscape header art (Steam's header.jpg ratio + 2x)


def _headers(api_key: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {api_key}", "User-Agent": "completed-games-tracker/1.0"}


def lookup_by_steam_appid(api_key: str, appid: int | str) -> dict | None:
    """Resolve a Steam appid → SGDB game record. Returns None when SGDB has no
    matching entry (some obscure / delisted apps aren't catalogued)."""
    resp = httpx.get(
        f"{_BASE}/games/steam/{appid}",
        headers=_headers(api_key),
        timeout=15,
    )
    if resp.status_code == 404:
        return None
    resp.raise_for_status()
    return resp.json().get("data")


def search_games(api_key: str, query: str) -> list[dict]:
    """Title-based search for entries that don't have a Steam appid (manual
    entries, PSN, etc.). Returns up to ~10 candidate games."""
    # Percent-encode the whole title as one path segment. The old
    # `httpx.URL(query).path` trick mangled any title whose pre-colon segment
    # parsed as a URL scheme — "BioShock: The Collection" searched for
    # " The Collection", "NieR:Automata" for "Automata". quote(safe="") keeps
    # the full title and httpx doesn't double-encode it.
    resp = httpx.get(
        f"{_BASE}/search/autocomplete/{quote(query, safe='')}",
        headers=_headers(api_key),
        timeout=15,
    )
    resp.raise_for_status()
    return resp.json().get("data") or []


def find_game(api_key: str, title: str, year: int | None = None) -> dict | None:
    """The SGDB game for a title, first ladder term that finds one.

    For callers that only need the game. Anyone who needs ART should use
    find_game_art: SGDB finding the game is not the same as SGDB having the
    picture, and the retry has to be on the picture.
    """
    for term in titles.search_ladder(title):
        results = search_games(api_key, term)
        if results:
            return _closest_by_year(results, year)
    return None


def _closest_by_year(results: list[dict], year: int | None) -> dict:
    """The top result -- unless SGDB has several games of exactly that name,
    in which case the one whose release year is nearest `year`.

    "God of War" returns the 2005 game and the 2018 one, both named exactly
    that; the title cannot choose and the year can (#215). The year decides
    ONLY among same-named results: a loosely matching title with a nearer
    year must never beat the exact one, and a row with no known year keeps
    SGDB's order. Ties keep SGDB's order too.
    """
    top = results[0]
    if not year:
        return top
    name = titles.normalize_for_match(top.get("name") or "")
    twins = [r for r in results if titles.normalize_for_match(r.get("name") or "") == name]
    if len(twins) < 2:
        return top
    best, best_gap = top, None
    for r in twins:
        ts = r.get("release_date")
        if not ts:
            continue
        gap = abs(datetime.datetime.fromtimestamp(ts, datetime.UTC).year - year)
        if best_gap is None or gap < best_gap:
            best, best_gap = r, gap
    return best


def find_game_art(api_key: str, title: str, image_type: str, page: int = 0, year: int | None = None) -> tuple[dict | None, list[dict]]:
    """(game, images) for a title, trying the search ladder until a rung's
    game actually HAS images of this type. (None, []) when none does.

    The raw title was being sent as-is, and "NINJA GAIDEN Σ PLUS" is not a
    string SGDB can read -- the auto-fetch settled on the NES Ninja Gaiden's
    art. Spelled out, "Ninja Gaiden Sigma Plus" IS found -- it is the top hit
    -- and has no horizontal covers uploaded, so the picker said "no candidates
    for this image type" and stopped. One rung down, "Ninja Gaiden Sigma" has
    six. So a rung only counts when its game has the picture, and the search
    terms come from titles.search_ladder, most faithful first.

    page > 0 is a "load more" for the game page 0 chose; the rung is picked on
    page 0 so paging never wanders off to a different game.
    """
    for term in titles.search_ladder(title):
        results = search_games(api_key, term)
        if not results:
            continue
        game = _closest_by_year(results, year)
        probe = fetch_images_for_game(api_key, game["id"], image_type, page=0)
        if not probe:
            continue
        images = probe if page == 0 else fetch_images_for_game(api_key, game["id"], image_type, page=page)
        return game, images
    return None, []


def steam_appid(entry: models.UserLibraryEntry) -> str | None:
    """The Steam app to look an entry's art up by. None for a DLC that is a game
    in a collection: its app is a piece of the collection, so it's looked up as
    the game it is, by name and year."""
    release = entry.release
    if release.source != "steam" or not release.external_id or (release.game.is_dlc and entry.collections):
        return None
    return release.external_id


def first_year(entry: models.UserLibraryEntry) -> int | None:
    """When a game in a collection first came out, to tell the 1989 Strider from
    the 2014 one. None for any other entry."""
    if not entry.collections:
        return None
    saved = (entry.release.raw_data or {}).get("igdb") or {}
    return ((saved.get("history") or {}).get("original") or {}).get("year") or saved.get("year")


def _find_art_for_entry(api_key: str, entry: models.UserLibraryEntry, image_type: str) -> tuple[dict | None, list[dict]]:
    """find_game_art for a library entry: a Steam entry tries its appid first
    (an identity, not a search), falling through to the title ladder only if
    that game has no art of this type either."""
    if appid := steam_appid(entry):
        game = lookup_by_steam_appid(api_key, appid)
        if game:
            images = fetch_images_for_game(api_key, game["id"], image_type)
            if images:
                return game, images
    return find_game_art(api_key, entry.release.game.display_title, image_type, year=first_year(entry))


def _find_sgdb_game_for_entry(api_key: str, entry: models.UserLibraryEntry) -> dict | None:
    """Resolve a library entry → SGDB game record. Steam entries try the
    appid endpoint first (most reliable); other sources fall back to the
    title autocomplete and take the top hit. Returns None when nothing
    matches."""
    if appid := steam_appid(entry):
        sgdb_game = lookup_by_steam_appid(api_key, appid)
        if sgdb_game:
            return sgdb_game
    return find_game(api_key, entry.release.game.display_title, first_year(entry))


_GRID_PAGE_SIZE = 20

# Image type constants — used throughout to identify which SGDB endpoint and
# which override column to target. "v" and "h" are cover grids; "hero" and
# "logo" are the detail-pane art types.
IMAGE_TYPES = ("v", "h", "hero", "logo")


def get_grids_for_game(
    api_key: str,
    sgdb_game_id: int,
    orientation: str,
    page: int = 0,
) -> list[dict]:
    """Fetch grid (cover) candidates for a SGDB game ID in the requested
    orientation. Each result has `url` (full-size), `thumb` (preview), `id`,
    and metadata about author / score. Sorted by SGDB's popularity score.

    Pagination: SGDB's API uses `page` (zero-indexed) with `limit`. Caller
    passes page=0 for the first batch (default), page=1 for the next, etc.
    The picker's "Load more" button bumps the page parameter."""
    dimensions = _DIMENSIONS_V if orientation == "v" else _DIMENSIONS_H
    resp = httpx.get(
        f"{_BASE}/grids/game/{sgdb_game_id}",
        params={
            "dimensions": dimensions,
            "types": "static,animated",
            "limit": str(_GRID_PAGE_SIZE),
            "page": str(page),
        },
        headers=_headers(api_key),
        timeout=15,
    )
    resp.raise_for_status()
    return resp.json().get("data") or []


def get_heroes_for_game(
    api_key: str,
    sgdb_game_id: int,
    page: int = 0,
) -> list[dict]:
    """Fetch hero image candidates (~1920x620) for a SGDB game ID.
    Heroes have no dimension filter — SGDB only serves one aspect ratio for
    heroes. Pagination mirrors get_grids_for_game."""
    resp = httpx.get(
        f"{_BASE}/heroes/game/{sgdb_game_id}",
        params={"types": "static,animated", "limit": str(_GRID_PAGE_SIZE), "page": str(page)},
        headers=_headers(api_key),
        timeout=15,
    )
    resp.raise_for_status()
    return resp.json().get("data") or []


def get_logos_for_game(
    api_key: str,
    sgdb_game_id: int,
    page: int = 0,
) -> list[dict]:
    """Fetch logo candidates (transparent PNG, variable size) for a SGDB game ID.
    Pagination mirrors get_grids_for_game."""
    resp = httpx.get(
        f"{_BASE}/logos/game/{sgdb_game_id}",
        params={"types": "static,animated", "limit": str(_GRID_PAGE_SIZE), "page": str(page)},
        headers=_headers(api_key),
        timeout=15,
    )
    resp.raise_for_status()
    return resp.json().get("data") or []


def fetch_images_for_game(
    api_key: str,
    sgdb_game_id: int,
    image_type: str,
    page: int = 0,
) -> list[dict]:
    """Dispatch to the right SGDB endpoint based on image_type.
    image_type: 'v' | 'h' | 'hero' | 'logo'"""
    if image_type in ("v", "h"):
        return get_grids_for_game(api_key, sgdb_game_id, image_type, page=page)
    if image_type == "hero":
        return get_heroes_for_game(api_key, sgdb_game_id, page=page)
    if image_type == "logo":
        return get_logos_for_game(api_key, sgdb_game_id, page=page)
    raise ValueError(f"Unknown image_type {image_type!r}")


_IMAGE_TYPE_TO_ARTWORK_TYPE = {
    "v": "cover_v",
    "h": "cover_h",
    "hero": "hero",
    "logo": "logo",
}


def _entry_already_has_image(entry: models.UserLibraryEntry, image_type: str) -> bool:
    """True when the entry already has art for this image_type — either a
    UserArtwork row (explicit pick) or a valid release-level GameArtwork row.
    Used by bulk fill to skip entries that don't need help."""
    art_type = _IMAGE_TYPE_TO_ARTWORK_TYPE[image_type]
    # 1. UserArtwork explicit pick for this entry
    if any(ua.artwork_type == art_type and ua.url for ua in entry.user_artwork):
        return True
    if image_type == "logo":
        # Logos have no GameArtwork rows — constructed from CDN on-the-fly.
        return False
    # 2. Valid GameArtwork row for this release
    return any(a.artwork_type == art_type and a.is_valid and a.url for a in entry.release.artwork)


def _upsert_user_artwork(
    db: Session,
    entry: models.UserLibraryEntry,
    image_type: str,
    url: str,
    source: str = "sgdb",
) -> None:
    """Write art to UserArtwork for this entry. Creates the row if it doesn't
    exist; updates url/source if it does."""
    art_type = _IMAGE_TYPE_TO_ARTWORK_TYPE[image_type]
    # Check in-memory collection first to avoid a redundant query
    for ua in entry.user_artwork:
        if ua.artwork_type == art_type:
            ua.url = url
            ua.source = source
            return
    # New row
    ua = models.UserArtwork(
        user_id=entry.user_id,
        entry_id=entry.id,
        artwork_type=art_type,
        source=source,
        url=url,
    )
    db.add(ua)


def auto_fetch_logo(db: Session, user: models.User, entry: models.UserLibraryEntry) -> str | None:
    """Try to fetch a logo for a single entry from SGDB and store it as a
    UserArtwork row. Returns the URL on success, None if nothing found.

    Called automatically when the detail pane detects a missing/404 logo —
    not a user-initiated pick, so we always take the top result. The user
    can open the logo picker afterwards to swap it for a different one."""
    if not user.steamgriddb_api_key:
        return None
    # Already have one — return it so the caller can update the img src.
    existing = next((ua for ua in entry.user_artwork if ua.artwork_type == "logo" and ua.url), None)
    if existing:
        return existing.url
    try:
        _game, logos = _find_art_for_entry(user.steamgriddb_api_key, entry, "logo")
        if not logos:
            return None
        url = logos[0].get("url")
        if not url:
            return None
        _upsert_user_artwork(db, entry, "logo", url)
        db.commit()
        return url
    # Narrow, for the same reason as auto_fetch_grid above: a swallowed bug
    # here is indistinguishable from SGDB simply not having the art.
    except (httpx.HTTPError, ValueError) as e:
        logger.warning("SGDB auto-fetch logo failed for entry %s: %s", entry.id, e)
        return None


def auto_fetch_hero(db: Session, user: models.User, entry: models.UserLibraryEntry) -> str | None:
    """Try to fetch a hero image for a single entry from SGDB and store it as
    a UserArtwork row. Returns the URL on success, None if nothing found.

    Mirrors auto_fetch_logo — called automatically when the detail pane has no
    hero URL. The user can open the hero picker afterwards to swap it."""
    if not user.steamgriddb_api_key:
        return None
    existing = next((ua for ua in entry.user_artwork if ua.artwork_type == "hero" and ua.url), None)
    if existing:
        return existing.url
    try:
        _game, heroes = _find_art_for_entry(user.steamgriddb_api_key, entry, "hero")
        if not heroes:
            return None
        url = heroes[0].get("url")
        if not url:
            return None
        _upsert_user_artwork(db, entry, "hero", url)
        db.commit()
        return url
    # Narrow, for the same reason as auto_fetch_grid above: a swallowed bug
    # here is indistinguishable from SGDB simply not having the art.
    except (httpx.HTTPError, ValueError) as e:
        logger.warning("SGDB auto-fetch hero failed for entry %s: %s", entry.id, e)
        return None


def auto_fetch_grid(db: Session, user: models.User, entry: models.UserLibraryEntry, orientation: str = "h") -> str | None:
    """Try to fetch a grid cover (h or v) for a single entry from SGDB and
    store it as a UserArtwork row. Returns the URL on success, None if nothing
    found. Called automatically when logging a completion for an entry with no cover."""
    # Off the same map the writer uses. Deriving it separately is what broke
    # this: the derived "cover_h" was then passed BACK to _upsert_user_artwork,
    # which takes an image_type ("h") and looks it up, so every grid fetch died
    # on KeyError('cover_h') after successfully retrieving the art. Hero and
    # logo pass their image_type through unchanged, which is why those two were
    # the only artwork the detail pane ever managed to save.
    art_type = _IMAGE_TYPE_TO_ARTWORK_TYPE[orientation]
    if not user.steamgriddb_api_key:
        return None
    existing = next((ua for ua in entry.user_artwork if ua.artwork_type == art_type and ua.url), None)
    if existing:
        return existing.url
    try:
        _game, grids = _find_art_for_entry(user.steamgriddb_api_key, entry, orientation)
        if not grids:
            return None
        url = grids[0].get("url")
        if not url:
            return None
        _upsert_user_artwork(db, entry, orientation, url)
        db.commit()
        return url
    # SGDB being unreachable or unhelpful is normal and not worth an error page.
    # A bug in our own code is neither: catching everything here turned a
    # KeyError into a silent 204 that read as "SGDB has no cover for this", and
    # it stayed that way across thousands of entries because the lie was
    # indistinguishable from the truth.
    except (httpx.HTTPError, ValueError) as e:
        logger.warning("SGDB auto-fetch grid (%s) failed for entry %s: %s", orientation, entry.id, e)
        return None


def bulk_fill_missing(
    db: Session,
    user: models.User,
    image_type: str,
    progress_callback=None,
) -> dict:
    """Walk every visible library entry for `user`, and for each one missing
    art of the given type: hit SGDB, take the top candidate, and write it to
    the matching override column.

    Skips entries that already have either a user override OR a release-level
    artwork row of the right type (covers/heroes). Logos have no GameArtwork
    row, so only the override column is checked for those.

    Hidden entries are skipped. DLC is included. Entries are processed
    alphabetically by display title.

    image_type: 'v' | 'h' | 'hero' | 'logo'
    progress_callback: optional callable(done: int, total: int, title: str)
    Returns: {"filled": N, "no_candidate": N, "skipped": N, "errored": N}
    """
    if image_type not in IMAGE_TYPES:
        raise ValueError(f"image_type must be one of {IMAGE_TYPES}, got {image_type!r}")
    if not user.steamgriddb_api_key:
        raise ValueError("User has no SteamGridDB API key set.")

    api_key = user.steamgriddb_api_key
    entries = (
        db.query(models.UserLibraryEntry)
        .options(
            joinedload(models.UserLibraryEntry.release).joinedload(models.GameRelease.game),
            joinedload(models.UserLibraryEntry.release).joinedload(models.GameRelease.artwork),
            joinedload(models.UserLibraryEntry.user_artwork),
        )
        .filter(
            models.UserLibraryEntry.user_id == user.id,
            models.UserLibraryEntry.is_hidden.is_(False),
        )
        .all()
    )

    # Sort alphabetically by display title so progress is predictable
    def _sort_key(e):
        g = e.release.game if e.release else None
        return (g.display_title or g.title or "").casefold() if g else ""

    entries.sort(key=_sort_key)
    total = len(entries)

    filled = 0
    no_candidate = 0
    skipped = 0
    errored = 0

    for i, entry in enumerate(entries):
        if progress_callback:
            g = entry.release.game if entry.release else None
            title = (g.display_title or g.title or "") if g else ""
            progress_callback(i, total, title)
        if _entry_already_has_image(entry, image_type):
            skipped += 1
            continue
        # Skip entries whose title is still an "App NNNNNN" placeholder —
        # searching SGDB by "App 317740" returns nothing useful or, worse,
        # a random wrong match. Let the title get fixed first.
        _game = entry.release.game if entry.release else None
        if _game and re.match(r"^App \d+$", _game.title or ""):
            skipped += 1
            continue
        try:
            _game, images = _find_art_for_entry(api_key, entry, image_type)
            if not images:
                no_candidate += 1
                continue
            top_url = images[0].get("url")
            if not top_url:
                no_candidate += 1
                continue
            _upsert_user_artwork(db, entry, image_type, top_url)
            filled += 1
        except Exception as e:
            logger.warning("SGDB bulk fill failed for entry %s: %s", entry.id, e)
            errored += 1
            continue

    db.commit()
    return {"filled": filled, "no_candidate": no_candidate, "skipped": skipped, "errored": errored}


def bulk_fill_all_missing(
    db: Session,
    user: models.User,
    progress_callback=None,
    sources: set[str] | None = None,
) -> dict:
    """Fill EVERY missing SGDB artwork type (cover_v, cover_h, hero, logo) for
    each visible entry. The SGDB game is resolved ONCE per entry and reused
    across all four types (vs. calling bulk_fill_missing four times, which
    re-resolves each entry per type). This is the PSN on-ramp: PSx entries have
    no native art at all, so SGDB supplies covers, hero, and logo.

    sources: when given, restrict to entries whose release.source is in the set
    (e.g. {"psn"} after a PSN import). None = whole visible library.

    Commits after every entry that gets art written — so covers appear as they
    land and a job killed partway keeps its progress, instead of an
    all-or-nothing commit at the end that never arrives on a large library.

    Returns aggregate {"filled","no_candidate","skipped","errored"} plus a
    per_type breakdown with the same shape for each of IMAGE_TYPES.
    """
    if not user.steamgriddb_api_key:
        raise ValueError("User has no SteamGridDB API key set.")

    api_key = user.steamgriddb_api_key
    query = (
        db.query(models.UserLibraryEntry)
        .join(models.GameRelease, models.UserLibraryEntry.release_id == models.GameRelease.id)
        .options(
            joinedload(models.UserLibraryEntry.release).joinedload(models.GameRelease.game),
            joinedload(models.UserLibraryEntry.release).joinedload(models.GameRelease.artwork),
            joinedload(models.UserLibraryEntry.user_artwork),
        )
        .filter(
            models.UserLibraryEntry.user_id == user.id,
            models.UserLibraryEntry.is_hidden.is_(False),
        )
    )
    if sources:
        query = query.filter(models.GameRelease.source.in_(sources))
    entries = query.all()
    entries.sort(
        key=lambda e: (e.release.game.display_title or e.release.game.title or "").casefold() if e.release and e.release.game else ""
    )
    total = len(entries)

    per_type = {t: {"filled": 0, "no_candidate": 0, "skipped": 0, "errored": 0} for t in IMAGE_TYPES}

    for i, entry in enumerate(entries):
        if progress_callback:
            g = entry.release.game if entry.release else None
            progress_callback(i, total, (g.display_title or g.title or "") if g else "")

        game = entry.release.game if entry.release else None
        if game and re.match(r"^App \d+$", game.title or ""):
            for t in IMAGE_TYPES:
                per_type[t]["skipped"] += 1
            continue

        needed = [t for t in IMAGE_TYPES if not _entry_already_has_image(entry, t)]
        for t in IMAGE_TYPES:
            if t not in needed:
                per_type[t]["skipped"] += 1
        if not needed:
            continue

        try:
            sgdb_game = _find_sgdb_game_for_entry(api_key, entry)
        except Exception as e:
            logger.warning("SGDB game lookup failed for entry %s: %s", entry.id, e)
            for t in needed:
                per_type[t]["errored"] += 1
            continue
        if not sgdb_game:
            for t in needed:
                per_type[t]["no_candidate"] += 1
            continue

        filled_this_entry = 0
        for t in needed:
            try:
                images = fetch_images_for_game(api_key, sgdb_game["id"], t)
                if not images:
                    # This game has no art of this type; a rung down the ladder
                    # may -- Sigma Plus has no covers, Sigma has six.
                    _g, images = find_game_art(api_key, entry.release.game.display_title, t, year=first_year(entry))
                top_url = images[0].get("url") if images else None
                if not top_url:
                    per_type[t]["no_candidate"] += 1
                    continue
                _upsert_user_artwork(db, entry, t, top_url)
                per_type[t]["filled"] += 1
                filled_this_entry += 1
            except Exception as e:
                logger.warning("SGDB fill (%s) failed for entry %s: %s", t, entry.id, e)
                per_type[t]["errored"] += 1

        # Commit per entry so art lands incrementally and survives an
        # interrupted job — never batch the whole library into one commit.
        if filled_this_entry:
            db.commit()

    db.commit()
    totals = {k: sum(per_type[t][k] for t in IMAGE_TYPES) for k in ("filled", "no_candidate", "skipped", "errored")}
    return {"per_type": per_type, **totals}


def _placeholder_grid_url(api_key: str, title: str) -> str | None:
    """Top horizontal SGDB grid for a raw title, or None if nothing matches.

    Shared by the two review queues' placeholder fills. Neither has a Game,
    GameRelease or appid to look art up by — rows there don't exist in the
    library until they're confirmed — so a title guess is the only option, and
    it only has to be good enough to review by, not canonical.
    """
    _game, grids = find_game_art(api_key, title, "h")
    return grids[0].get("url") if grids else None


def _placeholder_art(api_key: str, title: str, year: int | None = None) -> dict:
    """Grid + hero + logo for a raw title. {} when the title matches nothing.

    Three shapes because the two review views want different things: the list
    shows a horizontal grid, the card shows a hero (~1920x620) with the logo
    overlaid — which is what every other card in the app shows. Cropping a grid
    into the hero box instead sliced half the image away.

    The SGDB game is resolved ONCE and reused across all three, the same way
    bulk_fill_all_missing does it, rather than searching per art type.
    """
    sgdb_game, _grids = find_game_art(api_key, title, "h", year=year)
    if not sgdb_game:
        return {}
    art: dict = {}
    grids = get_grids_for_game(api_key, sgdb_game["id"], orientation="h")
    if grids:
        art["thumbnail_url"] = grids[0].get("url")
    # Hero and logo are cosmetic extras — a failure on either must not cost the
    # thumbnail that's already in hand.
    try:
        heroes = get_heroes_for_game(api_key, sgdb_game["id"])
        if heroes:
            art["hero_url"] = heroes[0].get("url")
    except Exception as e:
        logger.warning("SGDB hero fetch failed for %r: %s", title, e)
    # A game can have heroes and no horizontal grid at all — Big Sky: Infinity
    # has 2 heroes, 1 logo and 0 h-grids. The caller drops the whole row when
    # there is no thumbnail, so that art was fetched and then thrown away. Fall
    # back to the hero: a wide crop of it beats an empty box.
    if not art.get("thumbnail_url") and art.get("hero_url"):
        art["thumbnail_url"] = art["hero_url"]
    try:
        logos = get_logos_for_game(api_key, sgdb_game["id"])
        if logos:
            art["logo_url"] = logos[0].get("url")
    except Exception as e:
        logger.warning("SGDB logo fetch failed for %r: %s", title, e)
    return art


def fill_import_candidate_thumbnails(
    db: Session,
    user: models.User,
    progress_callback=None,
) -> dict:
    """Background pass over pending create_new/needs_review import candidates:
    look up each one's raw_title on SGDB and cache the top horizontal grid
    result as a placeholder thumbnail for the review list.

    These candidates have no Game/GameRelease/UserLibraryEntry yet (that only
    happens on confirm), so there's nothing to look up by appid or existing
    art — just a raw title guess, good enough for "here's roughly what this
    game looks like" while reviewing, not a canonical match.

    Returns: {"filled": N, "no_candidate": N, "errored": N}
    """
    if not user.steamgriddb_api_key:
        raise ValueError("User has no SteamGridDB API key set.")

    api_key = user.steamgriddb_api_key
    candidates = (
        db.query(models.ImportCandidate)
        .filter(
            models.ImportCandidate.user_id == user.id,
            models.ImportCandidate.status == "pending",
            models.ImportCandidate.proposed_action.in_(["create_new", "needs_review"]),
            models.ImportCandidate.thumbnail_url.is_(None),
        )
        .all()
    )
    total = len(candidates)
    filled = 0
    no_candidate = 0
    errored = 0

    for i, candidate in enumerate(candidates):
        if progress_callback:
            progress_callback(i, total, candidate.raw_title)
        if re.match(r"^App \d+$", candidate.raw_title or ""):
            no_candidate += 1
            continue
        try:
            url = _placeholder_grid_url(api_key, candidate.raw_title)
            if not url:
                no_candidate += 1
                continue
            candidate.thumbnail_url = url
            filled += 1
        except Exception as e:
            logger.warning("SGDB thumbnail fetch failed for import candidate %s: %s", candidate.id, e)
            errored += 1
            continue

    db.commit()
    return {"filled": filled, "no_candidate": no_candidate, "errored": errored}


def fill_psn_review_thumbnails(
    db: Session,
    user: models.User,
    progress_callback=None,
) -> dict:
    """Background pass over pending PSN review rows: look up each title on SGDB
    and cache the top horizontal grid as a placeholder thumbnail.

    Same job as `fill_import_candidate_thumbnails`, for the other queue that
    reviews games before they exist in the library. Nothing has a Game or
    GameRelease yet (that only happens on confirm), so there's no appid or
    existing art to look up — just a title guess, good enough to review by.

    Without this the cards fall back to PSN's own `icon0.png`, which is a small
    square and reads nothing like the hero art on every other review card.

    Returns: {"filled": N, "no_candidate": N, "errored": N}
    """
    from . import psn

    if not user.steamgriddb_api_key:
        raise ValueError("User has no SteamGridDB API key set.")

    api_key = user.steamgriddb_api_key
    gaps = psn.review_thumbnail_gaps(db, user.id)
    total = len(gaps)
    thumbs: dict[str, dict] = {}
    filled = 0
    no_candidate = 0
    errored = 0

    for i, gap in enumerate(gaps):
        if progress_callback:
            progress_callback(i, total, gap["title"])
        try:
            art = _placeholder_art(api_key, gap["title"], gap.get("year"))
            if not art.get("thumbnail_url"):
                no_candidate += 1
                continue
            thumbs[gap["external_id"]] = art
            filled += 1
        except Exception as e:
            logger.warning("SGDB thumbnail fetch failed for PSN review row %s: %s", gap["external_id"], e)
            errored += 1
            continue
        # Flush periodically so a long run shows art as it goes and survives a
        # crash partway through.
        if len(thumbs) >= 10:
            psn.save_review_thumbnails(db, user.id, thumbs)
            thumbs = {}

    psn.save_review_thumbnails(db, user.id, thumbs)
    return {"filled": filled, "no_candidate": no_candidate, "errored": errored}
