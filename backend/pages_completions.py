"""Completions routes: the completions list/grid page, its game search, logging a
completion, the +1 increment and existing-check helpers, deletion, and the
completion detail pane, and the mosaic of covers.

Moved verbatim out of `pages.py` — no behaviour changes.
"""

import datetime
import logging
import os
import secrets
import time
from dataclasses import dataclass

from fastapi import APIRouter, Depends, Form, HTTPException, Query, Request
from fastapi.responses import JSONResponse, Response
from sqlalchemy import func
from sqlalchemy.orm import Session, contains_eager, joinedload

from . import achievements, models, mosaic
from . import steamgriddb as sgdb
from .models import get_db
from .pages_common import (
    _attach_parent_fallbacks,
    _base_ctx,
    _build_detail_pane_visuals,
    _extract_igdb_meta,
    _extract_steam_meta,
    _get_all_platforms,
    _grid_cover_source,
    _needs_metadata_refresh,
    _release_lines,
    _resolve_view_mode,
    _short_date,
    get_web_user,
    remembered_filters,
    templates,
)

router = APIRouter()
logger = logging.getLogger(__name__)

DOWNLOADS_DIR = os.path.expanduser("~/Downloads")

COMPLETIONS_SORT_OPTIONS = ["date_desc", "date_asc", "title_asc", "title_desc"]
COMPLETIONS_RANGES = ("year", "last_year", "all", "custom")


def _iso_or_none(value: str) -> datetime.date | None:
    """A date field's ISO value, or None. The client validates before sending;
    this is the safety net, so a bad value is ignored rather than a 500."""
    try:
        return datetime.date.fromisoformat(value) if value else None
    except ValueError:
        return None


def _completions_range(date_range: str, completed_from: str, completed_to: str):
    """(range, from, to) for the Completions date filter (#231).

    "This year" is the default and is applied here, never written into the date
    fields: they only matter for "Custom", and are blank otherwise. A request
    with dates but no range (an old link) counts as Custom.
    """
    if date_range not in COMPLETIONS_RANGES:
        date_range = "custom" if (completed_from or completed_to) else "year"
    year = datetime.date.today().year
    if date_range == "year":
        return date_range, datetime.date(year, 1, 1), None
    if date_range == "last_year":
        return date_range, datetime.date(year - 1, 1, 1), datetime.date(year - 1, 12, 31)
    if date_range == "all":
        return date_range, None, None
    return date_range, _iso_or_none(completed_from), _iso_or_none(completed_to)


def _filtered_completions(
    db: Session,
    user: models.User,
    q: str,
    platform: str,
    date_from: datetime.date | None,
    date_to: datetime.date | None,
    sort: str,
) -> list[models.Completion]:
    """The completions these filters match, in list order. Shared by the page
    and the mosaic, so the image is always what's on screen."""
    completions_q = (
        db.query(models.Completion)
        .join(models.Completion.library_entry)
        .join(models.UserLibraryEntry.release)
        .join(models.GameRelease.game)
        .options(
            # selectinload on artwork so the grid view + list-row thumbs don't N+1.
            contains_eager(models.Completion.library_entry)
            .contains_eager(models.UserLibraryEntry.release)
            .contains_eager(models.GameRelease.game),
            contains_eager(models.Completion.library_entry)
            .contains_eager(models.UserLibraryEntry.release)
            .selectinload(models.GameRelease.artwork),
            contains_eager(models.Completion.library_entry)
            .contains_eager(models.UserLibraryEntry.release)
            .joinedload(models.GameRelease.platform_obj),
            contains_eager(models.Completion.library_entry).selectinload(models.UserLibraryEntry.user_artwork),
        )
        .filter(models.Completion.user_id == user.id)
    )
    if q:
        completions_q = completions_q.filter(models.title_search(q, models.Game.title, models.Game.display_name))
    if platform:
        completions_q = completions_q.filter(models.GameRelease.platform == platform)
    if date_from:
        completions_q = completions_q.filter(models.Completion.completed_at >= date_from)
    if date_to:
        completions_q = completions_q.filter(models.Completion.completed_at <= date_to)
    # sort_order preserves the original spreadsheet row order for historical
    # imports (manual/sync completions have sort_order NULL). It's a tiebreaker
    # within an equal completed_at, never a substitute for it — two rows the
    # sheet listed 1-2-3 in the same month must stay in that relative order.
    # Critically, "that relative order" flips with the primary direction: in
    # a newest-first list, row 2 (completed later that same day) is the more
    # recent one and belongs ABOVE row 1, so the tiebreaker must also run
    # descending — sorting it ascending regardless of direction put row 1
    # above row 2 even under "newest first", which reads backwards. is_(None)
    # sorts False (has a value) before True (NULL) so nulls always land last
    # regardless of direction.
    newest_first = sort in ("date_desc", "title_asc", "title_desc")
    if sort in ("title_asc", "title_desc"):
        title_col = func.coalesce(models.Game.display_name, models.Game.title).collate("NOCASE")
        completions_q = completions_q.order_by(
            title_col.asc() if sort == "title_asc" else title_col.desc(),
            models.Completion.completed_at.desc(),
            models.Completion.sort_order.is_(None),
            models.Completion.sort_order.desc() if newest_first else models.Completion.sort_order.asc(),
        )
    else:
        completions_q = completions_q.order_by(
            models.Completion.completed_at.desc() if sort == "date_desc" else models.Completion.completed_at.asc(),
            models.Completion.sort_order.is_(None),
            models.Completion.sort_order.desc() if newest_first else models.Completion.sort_order.asc(),
            models.Completion.id.desc(),
        )
    return completions_q.all()


@router.get("/completions")
def completions_page(
    request: Request,
    q: str = Query(""),
    platform: str = Query(""),
    date_range: str = Query("", alias="range"),
    completed_from: str = Query(""),
    completed_to: str = Query(""),
    view_mode: str | None = Query(None),
    sort: str = Query("date_desc"),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_web_user),
):
    # Resolved from query → cookie → default (see _resolve_view_mode docstring).
    view_mode = _resolve_view_mode(request, view_mode, "cgt-completions-view-mode")

    # Opt-in sticky filters (#189). `q` excluded for the same reason as the
    # library: a remembered search string is surprising, a remembered platform
    # or sort is not. The range and its two dates are one setting: a Custom
    # range is remembered with its dates, and if the request carries any of the
    # three (a click, or an old link with only dates), none come from cookies.
    _dates = {"range": date_range, "completed_from": completed_from, "completed_to": completed_to}
    _remember = {"platform": platform, "sort": sort}
    if not any(k in request.query_params for k in _dates):
        _remember.update(_dates)
    _f = {**_dates, **remembered_filters(request, "completions", _remember)}
    platform, sort = _f["platform"], _f["sort"]
    date_range, completed_from, completed_to = _f["range"], _f["completed_from"], _f["completed_to"]
    date_range, date_from, date_to = _completions_range(date_range, completed_from, completed_to)
    if date_range != "custom":
        completed_from = completed_to = ""
    q = q.strip()
    if sort not in COMPLETIONS_SORT_OPTIONS:
        sort = "date_desc"
    completions = _filtered_completions(db, current_user, q, platform, date_from, date_to, sort)
    # An empty list is either a brand-new account or filters that match nothing
    # (the this-year default included); the page says which.
    has_completions = bool(completions) or (
        db.query(models.Completion.id).filter(models.Completion.user_id == current_user.id).first() is not None
    )
    # Reuse the library fallback helper — it expects a list of UserLibraryEntry
    # objects, so pass each completion's library_entry. Dedupe on entry.id so
    # entries with multiple completions don't get processed twice.
    _attach_parent_fallbacks(db, list({c.library_entry.id: c.library_entry for c in completions}.values()))
    comp_platforms = (
        db.query(models.GameRelease.platform)
        .join(models.UserLibraryEntry, models.GameRelease.id == models.UserLibraryEntry.release_id)
        .join(models.Completion, models.UserLibraryEntry.id == models.Completion.library_entry_id)
        .filter(models.Completion.user_id == current_user.id)
        .distinct()
        .order_by(models.GameRelease.platform)
        .all()
    )
    comp_platform_list = [p[0] for p in comp_platforms]
    return templates.TemplateResponse(
        request=request,
        name="completions.html",
        context={
            "current_user": current_user,
            "platforms": _get_all_platforms(db),  # suggestions in the pane's Edit game
            "completions": completions,
            "has_completions": has_completions,
            "today": datetime.date.today().isoformat(),
            "q": q,
            "platform": platform,
            "date_range": date_range,
            "completed_from": completed_from,
            "completed_to": completed_to,
            "comp_platforms": comp_platform_list,
            "view_mode": view_mode,
            "sort": sort,
            **_base_ctx(db, current_user, request),
        },
    )


# ── Mosaic (#137) ────────────────────────────────────────────────────────────


@dataclass
class _Mosaic:
    covers: list[mosaic.Cover]
    repeats: int  # further completions of a game already in it
    title: str
    filename: str
    options: dict


def _mosaic_request(
    q: str = Query(""),
    platform: str = Query(""),
    date_range: str = Query("", alias="range"),
    completed_from: str = Query(""),
    completed_to: str = Query(""),
    sort: str = Query("date_desc"),
    shape: str = Query("v", pattern="^[vh]$"),
    per_row: int = Query(0, ge=0, le=mosaic.MAX_PER_ROW),
    gap: int = Query(0, ge=0, le=mosaic.MAX_GAP),
    borders: bool = Query(False),
    align: str = Query("left", pattern="^(left|center|right)$"),
    strip: bool = Query(False),
    size: str = Query("standard", pattern="^(standard|high)$"),
    fmt: str = Query("png", pattern="^(png|jpg)$"),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_web_user),
) -> _Mosaic:
    """The page's filters plus the popup's options. Filters come from the
    request alone: the popup sends what's on screen, so cookies stay out."""
    date_range, date_from, date_to = _completions_range(date_range, completed_from, completed_to)
    completions = _filtered_completions(db, current_user, q.strip(), platform, date_from, date_to, sort)
    # One cover per game, however many times it was finished, where it first shows.
    by_game: dict[int, models.UserLibraryEntry] = {}
    for c in completions:
        by_game.setdefault(c.library_entry.release.game_id, c.library_entry)
    entries = list(by_game.values())
    _attach_parent_fallbacks(db, entries)
    view = "grid_v" if shape == "v" else "grid_h"
    covers = [
        # Only horizontal covers borrow the base game's, as in the grid.
        mosaic.Cover(
            e.release.game.display_title,
            tuple(u for u in (_grid_cover_source(e, view), e._fallback_h if shape == "h" else None) if u),
        )
        for e in entries
    ]
    if date_range in ("year", "last_year") and date_from:
        when = str(date_from.year)
    elif date_from or date_to:
        when = " – ".join(_short_date(d) if d else "…" for d in (date_from, date_to))
    else:
        when = ""
    games = f"{len(covers)} game{'' if len(covers) == 1 else 's'} completed"
    return _Mosaic(
        covers=covers,
        repeats=len(completions) - len(covers),
        title=" · ".join(p for p in (when, platform, games) if p),
        # Only a year goes in the file name: the rest could hold any character.
        filename=f"Completed games {when}" if when.isdigit() else "Completed games",
        options={
            "shape": shape,
            "per_row": per_row,
            "gap": gap,
            "borders": borders,
            "align": align,
            "strip": strip,
            "size": size,
            "fmt": fmt,
        },
    )


def _mosaic_layout(m: _Mosaic, preview: bool = False) -> mosaic.Layout:
    if not m.covers:
        raise HTTPException(404, "No completions match these filters.")
    o, n = m.options, len(m.covers)
    width = mosaic.preview_width(n, o["shape"], o["per_row"]) if preview else mosaic.SIZES[o["size"]]
    return mosaic.layout(n, o["shape"], o["per_row"], width, o["strip"], o["gap"], o["align"], o["borders"])


def _mosaic_file(m: _Mosaic) -> bytes:
    return mosaic.encode(mosaic.render(m.covers, _mosaic_layout(m), m.title), m.options["fmt"])


@router.get("/completions/mosaic")
def mosaic_info(m: _Mosaic = Depends(_mosaic_request)):
    """What the popup says about the image it's previewing."""
    if not m.covers:
        return JSONResponse({"games": 0})
    plan = _mosaic_layout(m)
    return JSONResponse(
        {
            "games": plan.count,
            "repeats": m.repeats,
            "title": m.title,
            "per_row": plan.per_row,
            "max_per_row": min(mosaic.MAX_PER_ROW, plan.count),
            "even": mosaic.even_rows(plan.count, plan.shape),
            "rows": plan.rows,
            "last_row": plan.last_row,
            "width": plan.width,
            "height": plan.height,
        }
    )


@router.get("/completions/mosaic/preview")
def mosaic_preview(m: _Mosaic = Depends(_mosaic_request)):
    im = mosaic.render(m.covers, _mosaic_layout(m, preview=True), m.title, preview=True)
    return Response(mosaic.encode(im, "jpg"), media_type="image/jpeg", headers={"Cache-Control": "no-store"})


# Images ready to be fetched: token -> (when it was asked for, what to draw).
_mosaic_links: dict[str, tuple[float, _Mosaic]] = {}
_MOSAIC_LINK_SECONDS = 15 * 60


@router.post("/completions/mosaic/link")
def mosaic_link(m: _Mosaic = Depends(_mosaic_request)):
    """A short-lived address for the finished image. A browser downloads it. In
    the desktop app the shell fetches it, after asking where to save it, and the
    shell has no session: the unguessable token stands in for one."""
    if not m.covers:
        raise HTTPException(404, "No completions match these filters.")
    now = time.monotonic()
    for old in [t for t, (made, _) in list(_mosaic_links.items()) if now - made > _MOSAIC_LINK_SECONDS]:
        _mosaic_links.pop(old, None)
    token = secrets.token_urlsafe(24)
    _mosaic_links[token] = (now, m)
    return JSONResponse({"url": f"/completions/mosaic/file/{token}", "name": f"{m.filename}.{m.options['fmt']}"})


@router.get("/completions/mosaic/file/{token}")
def mosaic_file(token: str):
    made, m = _mosaic_links.get(token, (0.0, None))
    if m is None or time.monotonic() - made > _MOSAIC_LINK_SECONDS:
        raise HTTPException(404, "That image has expired.")
    fmt = m.options["fmt"]
    return Response(
        _mosaic_file(m),
        media_type="image/jpeg" if fmt == "jpg" else "image/png",
        headers={"Content-Disposition": f'attachment; filename="{m.filename}.{fmt}"', "Cache-Control": "no-store"},
    )


@router.post("/completions/mosaic")
def mosaic_save(m: _Mosaic = Depends(_mosaic_request)):
    """Save straight to Downloads: for a desktop app built before it had a save
    window. The server and the person using it are on the same machine."""
    fmt = m.options["fmt"]
    try:
        name = mosaic.save(_mosaic_file(m), DOWNLOADS_DIR, m.filename, fmt)
    except OSError as e:
        logger.warning("mosaic: could not save: %s", e)
        raise HTTPException(500, "Couldn’t write to your Downloads folder.") from e
    return JSONResponse({"name": name})


@router.get("/completions/games/search")
def search_completion_games(
    request: Request,
    q: str = Query("", min_length=0),
    include_hidden: str = Query(""),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_web_user),
):
    q = q.strip()
    if not q:
        return templates.TemplateResponse(
            request=request,
            name="partials/completion_game_results.html",
            context={"results": []},
        )
    results = (
        db.query(models.UserLibraryEntry)
        .join(models.UserLibraryEntry.release)
        .join(models.GameRelease.game)
        .options(contains_eager(models.UserLibraryEntry.release).contains_eager(models.GameRelease.game))
        .filter(
            models.UserLibraryEntry.user_id == current_user.id,
            ~models.UserLibraryEntry.played_as.has(),
            *([models.UserLibraryEntry.is_hidden == False] if not include_hidden else []),  # noqa: E712
            models.title_search(q, models.Game.title, models.Game.display_name, word_start=True),
        )
        .order_by(models.Game.title)
        .limit(40)
        .all()
    )
    seen: set[tuple] = set()
    unique: list[models.UserLibraryEntry] = []
    for entry in results:
        key = (entry.release.game_id, entry.release.platform)
        if key not in seen:
            seen.add(key)
            unique.append(entry)
    return templates.TemplateResponse(
        request=request,
        name="partials/completion_game_results.html",
        context={"results": unique[:20]},
    )


@router.post("/completions/log")
def log_completion(
    request: Request,
    library_entry_id: int = Form(...),
    completed_at: str = Form(...),
    playthroughs: str = Form("1"),
    notes: str = Form(""),
    completion_id: int | None = Form(None),
    view_mode: str = Form("list"),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_web_user),
):
    chosen = db.get(models.UserLibraryEntry, library_entry_id)
    if chosen is not None:
        library_entry_id = chosen.for_completions.id
    if completion_id:
        completion = (
            db.query(models.Completion)
            .filter(
                models.Completion.id == completion_id,
                models.Completion.user_id == current_user.id,
            )
            .first()
        )
        if not completion:
            return templates.TemplateResponse(
                request=request,
                name="partials/completion_row.html",
                context={},
                status_code=404,
            )
        completion.library_entry_id = library_entry_id
        completion.completed_at = datetime.date.fromisoformat(completed_at)
        completion.playthroughs = playthroughs.strip() or None
        completion.notes = notes.strip() or None
        db.commit()
        db.refresh(completion)
        if view_mode == "none":  # logged from a game's pane: there's no list to update
            return Response(status_code=204)
        _vm = view_mode if view_mode in ("list", "grid_h", "grid_v") else "list"
        _tmpl = "partials/completion_card.html" if _vm in ("grid_h", "grid_v") else "partials/completion_row.html"
        response = templates.TemplateResponse(
            request=request,
            name=_tmpl,
            context={"completion": completion, "view_mode": _vm},
        )
        response.headers["HX-Retarget"] = f"#completion-{completion.id}"
        response.headers["HX-Reswap"] = "outerHTML"
        return response

    completion = models.Completion(
        user_id=current_user.id,
        library_entry_id=library_entry_id,
        completed_at=datetime.date.fromisoformat(completed_at),
        playthroughs=playthroughs.strip() or None,
        notes=notes.strip() or None,
    )
    db.add(completion)
    db.commit()
    db.refresh(completion)

    entry = completion.library_entry
    sgdb.auto_fetch_grid(db, current_user, entry, orientation="h")
    sgdb.auto_fetch_grid(db, current_user, entry, orientation="v")
    db.refresh(entry)
    if view_mode == "none":
        return Response(status_code=204)

    view_mode = view_mode if view_mode in ("list", "grid_h", "grid_v") else "list"
    if view_mode in ("grid_h", "grid_v"):
        tmpl = "partials/completion_card.html"
    else:
        tmpl = "partials/completion_row.html"

    return templates.TemplateResponse(
        request=request,
        name=tmpl,
        context={"completion": completion, "view_mode": view_mode},
    )


@router.post("/completions/{completion_id}/increment")
def increment_completion(
    request: Request,
    completion_id: int,
    view_mode: str = Form("list"),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_web_user),
):
    """Bump playthroughs by 1 on an existing completion. Returns the updated row/card."""
    completion = (
        db.query(models.Completion)
        .options(
            joinedload(models.Completion.library_entry).joinedload(models.UserLibraryEntry.release).joinedload(models.GameRelease.game),
            joinedload(models.Completion.library_entry)
            .joinedload(models.UserLibraryEntry.release)
            .selectinload(models.GameRelease.artwork),
            joinedload(models.Completion.library_entry).selectinload(models.UserLibraryEntry.user_artwork),
        )
        .filter_by(id=completion_id, user_id=current_user.id)
        .first()
    )
    if not completion:
        return Response(status_code=404)
    try:
        current = int(str(completion.playthroughs or "1").rstrip("+").strip())
    except ValueError:
        current = 1
    completion.playthroughs = str(current + 1)
    db.commit()
    db.refresh(completion)
    _vm = view_mode if view_mode in ("list", "grid_h", "grid_v") else "list"
    tmpl = "partials/completion_card.html" if _vm in ("grid_h", "grid_v") else "partials/completion_row.html"
    return templates.TemplateResponse(
        request=request,
        name=tmpl,
        context={"completion": completion, "view_mode": _vm},
    )


@router.get("/completions/check-existing")
def check_existing_completion(
    library_entry_id: int = Query(...),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_web_user),
):
    """Check if a library entry has a completion in the current calendar year.
    Returns the most recent one if found, so the modal can show a nudge."""
    year_start = datetime.date(datetime.date.today().year, 1, 1)
    existing = (
        db.query(models.Completion)
        .filter(
            models.Completion.user_id == current_user.id,
            models.Completion.library_entry_id == library_entry_id,
            models.Completion.completed_at >= year_start,
        )
        .order_by(models.Completion.completed_at.desc())
        .first()
    )
    if not existing:
        return JSONResponse({"exists": False})
    return JSONResponse(
        {
            "exists": True,
            "id": existing.id,
            "completed_at": existing.completed_at.isoformat(),
            "playthroughs": existing.playthroughs or "1",
            "notes": existing.notes or "",
        }
    )


@router.delete("/completions/{completion_id}")
def delete_completion(
    completion_id: int,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_web_user),
):
    completion = (
        db.query(models.Completion)
        .filter(
            models.Completion.id == completion_id,
            models.Completion.user_id == current_user.id,
        )
        .first()
    )
    if completion:
        db.delete(completion)
        db.commit()
    return Response(status_code=200)


@router.get("/completions/{completion_id}/detail")
def completion_detail(
    request: Request,
    completion_id: int,
    fresh_open: bool = Query(False),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_web_user),
):
    """Slide-out detail pane for a Completion. Mirrors the library detail pane
    but focused on the completion (date, playthroughs, notes) rather than the
    library entry, with a link to view the parent library entry's pane."""
    completion = (
        db.query(models.Completion)
        .options(
            joinedload(models.Completion.library_entry).joinedload(models.UserLibraryEntry.release).joinedload(models.GameRelease.game),
            joinedload(models.Completion.library_entry).joinedload(models.UserLibraryEntry.release).joinedload(models.GameRelease.artwork),
            joinedload(models.Completion.library_entry).selectinload(models.UserLibraryEntry.user_artwork),
        )
        .filter_by(id=completion_id, user_id=current_user.id)
        .first()
    )
    if not completion:
        return Response(status_code=404)

    entry = completion.library_entry
    release = entry.release
    game = release.game

    # All this user's completions for the same library entry, so the pane can
    # show "this is your 2nd of 3 logged completions" context.
    sibling_completions = (
        db.query(models.Completion)
        .filter_by(library_entry_id=entry.id, user_id=current_user.id)
        .order_by(models.Completion.completed_at.desc())
        .all()
    )

    visuals = _build_detail_pane_visuals(db, entry, game, release)
    appdetails = (release.raw_data or {}).get("appdetails") or {}
    steam_meta, igdb_meta = _extract_steam_meta(appdetails), _extract_igdb_meta(release)

    return templates.TemplateResponse(
        request=request,
        name="partials/completion_detail.html",
        context={
            "completion": completion,
            "entry": entry,
            "release": release,
            "game": game,
            "appdetails": appdetails,
            "steam_meta": steam_meta,
            "igdb_meta": igdb_meta,
            "release_lines": _release_lines(db, entry, steam_meta["released"], igdb_meta["year"]),
            "sibling_completions": sibling_completions,
            "achievement_sets": achievements.views_for(db, current_user.id, release),
            "needs_refresh": _needs_metadata_refresh(release),
            "fresh_open": fresh_open,
            "current_user": current_user,
            **visuals,
        },
    )
