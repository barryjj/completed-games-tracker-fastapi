"""Shared page infrastructure: the Jinja environment and its filters, plus the
context/visual helpers the domain page modules build their responses from.

Split out of `pages.py` so each domain module (library, import, match review,
completions, account) can import the shared pieces without importing every other
domain's routes. Moved verbatim — no behaviour changes.
"""

import datetime
import html as _html
import logging
import os
import re
from collections.abc import Mapping
from typing import Any
from urllib.parse import unquote

from fastapi import Depends, Request
from fastapi.templating import Jinja2Templates
from markupsafe import Markup, escape
from sqlalchemy import func, or_
from sqlalchemy.orm import Session, contains_eager, joinedload, selectinload
from sqlalchemy.orm.attributes import set_committed_value

from . import achievements, artcache, igdb, importer, match_review, models, users
from .models import get_db

logger = logging.getLogger(__name__)

TEMPLATES_DIR = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", "frontend", "templates"))
templates = Jinja2Templates(directory=TEMPLATES_DIR)


def _platform_color_class(val) -> str:
    """Jinja filter — accepts a Platform model instance or a raw platform name string.

    For linked Platform rows, returns tag-platform-{color} using the stored accent.
    Falls back to models._platform_heuristic_css() for unlinked string values.
    """
    if hasattr(val, "css_class"):
        return val.css_class
    return models._platform_heuristic_css(str(val))


templates.env.filters["platform_color"] = _platform_color_class


def _grid_cover_url(entry, orientation: str) -> str | None:
    """Pick the right cover URL for the grid view's orientation. Returns None
    when there is no art for the required orientation — no cross-orientation
    borrowing (stretched/squished art looks worse than a clean placeholder).

    Resolution order:
      1. UserArtwork for this entry — explicit pick (SGDB picker, user upload).
      2. Valid GameArtwork for this release — native sources (steam/psn) before
         sgdb to prefer the authoritative art when it exists.

    Vertical mode wants cover_v (library_600x900.jpg / portrait art).
    Horizontal mode wants cover_h (header.jpg / landscape header).
    IGDB/manual entries without a horizontal cover should use the SGDB picker
    to find one; that UserArtwork is then found in step 1.

    The URL returned is the local cached copy once there is one (#142)."""
    return artcache.serve(_grid_cover_source(entry, orientation))


def _grid_cover_source(entry, orientation: str) -> str | None:
    """The remote URL _grid_cover_url resolves, before the local cache."""
    wanted = "cover_v" if orientation == "grid_v" else "cover_h"
    # 1. Explicit user pick
    for ua in entry.user_artwork:
        if ua.artwork_type == wanted and ua.url:
            return ua.url
    # 2. Valid GameArtwork — native sources preferred
    native_url = None
    sgdb_url = None
    for art in entry.release.artwork:
        if art.artwork_type == wanted and art.is_valid and art.url:
            if art.source in ("steam", "psn"):
                if native_url is None:
                    native_url = art.url
            elif sgdb_url is None:
                sgdb_url = art.url
    return native_url or sgdb_url


templates.env.filters["grid_cover_url"] = _grid_cover_url


def _shown_cover_source(entry, orientation: str) -> str | None:
    """An entry's own cover or, when a game in a collection has none, its
    collection's. For showing only: what decides whether to look for a cover
    asks for the entry's own (`grid_cover_url`)."""
    own = _grid_cover_source(entry, orientation)
    return own or (_grid_cover_source(entry.collections[0], orientation) if entry.collections else None)


templates.env.filters["shown_cover_url"] = lambda entry, orientation: artcache.serve(_shown_cover_source(entry, orientation))


def _playtime_human(minutes) -> str:
    """Convert an integer playtime in minutes to a Steam-style readable string.

    Format rules match Steam's library display convention:
      < 60 min:   "N minutes"     ("45 minutes")
      >= 60 min:  "X.Y hours"     ("4,507.2 hours") — one decimal, thousands sep
      0 / None:   ""
    """
    if not minutes:
        return ""
    total = int(minutes)
    if total < 60:
        return f"{total} minutes"
    hours = total / 60
    return f"{hours:,.1f} hours"


templates.env.filters["playtime_human"] = _playtime_human


def _html_unescape(s: str) -> str:
    """Unescape HTML entities in a string (e.g. ``&amp;`` → ``&``).
    Used in templates to clean Steam API text that sometimes contains
    encoded entities before Jinja2 re-escapes for safe HTML output."""
    return _html.unescape(s or "")


templates.env.filters["html_unescape"] = _html_unescape


def _completion_date(obj) -> str:
    """Format a Completion/ImportRow's completed_at according to its
    completed_at_precision ('day' | 'month' | 'year' | None). completed_at
    itself always holds a full date (fabricated day/month for coarser
    precision, for sorting) — this controls what's actually shown so a
    historical import that only knew "2012" doesn't render as a fake
    "January 1, 2012"."""
    d = getattr(obj, "completed_at", None)
    if not d:
        return "Unknown"
    precision = getattr(obj, "completed_at_precision", None) or "day"
    if precision == "year":
        return str(d.year)
    if precision == "month":
        return d.strftime("%B %Y")
    return d.strftime("%B %-d, %Y")


def _long_date(value) -> str:
    """A plain "YYYY-MM-DD" (or date) as "March 8, 2024".

    Same shape completion_date renders, but that one takes a Completion and
    reads its precision field. These dates arrive as ISO strings sliced off
    Sony's timestamps, and ISO is not what this app shows a human anywhere else.
    """
    if not value:
        return ""
    if isinstance(value, str):
        try:
            value = datetime.date.fromisoformat(value[:10])
        except ValueError:
            return value
    return value.strftime("%B %-d, %Y")


templates.env.filters["long_date"] = _long_date


def _short_date(value) -> str:
    """An ISO date as "Nov 18, 2026": what the date fields show (#231).

    app.js's cgtDate formats the same way once someone types or picks a date,
    so the server's first render and the client's agree. Anything that isn't
    an ISO date is passed through so the field shows it rather than blanking.
    """
    if not value:
        return ""
    if isinstance(value, str):
        try:
            value = datetime.date.fromisoformat(value[:10])
        except ValueError:
            return value
    return value.strftime("%b %-d, %Y")


templates.env.filters["short_date"] = _short_date


def _stack_cards(rows: list, active_offset: int = 0) -> list[tuple]:
    """Order a card-stack window for PAINTING: deepest first, active last.

    Returns (row, offset) pairs. The offset is signed — negative for the pile
    you have worked through, positive for the pile ahead — and it used to be
    inferred from the loop position, which forced the template to render in
    queue order.

    Queue order is the wrong paint order. A view transition lifts every named
    element into a flat set of ::view-transition-group pseudo-elements and
    paints THOSE IN DOM ORDER — z-index does not apply to them. So the card one
    ahead in the queue painted on top of the card actually arriving, and since
    the cards are 900px wide and sit 18px apart, it covered it completely for
    the whole transition. You saw the wrong game, then it snapped to the right
    one when the transition ended and the real z-index took over.

    Emitting deepest-first fixes it in both places at once: the live DOM and the
    transition agree, because later siblings paint on top and the active card is
    now the last one. Nothing moves on screen as a result — the cards are
    absolutely positioned by transform, so DOM order is free.

    Shared, not PSN-specific: match review and import review stack cards the
    same way and need the same ordering when they get view transitions.
    """
    numbered = [(r, i - active_offset) for i, r in enumerate(rows)]
    # Stable, so a card and its mirror on the other side keep left-then-right.
    return sorted(numbered, key=lambda c: -abs(c[1]))


templates.env.globals["stack_cards"] = _stack_cards

templates.env.filters["completion_date"] = _completion_date


def _completion_month(obj) -> str:
    """Ballpark variant of completion_date: month + year (or bare year for
    year-precision rows). Used where a list only needs 'a sense of the
    years', e.g. the import review completion slats."""
    d = getattr(obj, "completed_at", None)
    if not d:
        return "Unknown"
    if (getattr(obj, "completed_at_precision", None) or "day") == "year":
        return str(d.year)
    return d.strftime("%B %Y")


templates.env.filters["completion_month"] = _completion_month


def _titles_differ(a, b) -> bool:
    """Whether two titles are meaningfully different — judged by the same
    normalization the import matcher uses, so typographic noise (curly vs
    straight apostrophes, ™, dash styles) never flags an 'uncertain match'
    the matcher itself considered exact."""
    na = importer._normalize_title(str(a or ""))
    nb = importer._normalize_title(str(b or ""))
    # Spaceless comparison mirrors the matcher's exact tier (BLADECHIMERA
    # vs Blade Chimera) — if the matcher calls it exact, don't flag it.
    return na != nb and na.replace(" ", "") != nb.replace(" ", "")


templates.env.filters["titles_differ"] = _titles_differ


def _release_year(release) -> str | None:
    """Best-effort release year for disambiguating identically-titled
    entries (the two Preys, both 'Prey (Steam)'). Steam appdetails first,
    IGDB metadata as fallback; None renders as nothing."""
    raw = getattr(release, "raw_data", None) or {}
    date_str = (((raw.get("appdetails") or {}).get("release_date")) or {}).get("date") or ""
    m = re.search(r"(?:19|20)\d{2}", date_str)
    if m:
        return m.group(0)
    year = (raw.get("igdb") or {}).get("year")
    return str(year) if year else None


templates.env.filters["release_year"] = _release_year


_URL_RE = re.compile(r"https?://[^\s<]+")


def _linkify(text: str | None) -> Markup:
    """Escape text, then turn bare http(s):// URLs into clickable links.
    Escaping happens first so the filter is safe to use directly in place
    of Jinja's normal auto-escaping — nothing in the input can inject HTML,
    only recognized URL substrings become anchor tags."""
    if not text:
        return Markup("")
    escaped = str(escape(text))

    def _replace(m: re.Match) -> str:
        url = m.group(0)
        return f'<a href="{url}" target="_blank" rel="noopener noreferrer">{url}</a>'

    return Markup(_URL_RE.sub(_replace, escaped))


templates.env.filters["linkify"] = _linkify


# The nav badge. It used to show match review's pending COUNT, which was
# reasonable when that was the only queue and misleading once it was the
# smallest of three: "1" in the nav while import review held 580 and PSN review
# 589. A count answers "how much", and the nav is the wrong place for that --
# the Tools page has the numbers.
#
# What the nav can usefully say is "something new is waiting". That has to be
# TIME-based, not count-based: if dismissing remembered the counts, working a
# queue from its own page would drop the total below the remembered one, and
# the next handful of genuinely new rows would never light it up. So: looking
# at the Tools page (or any review page) stamps a last-seen time in a cookie,
# and the badge shows whenever any queue holds a pending row created after
# that stamp. Processing rows never affects it. Only arrivals do.
_TOOLS_SEEN_COOKIE = "cgt-tools-seen"


def _tools_seen_at(request) -> "datetime.datetime | None":
    raw = request.cookies.get(_TOOLS_SEEN_COOKIE) if request is not None else None
    if not raw:
        return None
    try:
        return datetime.datetime.fromisoformat(raw)
    except ValueError:
        return None


def _tools_attention(db: Session, user: models.User, seen: "datetime.datetime | None") -> dict:
    """Per-queue pending totals and how many arrived since `seen`.

    None for `seen` means never looked, so everything pending counts as new.
    """

    def _split(q, created_col):
        total = q.count()
        new = q.filter(created_col > seen).count() if seen is not None else total
        return total, new

    match_q = (
        db.query(models.SyncMatchCandidate)
        .join(models.UserLibraryEntry, models.SyncMatchCandidate.manual_entry_id == models.UserLibraryEntry.id)
        .filter(models.UserLibraryEntry.user_id == user.id, models.SyncMatchCandidate.status == "pending")
    )
    import_q = db.query(models.ImportCandidate).filter(
        models.ImportCandidate.user_id == user.id, models.ImportCandidate.status == "pending"
    )
    psn_q = db.query(models.PsnReviewCandidate).filter(
        models.PsnReviewCandidate.user_id == user.id, models.PsnReviewCandidate.status == "pending"
    )
    queues = []
    for label, href, q, col in (
        ("Match review", "/tools/match-review", match_q, models.SyncMatchCandidate.created_at),
        ("Import review", "/tools/import/review", import_q, models.ImportCandidate.created_at),
        ("PSN review", "/tools/psn-review", psn_q, models.PsnReviewCandidate.created_at),
    ):
        total, new = _split(q, col)
        queues.append({"label": label, "href": href, "total": total, "new": new})
    return {"queues": queues, "new": sum(q["new"] for q in queues)}


# The pages that count as having looked. Landing on any of these stamps the
# cookie (middleware in main.py) and renders as though it were already stamped,
# so the badge never shows on the page that clears it.
TOOLS_LOOKED_PATHS = frozenset({"/tools", "/tools/match-review", "/tools/import/review", "/tools/psn-review"})


def _base_ctx(db: Session, user: models.User, request=None) -> dict:
    """Common context vars injected into every full-page response."""
    looking = request is not None and request.url.path in TOOLS_LOOKED_PATHS
    seen = datetime.datetime.now(datetime.UTC) if looking else _tools_seen_at(request)
    return {
        "pending_matches": match_review.pending_count(db, user),
        "tools_attention": _tools_attention(db, user, seen),
    }


def stamp_tools_seen(response) -> None:
    """Record that the user has looked at what needs attention."""
    response.set_cookie(
        _TOOLS_SEEN_COOKIE,
        datetime.datetime.now(datetime.UTC).isoformat(),
        max_age=60 * 60 * 24 * 365,
        samesite="lax",
    )


# How long Steam appdetails can sit before we consider it stale enough to
# auto-refresh on next detail-pane open. 7 days balances "user sees current
# data when they actually look" against burning API calls on every click.
_METADATA_STALENESS_DAYS = 7


def _needs_metadata_refresh(release) -> bool:
    """True when a release's cached metadata is missing or stale, so the detail
    pane can fire a background refresh on open. Steam refreshes appdetails;
    PSN refreshes the PS Store record (its own 30-day window, #168). Other
    sources have nothing to refresh against."""
    if release.source == "psn":
        from . import psn_store

        return psn_store.store_is_stale(release)
    if release.source != "steam" or not release.external_id:
        return False
    fetched_at = release.metadata_fetched_at
    if fetched_at is None:
        return True
    # SQLite stores DateTime columns as offset-naive even though our model
    # declares tz-aware. Treat any naive value as UTC so the subtraction
    # below doesn't blow up the entire detail pane (which it did, returning
    # a 500 and rendering as a blank offcanvas).
    if fetched_at.tzinfo is None:
        fetched_at = fetched_at.replace(tzinfo=datetime.UTC)
    age = datetime.datetime.now(datetime.UTC) - fetched_at
    return age.days >= _METADATA_STALENESS_DAYS


# Steam category IDs worth surfacing in the detail pane. Filters out store
# housekeeping entries (Steam Cloud, Trading Cards, Family Sharing) and the
# accessibility sub-tags Steam added in their 2024 revamp.
_GAMEPLAY_CATEGORY_IDS = {
    1,  # Multi-player
    2,  # Single-player
    9,  # Co-op
    18,  # Partial Controller Support
    24,  # Shared/Split Screen
    27,  # Cross-Platform Multiplayer
    28,  # Full controller support
    31,  # VR Support
    36,  # Online PvP
    38,  # Online Co-op
    39,  # Shared/Split Screen Co-op
    44,  # Remote Play Together
    49,  # PvP
    53,  # VR Supported
    54,  # VR Only
}


_STEAM_DATE_FORMATS = [
    "%b %d, %Y",  # "Aug 12, 2016"   ← most common US format
    "%B %d, %Y",  # "August 12, 2016"
    "%d %b, %Y",  # "28 May, 2026"   ← day-first with comma (UK/EU locale)
    "%d %B, %Y",  # "28 May, 2026"   full month name
    "%d %b %Y",  # "28 May 2026"    no comma
    "%d %B %Y",  # "28 May 2026"    full month, no comma
    "%b %Y",  # "Aug 2016"       month + year only
    "%B %Y",  # "August 2016"
]


def _normalize_steam_date(raw: str) -> str:
    """Normalize Steam's free-form release date strings to 'Mon D, YYYY'.

    Steam has no enforced format — titles come back as 'Aug 12, 2016',
    '28 May, 2026', '28 May 2026', 'Q2 2024', 'Coming soon', etc. We try
    the common parse patterns and fall back to the raw string for anything
    we can't handle (quarter strings, 'Coming soon', bare years).
    """
    if not raw:
        return raw
    for fmt in _STEAM_DATE_FORMATS:
        try:
            dt = datetime.datetime.strptime(raw.strip(), fmt)
            # Month+year-only: omit the day so we don't invent one.
            if "%d" not in fmt:
                return dt.strftime("%B %Y")
            return dt.strftime("%B %-d, %Y")
        except ValueError:
            continue
    return raw  # Q1 2024, Coming soon, bare year, etc. — pass through as-is


def _extract_igdb_meta(release: "models.GameRelease") -> dict:
    """Pull IGDB metadata from release.description and release.raw_data['igdb'].

    Returns a dict with keys: summary, genres, year.
    Callers should guard with `if igdb_meta.summary` etc.
    """
    igdb = (release.raw_data or {}).get("igdb") or {}
    return {
        "summary": release.description or "",
        "genres": igdb.get("genres") or [],
        "year": igdb.get("year"),
    }


def _extract_steam_meta(appdetails: dict) -> dict:
    """Pull display-ready fields from a cached appdetails payload.

    Returns a dict with only the keys that have usable values — callers
    (templates) should guard with `if steam_meta.x` rather than assume
    presence. Publisher is omitted when it matches the developer exactly
    (very common for indie studios).
    """
    genres = [g["description"] for g in (appdetails.get("genres") or [])]
    features = [c["description"] for c in (appdetails.get("categories") or []) if c.get("id") in _GAMEPLAY_CATEGORY_IDS]
    devs = appdetails.get("developers") or []
    pubs = appdetails.get("publishers") or []

    metacritic = appdetails.get("metacritic") or {}
    release_date = _normalize_steam_date((appdetails.get("release_date") or {}).get("date") or "")

    return {
        "released": release_date,
        "developers": devs,
        "publishers": pubs,
        "genres": genres,
        "features": features,
        "metacritic_score": metacritic.get("score"),
        "metacritic_url": metacritic.get("url"),
        "website": (appdetails.get("website") or "").strip() or None,
    }


def _extract_psn_store_meta(release: "models.GameRelease") -> dict:
    """Display-ready fields from a cached PS Store record (`raw_data['store']`,
    #168) — the PSN counterpart to _extract_steam_meta. Returns {} when there's
    no record or the product was delisted, so templates can guard on the whole
    dict as well as individual keys."""
    store = (release.raw_data or {}).get("store") or {}
    if not store or store.get("not_found"):
        return {}

    released = None
    raw_date = store.get("release_date")
    if raw_date:
        try:
            dt = datetime.datetime.fromisoformat(str(raw_date).replace("Z", "+00:00"))
            released = f"{dt.strftime('%b')} {dt.day}, {dt.year}"
        except ValueError:
            released = str(raw_date)[:10]

    return {
        "released": released,
        "publisher": store.get("publisher"),
        "genres": store.get("genres") or [],
        "rating": store.get("rating"),
        "rating_count": store.get("rating_count"),
        "description": (store.get("description") or "").strip() or None,
        "languages": store.get("languages") or [],
    }


# Subscription services a copy can come from. Owned copies get no badge; a
# digital copy you only have through a sub gets one. Keyed by service id so
# Nintendo Switch Online / Game Pass drop in as data, not new render logic.
SUBSCRIPTION_SERVICES = {
    "ps_plus": {"label": "PS Plus", "icon": "ps_plus"},
}


def _entitlement_service(release) -> dict | None:
    """The subscription this copy came from, or None when it's owned outright.
    Detection is per-source: PSN marks catalog titles with membership=PS_PLUS."""
    if release.source == "psn" and (release.raw_data or {}).get("membership") == "PS_PLUS":
        return SUBSCRIPTION_SERVICES["ps_plus"]
    return None


def _extract_entitlement_meta(entry) -> dict:
    """The detail pane's entitlement line: the subscription a copy came from, or
    nothing when it's owned outright (#164).

    Digital-vs-physical was tried and removed: PSN cannot see disc ownership at
    all (a disc surfaces only as whatever digital entitlement it granted), so
    the field was unknowable at the source, had no consumer in the app, and
    generated most of the PSN import review's noise. Ownership-vs-subscription
    is the half that answers a real question.
    """
    return {"service": _entitlement_service(entry.release)}


_STEAM_CDN_BASE = "https://cdn.akamai.steamstatic.com/steam/apps"


def _steam_appid(release) -> str | None:
    return release.external_id if release and release.source == "steam" else None


def _build_detail_pane_visuals(db: Session, entry, game, release) -> dict:
    """Compute the visual chrome (hero, logo, header, parent info) for a
    library detail pane render. Centralized so both library and completion
    detail endpoints use the same logic.

    Resolution order (per art type):
      1. UserArtwork for this entry  — explicit user pick
      2. Valid GameArtwork for this release — native sources (steam/psn) first

    For DLC, the parent's hero/logo are the right fallback default since Steam
    rarely issues distinct art for DLC appids. A game in a collection, DLC or
    not, borrows the collection's only until its own is found: `find_hero` and
    `find_logo` say to look. The logo comes only with the hero, so a game's own
    hero never has the collection's name on it.
    """
    parent_release = None
    parent_game = None
    parent_entry_id = None
    if game.parent_id:
        parent_release = (
            db.query(models.GameRelease)
            .options(joinedload(models.GameRelease.artwork), joinedload(models.GameRelease.game))
            .filter(models.GameRelease.game_id == game.parent_id, models.GameRelease.source == "steam")
            .first()
        )
        if parent_release:
            parent_game = parent_release.game
            # Find the user's library entry for the parent (if they own it) so
            # the breadcrumb can swap the pane to the parent's detail.
            parent_entry = db.query(models.UserLibraryEntry).filter_by(user_id=entry.user_id, release_id=parent_release.id).first()
            if parent_entry:
                parent_entry_id = parent_entry.id
    elif entry.collections:
        # In several collections, this is the first; the pane links them all.
        parent_release = entry.collections[0].release
        parent_game = parent_release.game
        parent_entry_id = entry.collections[0].id

    collection = entry.collections[0] if entry.collections else None

    def _user_art_url(art_type: str, owner=entry) -> str | None:
        """First UserArtwork URL for this entry matching art_type."""
        for ua in owner.user_artwork if owner else ():
            if ua.artwork_type == art_type and ua.url:
                return ua.url
        return None

    def _art_url(rel, art_type: str) -> str | None:
        """Best valid GameArtwork URL for a release.

        Priority: steam/psn (first-party) > igdb (official) > sgdb (community).
        """
        if not rel:
            return None
        native = None  # steam / psn
        igdb_url = None  # igdb official art
        sgdb_url = None  # sgdb / other
        for art in rel.artwork:
            if art.artwork_type == art_type and art.is_valid and art.url:
                if art.source in ("steam", "psn"):
                    if native is None:
                        native = art.url
                elif art.source == "igdb":
                    if igdb_url is None:
                        igdb_url = art.url
                elif sgdb_url is None:
                    sgdb_url = art.url
        return native or igdb_url or sgdb_url

    def _steam_logo_url(rel) -> str | None:
        # Logo isn't captured as GameArtwork — construct it from the appid.
        # May 404; handled client-side by onerror auto-fetch from SGDB.
        if not rel or rel.source != "steam" or not rel.external_id:
            return None
        return f"{_STEAM_CDN_BASE}/{rel.external_id}/logo.png"

    # Header (460x215): UserArtwork pick > valid GameArtwork(cover_h)
    header_url = _user_art_url("cover_h") or _art_url(release, "cover_h")
    fallback_header_url = _user_art_url("cover_h", collection) or _art_url(parent_release, "cover_h")

    # Hero (~1920x620): UserArtwork pick > valid GameArtwork(hero)
    hero_url = _user_art_url("hero") or _art_url(release, "hero")
    fallback_hero_url = _user_art_url("hero", collection) or _art_url(parent_release, "hero")

    # Logo (transparent PNG): UserArtwork pick > Steam CDN constructed URL. A DLC
    # that's a game in a collection is a piece of the collection to Steam, with
    # no logo there.
    logo_url = _user_art_url("logo") or (None if collection and game.is_dlc else _steam_logo_url(release))
    fallback_logo_url = _user_art_url("logo", collection) or _steam_logo_url(parent_release)
    if collection and hero_url:
        fallback_logo_url = None

    # Compute a "subtitle" for DLC display_title — what's left after stripping
    # Parent appid — shown alongside the parent name in the parent row of
    # the metadata block. Just the Steam external_id; safe to be None.
    parent_appid = _steam_appid(parent_release)

    # Contextual label + chip class for the parent relationship.
    # The template uses these to render the label as a colored chip
    # ([DLC FOR] peach / [IN COLLECTION] teal) instead of plain muted text,
    # so the relationship has the same visual punch as the entry-type chips
    # in the badges row above. parent_label_class maps to the existing
    # .tag-badge variant for that color.
    parent_label = None
    parent_label_class = None
    if parent_game:
        if game.is_dlc and parent_entry_id not in [c.id for c in entry.collections]:
            parent_label = "Base Game"
            parent_label_class = "tag-dlc"
        else:
            parent_label = "Collection"
            parent_label_class = "tag-in-collection"

    # parent_release_id + parent_edit_label are used by the Edit button in the
    # detail pane to pre-fill the edit modal's parent search input.
    parent_release_id = parent_release.id if parent_release else None
    parent_edit_label = f"{parent_game.display_title} ({parent_release.platform})" if parent_game and parent_release else ""

    # Each URL as the local cached copy once there is one (#142). Beyond here
    # they're only shown or tested for truthiness, which the swap keeps.
    serve = artcache.serve
    return {
        "header_url": serve(header_url),
        "fallback_header_url": serve(fallback_header_url),
        "hero_url": serve(hero_url),
        "fallback_hero_url": serve(fallback_hero_url),
        "logo_url": serve(logo_url),
        "fallback_logo_url": serve(fallback_logo_url),
        "find_hero": not hero_url and bool(collection or not fallback_hero_url),
        "find_logo": not logo_url and bool(collection or not fallback_logo_url),
        "parent_game": parent_game,
        "parent_entry_id": parent_entry_id,
        "parent_appid": parent_appid,
        "other_collections": [(c, _steam_appid(c.release)) for c in entry.collections if c.id != parent_entry_id],
        "parent_label": parent_label,
        "parent_label_class": parent_label_class,
        "parent_release_id": parent_release_id,
        "parent_edit_label": parent_edit_label,
    }


def _platform_chips(db: Session, ids: list[int]) -> list[tuple[str, str]]:
    """(name, badge class) for IGDB platforms. DOS is PC; one the app has no
    platform for still gets its name."""
    ids = list(dict.fromkeys(6 if i == 13 else i for i in ids))
    known = {p.igdb_id: p for p in db.query(models.Platform).filter(models.Platform.igdb_id.in_(ids))}
    chips = []
    for i in ids:
        if i in known:
            chips.append((known[i].display_title, known[i].css_class))
        elif i in igdb.OLD_PLATFORMS:
            chips.append((igdb.OLD_PLATFORMS[i], "tag-source"))
    return chips


def _is_original(release, original: dict) -> bool:
    """This copy is on a system the game first came out on, so naming that
    system again says nothing. A Steam copy is the PC game."""
    here = release.platform_obj
    if here is None:
        return False
    return bool({here.igdb_id, *((6, 13) if here.name == "Steam" else ())} & set(original.get("platforms") or []))


def _name_label(db: Session, release) -> str:
    """What tells this copy from another game of the same name: the system it
    first came out on, or the year when it's a game of this platform."""
    original = (((release.raw_data or {}).get("igdb") or {}).get("history") or {}).get("original") or {}
    if original and not _is_original(release, original):
        chips = _platform_chips(db, original.get("platforms") or [])
        if chips:
            return chips[0][0]
    return _release_year(release) or ""


def _label_same_names(db: Session, entries) -> None:
    """Stamp `same_name` on entries that look like another one the user has: the
    same name on the same platform. Contra began as an arcade, an NES and a
    Famicom game, and all three are on Steam in one collection; Prey is from 2006
    and 2017. Only games count, with the DLC that are games in a collection. A
    label they'd all share is left out. Every screen shows it through the
    `same_name` filter; the rest of the names stay bare."""
    for e in entries:
        e.same_name = ""
    names = {e.title.lower() for e in entries if not e.release.game.is_dlc or e.collections}
    if not names:
        return
    shown = func.lower(func.coalesce(models.Game.display_name, models.Game.title))
    owned = (
        db.query(shown, models.GameRelease.platform_id)
        .select_from(models.UserLibraryEntry)
        .join(models.GameRelease, models.UserLibraryEntry.release_id == models.GameRelease.id)
        .join(models.Game, models.GameRelease.game_id == models.Game.id)
        .filter(
            models.UserLibraryEntry.user_id == entries[0].user_id,
            models.UserLibraryEntry.is_hidden.is_(False),
            or_(models.Game.is_dlc.is_(False), models.UserLibraryEntry.collections.any()),
        )
    )
    pairs = owned.filter(shown.in_(sorted(names))).group_by(shown, models.GameRelease.platform_id).having(func.count() > 1).all()
    if not pairs:
        return
    labels: dict[tuple, dict[int, str]] = {tuple(pair): {} for pair in pairs}
    for name, release in owned.filter(shown.in_(sorted({pair[0] for pair in pairs}))).with_entities(shown, models.GameRelease):
        if (name, release.platform_id) in labels:
            labels[name, release.platform_id][release.id] = _name_label(db, release)
    for e in entries:
        same = labels.get((e.title.lower(), e.release.platform_id), {})
        if len(set(same.values())) > 1:
            e.same_name = same.get(e.release_id, "")


templates.env.filters["same_name"] = lambda entry: getattr(entry, "same_name", "")


def _release_lines(db: Session, entry, steam_released: str, igdb_year, other: str = "") -> dict:
    """When this copy came out, then where and when the game first did, if that
    was somewhere else or another year.

    `pending` is True when IGDB hasn't been asked for the history yet."""
    release = entry.release
    saved = (release.raw_data or {}).get("igdb") or {}
    original = (saved.get("history") or {}).get("original") or {}
    released = steam_released
    if original:
        if not released and release.platform_obj is not None and release.platform_obj.name == "Steam":
            # Added by hand, so its store date is the collection's.
            sold_as = [e.release for e in entry.collections if e.release.source == "steam"]
            dates = [_extract_steam_meta((r.raw_data or {}).get("appdetails") or {})["released"] for r in sold_as]
            released = next((d for d in dates if d), "")
        here, year = _is_original(release, original), str(original.get("year") or "")
        released = released or other or (year if here else "")
        chips = [] if here else _platform_chips(db, original.get("platforms") or [])
        lines = [
            {"label": "Released", "chips": [], "text": released},
            {"label": "Original platform", "chips": chips, "text": ""},
            {"label": "Originally released", "chips": [], "text": "" if here and year in str(released) else year},
        ]
    else:
        lines = [{"label": "Released", "chips": [], "text": released or igdb_year or other}]
    return {
        "lines": [line for line in lines if line["chips"] or line["text"]],
        "pending": bool(release.game.igdb_id) and "history" not in saved,
    }


def _library_detail_context(db: Session, entry, current_user) -> dict:
    """The library detail pane's data for one entry. Shared by the pane itself
    and match review's merge preview (#221), so the preview IS the pane rather
    than a copy of it that falls behind every time the pane gains a field."""
    game = entry.release.game

    # Its DLC, and the games in it if it's a collection: two separate lists.
    # DLC is per store: a base game shared by Steam and PSN (Control Ultimate
    # Edition) must not show the other store's DLC. Members already belong to
    # one copy, whatever platform they're on.
    def children(*belongs) -> list[models.UserLibraryEntry]:
        return (
            db.query(models.UserLibraryEntry)
            .options(
                joinedload(models.UserLibraryEntry.release).joinedload(models.GameRelease.game),
                joinedload(models.UserLibraryEntry.release).selectinload(models.GameRelease.artwork),
                joinedload(models.UserLibraryEntry.release).joinedload(models.GameRelease.platform_obj),
                selectinload(models.UserLibraryEntry.user_artwork),
            )
            .join(models.GameRelease)
            .join(models.Game)
            .filter(models.UserLibraryEntry.user_id == current_user.id, *belongs)
            .order_by(models.Game.title)
            .all()
        )

    # A DLC that is a game in this collection is listed there, not twice.
    dlc_entries = (
        []
        if game.is_dlc
        else children(
            models.Game.parent_id == game.id,
            models.GameRelease.source == entry.release.source,
            ~models.UserLibraryEntry.collections.any(models.UserLibraryEntry.id == entry.id),
        )
    )
    member_entries = children(models.UserLibraryEntry.collections.any(models.UserLibraryEntry.id == entry.id))
    _label_same_names(db, [entry, *member_entries])

    appdetails = (entry.release.raw_data or {}).get("appdetails") or {}
    steam_meta = _extract_steam_meta(appdetails)
    igdb_meta = _extract_igdb_meta(entry.release)
    psn_meta = _extract_psn_store_meta(entry.release)
    return {
        "entry": entry,
        "game": game,
        "release": entry.release,
        "appdetails": appdetails,
        "steam_meta": steam_meta,
        "igdb_meta": igdb_meta,
        "psn_meta": psn_meta,
        "release_lines": _release_lines(db, entry, steam_meta["released"], igdb_meta["year"], psn_meta.get("released") or ""),
        "entitlement_meta": _extract_entitlement_meta(entry),
        "dlc_entries": dlc_entries,
        "member_entries": member_entries,
        "completions": sorted(entry.completions, key=lambda c: c.completed_at, reverse=True),
        "achievement_sets": achievements.views_for(db, current_user.id, entry.release) if current_user else [],
        "current_user": current_user,
        **_build_detail_pane_visuals(db, entry, game, entry.release),
    }


def _load_collections(db: Session, entries) -> None:
    """Fill `collections` on every entry in one query, not one per row."""
    ids = [e.id for e in entries]
    loaded = (
        db.query(models.collection_members.c.member_entry_id, models.UserLibraryEntry)
        .join(models.UserLibraryEntry, models.UserLibraryEntry.id == models.collection_members.c.collection_entry_id)
        .options(joinedload(models.UserLibraryEntry.release).joinedload(models.GameRelease.game))
        .filter(models.collection_members.c.member_entry_id.in_(ids))
        .order_by(models.UserLibraryEntry.id)
    )
    found: dict[int, list] = {}
    for member_id, collection in loaded:
        found.setdefault(member_id, []).append(collection)
    for e in entries:
        set_committed_value(e, "collections", found.get(e.id, []))


def _attach_parent_fallbacks(db: Session, entries, current_user=None) -> None:
    """For each entry whose game has a parent (DLC -> base game), look up the
    parent's Steam artwork and stamp `_fallback_v` / `_fallback_h` URLs onto
    the entry as transient attributes. Templates read these and emit them as
    `data-fallback` so cgtCoverFallback() can degrade to parent art when the
    DLC's own cover/header 404s.

    Also stamps `_parent_label` and `_parent_release_id` for the edit modal:
    the parent's display title + platform, and its release ID in the user's
    library. Requires current_user to look up the library entry — omit (or
    pass None) for callers where the user isn't available (completions pane).

    A game in a collection has a label the same way; its cover comes from
    `shown_cover_url`.

    One batched query per data type — avoids N+1 across long lists."""
    _load_collections(db, entries)
    _label_same_names(db, entries)

    def parent_of(e) -> int | None:
        return e.release.game.parent_id or (e.collections[0].release.game_id if e.collections else None)

    parent_ids = {pid for e in entries if (pid := parent_of(e))}
    parent_art: dict[int, dict[str, str | None]] = {}
    parent_meta: dict[int, dict] = {}  # game_id → {label, release_id}

    if parent_ids:
        rows = (
            db.query(models.GameRelease)
            .options(joinedload(models.GameRelease.artwork))
            .filter(
                models.GameRelease.game_id.in_(parent_ids),
                models.GameRelease.source == "steam",
            )
            .all()
        )
        for r in rows:
            d: dict[str, str | None] = {"cover_v": None, "cover_h": None}
            for art in r.artwork:
                if art.artwork_type in d and not d[art.artwork_type] and art.is_valid:
                    d[art.artwork_type] = art.url
            parent_art[r.game_id] = d

        if current_user is not None:
            # One query: find the user's library entry for each parent game so
            # the edit modal can pre-select the right release.
            parent_entries = (
                db.query(models.UserLibraryEntry)
                .options(joinedload(models.UserLibraryEntry.release).joinedload(models.GameRelease.game))
                .join(models.GameRelease)
                .filter(
                    models.UserLibraryEntry.user_id == current_user.id,
                    models.GameRelease.game_id.in_(parent_ids),
                )
                .all()
            )
            for pe in parent_entries:
                game = pe.release.game
                parent_meta[game.id] = {
                    "label": f"{game.display_title} ({pe.release.platform})",
                    "release_id": pe.release.id,
                }

    for e in entries:
        parent_id = parent_of(e)
        p = parent_art.get(parent_id) if parent_id and not e.collections else None
        e._fallback_v = (p or {}).get("cover_v")
        e._fallback_h = (p or {}).get("cover_h")
        meta = parent_meta.get(parent_id) if parent_id else None
        e._parent_label = meta["label"] if meta else ""
        e._parent_release_id = meta["release_id"] if meta else ""
        if e.collections and not e.release.game.parent_id:
            # The copy it's actually in, when the collection is owned twice.
            release = e.collections[0].release
            e._parent_label = f"{release.game.display_title} ({release.platform})"
            e._parent_release_id = release.id


def _get_all_platforms(db: Session) -> list[models.Platform]:
    """Return all Platform rows ordered by name for dropdown/datalist use."""
    return (
        db.query(models.Platform)
        .options(joinedload(models.Platform.aliases), joinedload(models.Platform.family))
        .order_by(models.Platform.name)
        .all()
    )


def get_web_user(request: Request, db: Session = Depends(get_db)) -> models.User:
    """Dependency for page routes — raises RequiresLoginException instead of 401."""
    from .main import RequiresLoginException

    token = request.cookies.get("session")
    user = users.get_user_by_token(db, token) if token else None
    if not user:
        raise RequiresLoginException()
    return user


# Import-candidate badge counts — rendered in nav/home/library as well as on
# the import review page itself, so they live here rather than in pages_import.
_IMPORT_TABS = ("add_to_existing", "create_new", "needs_review")


def _import_confirmed_count(db: Session, user_id: int) -> int:
    return (
        db.query(models.ImportCandidate)
        .filter(models.ImportCandidate.user_id == user_id, models.ImportCandidate.status == "confirmed")
        .count()
    )


def _import_dismissed_count(db: Session, user_id: int) -> int:
    return (
        db.query(models.ImportCandidate)
        .filter(models.ImportCandidate.user_id == user_id, models.ImportCandidate.status == "dismissed")
        .count()
    )


def _import_tab_counts(db: Session, user_id: int) -> dict[str, int]:
    counts: dict[str, int] = dict.fromkeys(_IMPORT_TABS, 0)
    rows = (
        db.query(models.ImportCandidate.proposed_action, func.count())
        .filter(models.ImportCandidate.user_id == user_id, models.ImportCandidate.status == "pending")
        .group_by(models.ImportCandidate.proposed_action)
        .all()
    )
    for action, count in rows:
        if action in counts:
            counts[action] = count
    return counts


# List-page view-mode resolution (list / grid_v / grid_h). Shared because both
# the library and completions pages resolve view_mode the same way.
VIEW_MODES = {"list", "grid_v", "grid_h"}


def remembered_filters(request: Request, prefix: str, fields: Mapping[str, Any]) -> dict[str, Any]:
    """Fill filter values from cookies when the user opted in (#189).

    Opt-in: nothing is remembered unless `cgt-<prefix>-remember` is "1", which
    the toolbar checkbox sets. Unchecking it deletes the value cookies outright
    rather than leaving them to surprise someone later.

    COOKIES, not localStorage — deliberately, and this was settled the hard way
    in PR #123. The server cannot read localStorage, so the page would render
    unfiltered and JS would re-apply the filter afterwards: a visible flash plus
    a wasted round-trip. Grid size/gap/borderless legitimately use localStorage
    because they are pure CSS and never change what the server renders; filters
    are the opposite. See the same reasoning in pages_import.py.

    An explicit query param always wins — that's the user changing a filter
    right now, and it must never be overridden by a stored value.

    Booleans are stored as "1"/absent. Values are written with
    encodeURIComponent client-side (platform names contain spaces), so they are
    unquoted here.
    """
    if request.cookies.get(f"cgt-{prefix}-remember") != "1":
        return dict(fields)
    qp = request.query_params
    out: dict[str, Any] = {}
    for name, current in fields.items():
        if name in qp:
            out[name] = current
            continue
        raw = request.cookies.get(f"cgt-{prefix}-{name}")
        if raw is None:
            out[name] = current
        elif isinstance(current, bool):
            out[name] = raw == "1"
        else:
            out[name] = unquote(raw)
    return out


def _resolve_view_mode(request: Request, query_value: str | None, cookie_name: str, allowed: set[str] | None = None) -> str:
    """Resolve the effective view_mode for a list page.

    Order of precedence:
      1. Explicit `?view_mode=X` in the URL (user just clicked the toggle).
      2. The persisted cookie set by the toolbar JS — this is the fix for
         the "list flashes briefly before flipping to grid" lag, since the
         server now renders the right view on first paint.
      3. Default "list".

    Falls back to "list" on junk values from any source.

    `allowed` names the modes this page has; it defaults to the grid/list set
    the library and completions use. PSN review's toggle is list/card, and
    folding its view into the opt-in "Remember filters" bundle instead of using
    this meant the view was only remembered if you had also ticked a checkbox
    about FILTERS — which is not what a view toggle is. Which layout you prefer
    is a display preference, and every other list page in the app persists it
    unconditionally.
    """
    modes = allowed or VIEW_MODES
    if query_value:
        return query_value if query_value in modes else "list"
    cookie_value = request.cookies.get(cookie_name)
    if cookie_value in modes:
        return cookie_value
    return "list"


# Library list query + its view/sort option lists. Shared: the library routes
# (pages_library) and the home/tools dashboards (pages.py) both build the same
# filtered query, so it lives here rather than coupling the two modules.
VIEW_OPTIONS = ["default", "dlc", "collections", "in_collection", "manual", "all"]
SORT_OPTIONS = ["name", "recently_played"]


def _build_lib_query(
    db: Session,
    user: "models.User",
    q: str,
    platform: str,
    view: str,
    sort: str,
    show_hidden: bool,
    missing_art: bool,
    view_mode: str,
):
    """Build and filter the library query.

    Returns (base_q, view, sort) with view/sort normalisation applied.
    Shared by library_page (full render) and library_more (scroll continuation).
    """
    base_q = (
        db.query(models.UserLibraryEntry)
        .join(models.UserLibraryEntry.release)
        .join(models.GameRelease.game)
        .options(
            contains_eager(models.UserLibraryEntry.release).contains_eager(models.GameRelease.game),
            contains_eager(models.UserLibraryEntry.release).selectinload(models.GameRelease.artwork),
            contains_eager(models.UserLibraryEntry.release).joinedload(models.GameRelease.platform_obj),
            selectinload(models.UserLibraryEntry.user_artwork),
        )
        .filter(models.UserLibraryEntry.user_id == user.id)
        .order_by(func.coalesce(models.Game.display_name, models.Game.title).collate("NOCASE"))
    )
    if sort not in SORT_OPTIONS:
        sort = "name"
    if sort == "recently_played":
        base_q = base_q.order_by(None).order_by(models.UserLibraryEntry.last_played_at.desc().nulls_last())
    if not show_hidden:
        base_q = base_q.filter(models.UserLibraryEntry.is_hidden == False)
    q = q.strip()
    if q:
        base_q = base_q.filter(models.title_search(q, models.Game.title, models.Game.display_name))
    if platform:
        # platform param is either "pid:<id>" (linked) or a raw string (unlinked)
        if platform.startswith("pid:"):
            try:
                pid = int(platform[4:])
                base_q = base_q.filter(models.GameRelease.platform_id == pid)
            except ValueError:
                pass
        else:
            base_q = base_q.filter(models.GameRelease.platform == platform)
    if view not in VIEW_OPTIONS:
        view = "default"
    if view == "default":
        # A DLC in a collection is one of its games (SEGA Mega Drive, Halo: MCC).
        base_q = base_q.filter(or_(models.Game.is_dlc == False, models.UserLibraryEntry.collections.any()))
    elif view == "dlc":
        base_q = base_q.filter(models.Game.is_dlc == True)
    elif view == "collections":
        base_q = base_q.filter(models.Game.is_collection == True)
    elif view == "in_collection":
        base_q = base_q.filter(models.UserLibraryEntry.collections.any())
    elif view == "manual":
        base_q = base_q.filter(models.UserLibraryEntry.import_source == "manual")
    if missing_art:
        art_type = "cover_v" if view_mode == "grid_v" else "cover_h"
        has_user_art_ids = (
            db.query(models.UserArtwork.entry_id)
            .filter(
                models.UserArtwork.artwork_type == art_type,
                models.UserArtwork.entry_id.isnot(None),
                models.UserArtwork.url.isnot(None),
            )
            .scalar_subquery()
        )
        has_art_release_ids = (
            db.query(models.GameArtwork.release_id)
            .filter(
                models.GameArtwork.artwork_type == art_type,
                models.GameArtwork.is_valid.is_(True),
                # NOT IN against a subquery containing NULL is never true, so a
                # single NULL release_id silently made "missing artwork" return
                # nothing at all. Seven such rows existed for cover_v, which is
                # why the vertical view reported 0 missing while hundreds were;
                # cover_h happened to have none, so the horizontal view worked
                # and hid it. Same guard the user-artwork subquery above has.
                models.GameArtwork.release_id.isnot(None),
            )
            .scalar_subquery()
        )
        base_q = base_q.filter(
            models.UserLibraryEntry.id.not_in(has_user_art_ids),
            models.GameRelease.id.not_in(has_art_release_ids),
        )
    return base_q, view, sort
