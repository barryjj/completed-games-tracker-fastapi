"""Page routes.

Shared infrastructure (templates, filters, context/visual helpers) lives in
`pages_common`; match-review routes live in `pages_match_review`; historical-import
routes live in `pages_import`; completions routes live in `pages_completions`;
account/settings routes live in `pages_account`; library routes live in
`pages_library`. What remains here is auth, the home/tools dashboards, and the
per-entry logo-position routes.
"""

import asyncio
import datetime

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import RedirectResponse, Response
from sqlalchemy import func
from sqlalchemy.orm import Session, contains_eager

from . import achievements as _achievements
from . import artcache, models, users
from . import psn as _psn
from .models import get_db
from .pages_common import (
    _base_ctx,
    _build_lib_query,
    _import_tab_counts,
    get_web_user,
    templates,
)

router = APIRouter()


# --- Auth ---

# Explicit expiry so the session survives WebView restarts: the Tauri (WKWebView)
# shell discards no-expiry "session cookies" on every app quit — browsers restore
# them, which is why the missing max_age never showed up there.
_SESSION_MAX_AGE = 180 * 24 * 60 * 60  # 180 days


@router.get("/login")
def login_page(request: Request):
    return templates.TemplateResponse(request=request, name="login.html")


@router.get("/signup")
def signup_page(request: Request):
    return templates.TemplateResponse(request=request, name="signup.html")


@router.post("/signup")
def signup_submit(
    request: Request,
    username: str = Form(...),
    password: str = Form(...),
    password_confirm: str = Form(...),
    db: Session = Depends(get_db),
):
    if password != password_confirm:
        return templates.TemplateResponse(
            request=request,
            name="signup.html",
            context={"error": "Passwords do not match", "username": username},
            status_code=422,
        )
    if not users.username_available(db, username.strip()):
        return templates.TemplateResponse(
            request=request,
            name="signup.html",
            context={"error": "That username is already taken", "username": username},
            status_code=422,
        )
    u = users.signup_user(db, username.strip(), password)
    response = RedirectResponse("/", status_code=302)
    response.set_cookie("session", u.api_token, httponly=True, samesite="lax", max_age=_SESSION_MAX_AGE)
    return response


@router.post("/login")
def login_submit(
    request: Request,
    username: str = Form(...),
    password: str = Form(...),
    db: Session = Depends(get_db),
):
    user = users.authenticate(db, username, password)
    if not user:
        return templates.TemplateResponse(
            request=request,
            name="login.html",
            context={"error": "Invalid username or password"},
            status_code=401,
        )
    response = RedirectResponse("/", status_code=302)
    response.set_cookie("session", user.api_token, httponly=True, samesite="lax", max_age=_SESSION_MAX_AGE)
    return response


@router.get("/logout")
def logout():
    response = RedirectResponse("/login", status_code=302)
    response.delete_cookie("session")
    return response


# --- Account ---


def _steam_counts(db: Session, user: models.User) -> dict | None:
    """Return {'games': N, 'dlc': N, 'total': N} for the user's Steam library, or None
    if Steam isn't connected. Used by the Tools page's Steam sync card."""
    if not user.steam_id64:
        return None
    rows = (
        db.query(models.Game.is_dlc, func.count(models.UserLibraryEntry.id))
        .join(models.GameRelease, models.GameRelease.game_id == models.Game.id)
        .join(models.UserLibraryEntry, models.UserLibraryEntry.release_id == models.GameRelease.id)
        .filter(
            models.UserLibraryEntry.user_id == user.id,
            models.GameRelease.source == "steam",
        )
        .group_by(models.Game.is_dlc)
        .all()
    )
    games = sum(count for is_dlc, count in rows if not is_dlc)
    dlc = sum(count for is_dlc, count in rows if is_dlc)
    return {"games": games, "dlc": dlc, "total": games + dlc}


def _psn_counts(db: Session, user: models.User) -> dict | None:
    """Return {'games': N} for the user's PSN library, or None if PSN isn't set
    up. Used by the Tools page's PSN sync card."""
    if not user.psn_npsso:
        return None
    total = (
        db.query(func.count(models.UserLibraryEntry.id))
        .join(models.GameRelease, models.UserLibraryEntry.release_id == models.GameRelease.id)
        .filter(
            models.UserLibraryEntry.user_id == user.id,
            models.GameRelease.source == "psn",
        )
        .scalar()
    )
    return {"games": total or 0}


def _psn_pending(db: Session, user: models.User) -> int:
    """Games waiting on a PSN decision — both queues, since they're two tabs of
    one page and a card showing only half the work is a card that lies."""
    if not user.psn_npsso:
        return 0
    # Counting by BUILDING every row cost 4.6s on a 567-row queue and was the
    # whole of the Tools page's load time — every other helper on that page
    # totals under 70ms.
    cross = _psn.count_pending_review_rows(db, user.id)
    played = len([r for r in _psn.played_only_rows(db, user.id) if not r["decision"]])
    return cross + played


# The tiers PSN defines, in the order the legend reads.
_TROPHY_TIERS = ("platinum", "gold", "silver", "bronze")
_ACHIEVEMENT_SOURCES = (("steam", "Steam"), ("psn", "PlayStation"))


def _achievement_summary(db: Session, user_id: int) -> dict | None:
    """What the account has earned, for the Home widget (#136, #222).

    None until a sync has recorded a set -- the widget is absent rather than
    a card of zeros. Totals read the account's per-set summaries, which the
    syncs write for every set the source reports: a game in review, a PC
    copy with no Steam game yet, a PS5 set also played on Steam -- each
    counted once, because the set is the account's and not the copy's.
    Recent unlocks read the per-account rows and resolve their game through
    the ownership lookup.
    """
    sets = (
        db.query(models.UserAchievementSet).filter(models.UserAchievementSet.user_id == user_id, models.UserAchievementSet.total > 0).all()
    )
    if not sets:
        return None
    by_source: dict[str, dict] = {}
    tiers = {t: {"earned": 0, "total": 0} for t in _TROPHY_TIERS}
    for row in sets:
        side = by_source.setdefault(row.source, {"earned": 0, "total": 0})
        side["earned"] += row.earned
        side["total"] += row.total
        for t, counts in (row.tiers or {}).items():
            if t in tiers:
                tiers[t]["earned"] += int(counts.get("earned") or 0)
                tiers[t]["total"] += int(counts.get("total") or 0)
    sources = [(label, by_source[key]) for key, label in _ACHIEVEMENT_SOURCES if key in by_source]
    return {
        "earned": sum(side["earned"] for _, side in sources),
        "total": sum(side["total"] for _, side in sources),
        "perfect": sum(1 for row in sets if row.earned >= row.total),
        "tracked": len(sets),
        "platinums": tiers["platinum"]["earned"],
        "sources": [
            {"label": label, "css": models._platform_heuristic_css(label), "earned": side["earned"], "total": side["total"]}
            for label, side in sources
        ],
        "tiers": [{"tier": t, **tiers[t]} for t in _TROPHY_TIERS if tiers[t]["total"]],
        "recent": _achievements.recent_unlocks(db, user_id),
    }


# TODO(phase 3): user-configurable yearly goal — hardcoded until widget
# customization lands (see ROADMAP "Home / Tools / Settings restructure").
_YEARLY_GOAL = 52


@router.get("/")
def home_page(
    request: Request,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_web_user),
):
    """Home v1 (restructure phase 2): landing page with a static set of stat
    widgets — completions this year vs. goal, library totals, recent
    completions, needs-attention counts. Pin/customize is phase 3."""
    year = datetime.date.today().year
    comp_base = db.query(models.Completion).filter(models.Completion.user_id == current_user.id)
    completions_this_year = comp_base.filter(func.strftime("%Y", models.Completion.completed_at) == str(year)).count()
    # Per-month counts for the current year (mini bar strip on the This-year
    # widget). Always 12 slots; future months render as stubs client-side.
    month_rows = (
        comp_base.with_entities(func.strftime("%m", models.Completion.completed_at), func.count())
        .filter(func.strftime("%Y", models.Completion.completed_at) == str(year))
        .group_by(func.strftime("%m", models.Completion.completed_at))
        .all()
    )
    completions_by_month = [0] * 12
    for m, n in month_rows:
        completions_by_month[int(m) - 1] = n
    recent_completions = (
        comp_base.join(models.Completion.library_entry)
        .join(models.UserLibraryEntry.release)
        .join(models.GameRelease.game)
        .options(
            contains_eager(models.Completion.library_entry)
            .contains_eager(models.UserLibraryEntry.release)
            .contains_eager(models.GameRelease.game),
            contains_eager(models.Completion.library_entry)
            .contains_eager(models.UserLibraryEntry.release)
            .joinedload(models.GameRelease.platform_obj),
            contains_eager(models.Completion.library_entry)
            .contains_eager(models.UserLibraryEntry.release)
            .selectinload(models.GameRelease.artwork),
            contains_eager(models.Completion.library_entry).selectinload(models.UserLibraryEntry.user_artwork),
        )
        # Same ordering contract as the completions page's date sort: date
        # first, spreadsheet row order as the same-date tiebreaker.
        .order_by(
            models.Completion.completed_at.desc(),
            models.Completion.sort_order.asc().nulls_last(),
            models.Completion.id.desc(),
        )
        # More than ever fit: the card's height comes from its tallest
        # sibling, and .cgt-fill-list shows only the whole rows that fit it
        # (theme.css), so the card fills to the bottom whatever that is.
        .limit(30)
        .all()
    )
    library_total = _build_lib_query(db, current_user, "", "", "default", "name", False, False, "list")[0].count()
    # Platform breakdown of the same default view, so the rows sum to the
    # headline total. Grouped by platform_id (multiple raw strings can map to
    # one linked Platform); unlinked entries group by their raw string.
    breakdown_rows = (
        _build_lib_query(db, current_user, "", "", "default", "name", False, False, "list")[0]
        .with_entities(
            models.GameRelease.platform_id,
            models.GameRelease.platform,
            func.count(models.UserLibraryEntry.id),
        )
        .group_by(models.GameRelease.platform_id, models.GameRelease.platform)
        .all()
    )
    counts: dict = {}
    raw_labels: dict = {}
    for pid, raw, n in breakdown_rows:
        key = ("pid", pid) if pid else ("raw", raw)
        counts[key] = counts.get(key, 0) + n
        raw_labels[key] = raw
    pids = [k[1] for k in counts if k[0] == "pid"]
    pmap = {p.id: p for p in db.query(models.Platform).filter(models.Platform.id.in_(pids)).all()} if pids else {}
    platform_breakdown = []
    for key, n in sorted(counts.items(), key=lambda kv: -kv[1]):
        kind, val = key
        if kind == "pid" and val in pmap:
            p = pmap[val]
            platform_breakdown.append({"label": p.display_title, "css": p.css_class, "value": f"pid:{val}", "count": n})
        else:
            label = raw_labels[key] or "Unknown"
            platform_breakdown.append({"label": label, "css": models._platform_heuristic_css(label), "value": label, "count": n})

    import_counts = _import_tab_counts(db, current_user.id)
    # Derived from what's already loaded — no extra queries. Fills the space the
    # "Open completions" button used to occupy.
    return templates.TemplateResponse(
        request=request,
        name="home.html",
        context={
            "current_user": current_user,
            "year": year,
            "yearly_goal": _YEARLY_GOAL,
            "completions_this_year": completions_this_year,
            "completions_by_month": completions_by_month,
            "current_month": datetime.date.today().month,
            "month_names": [
                "January",
                "February",
                "March",
                "April",
                "May",
                "June",
                "July",
                "August",
                "September",
                "October",
                "November",
                "December",
            ],
            "recent_completions": recent_completions,
            "library_total": library_total,
            "platform_breakdown": platform_breakdown,
            "import_counts": import_counts,
            "import_pending": sum(import_counts.values()),
            "psn_review_pending": _psn_pending(db, current_user),
            "missing_covers": _build_lib_query(db, current_user, "", "", "default", "name", False, True, "grid_v")[0].count(),
            "achievements": _achievement_summary(db, current_user.id),
            **_base_ctx(db, current_user, request),
        },
    )


@router.get("/tools")
def tools_page(
    request: Request,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_web_user),
):
    """Operations hub: recurring actions on the library (sync, match review,
    import, artwork) as cards. Replaces the action half of the old
    /integrations hub; configuration lives under /settings."""
    import_counts = _import_tab_counts(db, current_user.id)
    # Entries with no vertical cover (the canonical orientation) — same filter
    # the library's "Missing artwork" checkbox applies in grid_v.
    missing_q, _, _ = _build_lib_query(db, current_user, "", "", "default", "name", False, True, "grid_v")
    return templates.TemplateResponse(
        request=request,
        name="tools.html",
        context={
            "current_user": current_user,
            "steam_counts": _steam_counts(db, current_user),
            "psn_counts": _psn_counts(db, current_user),
            "psn_review_pending": _psn_pending(db, current_user),
            # The same numbers the PSN configure page's Review card shows, so
            # the two tiles say the same thing.
            "psn_review": _psn.page_counts(db, current_user) if current_user.psn_npsso else None,
            "import_counts": import_counts,
            "import_pending": sum(import_counts.values()),
            "missing_covers": missing_q.count(),
            **_base_ctx(db, current_user, request),
        },
    )


@router.get("/tools/artwork-cache")
async def artwork_cache_card(request: Request, current_user: models.User = Depends(get_web_user)):
    """The Artwork cache card's numbers (#142). Loaded after the page: they
    come from one pass over ~50k files, which shouldn't hold up Tools."""
    stats = await asyncio.to_thread(artcache.stats)
    stats["size"] = artcache.human_size(stats["bytes"])
    return templates.TemplateResponse(request=request, name="partials/_art_cache_stats.html", context={"s": stats})


def _art_cache_toast(request: Request, body: str) -> Response:
    """A toast, plus the event that makes the card re-read its numbers."""
    resp = templates.TemplateResponse(request=request, name="partials/_toast.html", context={"kind": "success", "body": body})
    resp.headers["HX-Trigger"] = "cgt-artcache-changed"
    return resp


@router.post("/tools/artwork-cache/clear")
async def artwork_cache_clear(request: Request, current_user: models.User = Depends(get_web_user)):
    removed = await asyncio.to_thread(artcache.clear)
    files = f"{removed:,} file" + ("" if removed == 1 else "s")
    return _art_cache_toast(request, f"Artwork cache cleared ({files}). Art reloads from the web as you browse.")


@router.post("/tools/artwork-cache/retry-failed")
async def artwork_cache_retry_failed(request: Request, current_user: models.User = Depends(get_web_user)):
    cleared = await asyncio.to_thread(artcache.retry_failed)
    if not cleared:
        return _art_cache_toast(request, "No failed images to retry.")
    images = f"{cleared:,} failed image" + ("" if cleared == 1 else "s")
    return _art_cache_toast(request, f"{images} will be tried again as pages show them.")


# Preset anchors for the detail-pane hero logo. Empty/absent = default
# (bottom-left); values outside this set are rejected.
_LOGO_POSITIONS = {"top-left", "top-center", "top-right", "center", "bottom-center", "bottom-right", "hidden"}


@router.post("/library/entries/{entry_id}/logo-position")
def set_logo_position(
    entry_id: int,
    position: str = Form(""),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_web_user),
):
    """Set (or clear) the hero-logo anchor for one library entry."""
    entry = (
        db.query(models.UserLibraryEntry)
        .filter(models.UserLibraryEntry.id == entry_id, models.UserLibraryEntry.user_id == current_user.id)
        .first()
    )
    if not entry:
        return Response(status_code=404)
    if position and position not in _LOGO_POSITIONS:
        return Response(status_code=422)
    entry.logo_position = position or None
    db.commit()
    return Response(status_code=204)


# Size presets for the detail-pane hero logo. Empty/absent = default size.
_LOGO_SCALES = {"small", "large", "xlarge"}


@router.post("/library/entries/{entry_id}/logo-scale")
def set_logo_scale(
    entry_id: int,
    scale: str = Form(""),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_web_user),
):
    """Set (or clear) the hero-logo size preset for one library entry."""
    entry = (
        db.query(models.UserLibraryEntry)
        .filter(models.UserLibraryEntry.id == entry_id, models.UserLibraryEntry.user_id == current_user.id)
        .first()
    )
    if not entry:
        return Response(status_code=404)
    if scale and scale not in _LOGO_SCALES:
        return Response(status_code=422)
    entry.logo_scale = scale or None
    db.commit()
    return Response(status_code=204)
