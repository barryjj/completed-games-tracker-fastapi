"""Match-review routes: reconciling a synced release against a manually-added
library entry (merge, keep-separate, bulk merge, clear dismissed).

Moved verbatim out of `pages.py` — no behaviour changes. The review logic itself
lives in `match_review.py`; this module is only the HTTP surface for it.
"""

import json as _json
import re
from urllib.parse import unquote, urlencode

from fastapi import APIRouter, Depends, Form, Query, Request
from fastapi.responses import HTMLResponse, Response
from sqlalchemy.orm import Session, joinedload, selectinload

from . import achievements, match_review, models
from .models import get_db
from .pages_common import (
    _base_ctx,
    _get_all_platforms,
    _library_detail_context,
    _resolve_view_mode,
    get_web_user,
    remembered_filters,
    templates,
)

router = APIRouter()


# PSN review lives under /tools, not /library: it is an operations queue like
# match review's sibling cards on the Tools hub, and the nav highlights by path
# prefix — under /library it lit up "Library" while the user was on a Tools page.
#
# The two PSN queues are tabs of one page: both are "PSN couldn't settle this,
# you decide", both are rows of the same psn_review_candidates table, and having
# one on Tools with the other buried in the config page was the scattered flow
# (#157).

# Per-queue sort options. Trophy progress is the discriminator for cross-play
# rows (two Crimsonland sets differ only by it); playtime is the one for
# played-only, where "did I actually play this" is the whole question.
_PSN_SORTS = {
    "cross_play": [("name", "Title"), ("progress", "Trophy progress"), ("platforms", "Platform count")],
    "played_only": [("name", "Title"), ("playtime", "Playtime"), ("recent", "Last played")],
}


def _psn_more_url(page: int, platform: str, q: str, sort: str, direction: str = "next") -> str:
    """One scroll page of the PSN review list, filters carried along.

    Same contract as /library/more: a sentinel swaps itself for a page's rows
    plus a fresh sentinel, so the filters have to survive or page 2 would
    show a different queue than page 1. direction="prev" is the sentinel at
    the TOP of a windowed list, fetching the page above.
    """
    params: dict[str, str] = {"page": str(page)}
    if platform:
        params["platform"] = platform
    if q:
        params["q"] = q
    if sort != "name":
        params["sort"] = sort
    if direction == "prev":
        params["dir"] = "prev"
    return "/tools/psn-review/more?" + urlencode(params)


def _sort_index_rows(rows: list[dict], sort: str) -> list[dict]:
    """Same ordering as _sort_review_rows, over the LIGHT index.

    Deliberately mirrors it key for key: the window is cut from this list, so
    if the two disagreed the card view would show a different row than the one
    the position claims.
    """
    if sort == "progress":
        return sorted(rows, key=lambda r: (-(r.get("progress") or 0), (r["name"] or "").casefold()))
    if sort == "platforms":
        return sorted(rows, key=lambda r: (-len(r.get("platforms") or []), (r["name"] or "").casefold()))
    return sorted(rows, key=lambda r: ((r["name"] or "").casefold(), r.get("set_index", 0)))


def _sort_review_rows(rows: list[dict], sort: str, kind: str) -> list[dict]:
    """Sort a review queue. Unknown keys fall back to title, so a stale URL
    can't produce an arbitrarily ordered page."""
    if sort == "progress":
        return sorted(rows, key=lambda r: (-(r.get("trophy_progress") or 0), (r["name"] or "").casefold()))
    if sort == "platforms":
        return sorted(rows, key=lambda r: (-len(r.get("options") or []), (r["name"] or "").casefold()))
    if sort == "playtime":
        return sorted(rows, key=lambda r: (-(r.get("minutes") or 0), (r["name"] or "").casefold()))
    if sort == "recent":
        return sorted(rows, key=lambda r: (r.get("last_played") or "", (r["name"] or "").casefold()), reverse=True)
    return sorted(rows, key=lambda r: ((r["name"] or "").casefold(), r.get("set_index", 0)))


# title_fix: a trophy-only entry whose NAME is suspect. Lives in the same
# queue as cross_play because one row can need both a name approval and a
# platform choice, and deciding it twice would be absurd (#180).
_PSN_REVIEW_KINDS = ("cross_play", "played_only", "title_fix", "media_app", "igdb_link")

# Cards built either side of the one on show. FOUR, not two: you only ever see
# two deep, but paging is a local move now — the script slides the cards it
# already has rather than asking for a new window every click — so the extra
# ring is the buffer that makes that possible. Two spare either side means two
# clicks before the server is involved, and the fetch happens while nothing is
# moving, so it is invisible.
_CARD_RADIUS = 4

# Rows per infinite-scroll page in the LIST view, same mechanism the library
# uses: a sentinel row with hx-trigger="revealed" that swaps itself for the
# next page. 561 rows in one response is a slow build and a heavy DOM; the
# light index means each page builds only its own.
_LIST_PAGE_SIZE = 50

# Each tab's own platform and sort: cgt-psn-review-<kind>-<filter>.
_PSN_HELD_FILTER = re.compile(r"cgt-psn-review-[a-z_]+-(platform|sort)")


@router.get("/tools/psn-review")
def psn_review_page(
    request: Request,
    kind: str = Query("cross_play"),
    # None rather than "list" so the resolver can tell "nothing asked for, use
    # what they last chose" from "they just clicked list".
    view: str | None = Query(None),
    platform: str = Query(""),
    q: str = Query(""),
    sort: str = Query("name"),
    # Which row the card view is on. The card stack is server-windowed, so the
    # position lives in the request rather than in JS holding 561 hidden cards.
    card_index: int = Query(0),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_web_user),
):
    """PSN decisions the sync can't make for you, as their own review queue.

    Same shape as import review — one server-rendered view at a time (list or
    card stack), per-row actions that take effect on click. The view is
    server-side rather than a CSS toggle so the two layouts never both exist in
    the DOM fighting over the same element ids (#163).
    """
    from . import psn

    # Opt-in sticky filters (#189), same contract as Library / Completions /
    # Import review. `q` excluded — a remembered search string is surprising.
    # Only the tab is a remembered value of the page. Platform and sort belong
    # to each tab, as on import review: within the page (any htmx request) a tab
    # gets back what it was holding whatever the box says; ticked is what keeps
    # them past a fresh load.
    remember = request.cookies.get("cgt-psn-review-remember") == "1"
    kind = remembered_filters(request, "psn-review", {"kind": kind})["kind"]
    kind = kind if kind in _PSN_REVIEW_KINDS or kind == "decided" else "cross_play"
    held = remember or bool(request.headers.get("HX-Request"))
    if held and "platform" not in request.query_params:
        platform = unquote(request.cookies.get(f"cgt-psn-review-{kind}-platform", platform))
    if held and "sort" not in request.query_params:
        sort = unquote(request.cookies.get(f"cgt-psn-review-{kind}-sort", sort))
    # List or card is NOT a filter, and it does not belong in the opt-in filter
    # bundle where it used to live: that made remembering which layout you chose
    # conditional on having ticked a checkbox about filters, so for anyone who
    # had not, the toggle simply never stuck. Its own cookie, always written,
    # same as the library and completions view toggles (#189).
    view = _resolve_view_mode(request, view, "cgt-psn-review-view", {"list", "card"})

    played_rows = [r for r in psn.played_only_rows(db, current_user.id) if not r["decision"]]
    decided = psn.decided_rows(db, current_user.id)

    # The CARD view shows one row at a time, so it builds one window rather than
    # the whole queue: the light index orders every pending row in ~20ms, the
    # position in that list IS the counter, and only the handful around it are
    # built for real (~830ms for 561 rows, against a few for five). The LIST
    # view is a table you scroll, so it still needs all of them.
    # The index serves both views: the card stack takes a window around a
    # position, the list takes a page and scrolls for more.
    indexed = kind == "cross_play"
    index_rows = psn.review_row_index(db, current_user.id) if indexed else []
    review_platforms = sorted({p for i in index_rows for p in i["platforms"]}) if indexed else []
    card_total = 0
    card_pos = 0
    active_key = None
    active_offset = 0
    next_page_url = None

    if indexed:
        # A held platform only survives while it's still an option here: the
        # select can't show a value it has no option for, so the queue would
        # read as filtered with no filter visible to clear.
        platform = platform if platform in review_platforms else ""
        if platform:
            index_rows = [i for i in index_rows if platform in i["platforms"]]
        if q:
            needle = q.casefold()
            index_rows = [i for i in index_rows if needle in (i["name"] or "").casefold()]
        index_rows = _sort_index_rows(index_rows, sort)
        card_total = len(index_rows)
        if view == "card":
            card_pos = max(0, min(card_index, card_total - 1)) if card_total else 0
            slice_ = index_rows[max(0, card_pos - _CARD_RADIUS) : card_pos + _CARD_RADIUS + 1]
            active_key = index_rows[card_pos]["key"] if card_total else None
            # Where the active card sits WITHIN the window, so the template can
            # tell which cards come after it — those are the pile behind it.
            active_offset = min(card_pos, _CARD_RADIUS)
        else:
            slice_ = index_rows[:_LIST_PAGE_SIZE]
            if card_total > _LIST_PAGE_SIZE:
                next_page_url = _psn_more_url(2, platform, q, sort)
        keys = [w["key"] for w in slice_]
        built = {r["key"]: r for r in psn.import_review_rows(db, current_user.id, only_keys=keys)}
        # Ordered by the index, not by whatever the builder returned.
        rows = [built[k] for k in keys if k in built]
        counts = {"cross_play": card_total, "played_only": len(played_rows), "decided": len(decided)}
    else:
        # The played-only and decided tabs do not show cross-play rows at all --
        # they only need its COUNT for the tab badge. Building all 561 to
        # produce a number is the same mistake count_pending_review_rows was
        # written to fix for the header badge, missed here (#196), so it comes
        # off the light index instead: one query and no row building. Their
        # platform filters come from their own rows (#227).
        counts = {
            "cross_play": psn.count_pending_review_rows(db, current_user.id),
            "played_only": len(played_rows),
            "decided": len(decided),
        }
        if kind in ("played_only", "decided"):
            rows = played_rows if kind == "played_only" else decided
            # Each tab filters by, and offers, its own rows' platforms (#227).
            review_platforms = sorted({p for r in rows for p in r["platforms"]})
            platform = platform if platform in review_platforms else ""
            if platform:
                rows = [r for r in rows if platform in r["platforms"]]
        else:
            # A kind that is neither -- reachable by URL (title_fix, media_app,
            # igdb_link) and genuinely needs the rows.
            rows = psn.import_review_rows(db, current_user.id)
        if q:
            needle = q.casefold()
            rows = [r for r in rows if needle in (r["name"] or "").casefold()]
        rows = _sort_review_rows(rows, sort, kind)

    ctx = {
        "current_user": current_user,
        **_base_ctx(db, current_user, request),
        "rows": rows,
        "kind": kind,
        "counts": counts,
        "card_total": card_total,
        "card_pos": card_pos,
        "active_key": active_key,
        "active_offset": active_offset,
        "next_page_url": next_page_url,
        "page": 1,
        "view": view,
        "platform": platform,
        "q": q,
        "sort": sort,
        "sorts": _PSN_SORTS.get(kind, _PSN_SORTS["cross_play"]),
        "has_snapshot": psn.has_synced(db, current_user.id),
        "review_platforms": review_platforms,
    }
    if request.headers.get("HX-Request"):
        # oob: the sort select is outside the swap target and its options are
        # per-queue, so it has to ride along or a tab switch leaves the other
        # queue's options in place.
        response = templates.TemplateResponse(request=request, name="partials/_psn_review_content.html", context={**ctx, "oob": True})
    else:
        response = templates.TemplateResponse(request=request, name="psn_review.html", context=ctx)
        # A fresh load is where unremembered choices end. Left in place, the
        # next tab switch would bring back a filter from the last visit.
        if not remember:
            for name in request.cookies:
                if _PSN_HELD_FILTER.fullmatch(name):
                    response.delete_cookie(name, path="/")
    # no-store: rows are derived live from the candidates and the cross-buy
    # reference on every render, so a reload IS the refresh — but the desktop
    # shell's WKWebView heuristically caches GETs that carry no cache headers,
    # which would pin a stale queue in a context with no user-facing reload.
    response.headers["Cache-Control"] = "no-store"
    return response


def _maybe_enrich(db: Session, user: models.User) -> None:
    """Once the review queue is empty, enrich what it created.

    Entries confirmed here arrive after the sync's own enrichment pass has run,
    so without this they sit with no store metadata and no artwork until the
    next sync — "sync again" purely as a chore. Fired on the queue emptying
    rather than per confirm, so clicking through 54 rows spawns one pass, not
    54. Both jobs self-gate, so an empty pass is nearly free.
    """
    from . import integrations, psn

    if psn.review_pending_count(db, user.id) == 0:
        integrations.kick_psn_enrichment(user)


@router.post("/tools/psn-review/bulk-confirm")
async def psn_review_bulk_confirm(
    request: Request,
    selections: str = Form(""),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_web_user),
):
    """Confirm a batch of cross-play rows, each with its own ticked platforms.

    Not just a list of ids like import review's bulk confirm: the whole value
    here is that most rows arrive pre-ticked correctly from the cross-buy
    reference, so the selection has to travel per row. Payload is JSON,
    {external_id: {"platforms": [...]}}.

    The name does NOT travel: whether the IGDB suggestion applies is the row's
    own state, read at confirm time. It used to ride along as use_proposed,
    which is how it came to be dropped — the field stopped being rendered and
    the payload kept claiming false. The older {external_id: [platform, ...]}
    shape is still accepted so a page loaded before this change does not post
    something that gets misread.

    Rows already decided, or platforms a trophy set doesn't cover, are dropped
    by confirm_entry_decision rather than trusted — a stale page can post
    anything, and an entry this can't un-create is the expensive mistake.
    """
    from . import integrations, psn

    try:
        parsed = _json.loads(selections) if selections.strip() else {}
    except ValueError:
        parsed = None
    if not isinstance(parsed, dict) or not parsed:
        return Response("No rows selected.", status_code=422)

    confirmed = created = blocked = 0
    for key, sel in parsed.items():
        # Tolerate the old list-only shape from a stale page.
        if isinstance(sel, list):
            platforms = sel
        elif isinstance(sel, dict):
            platforms = sel.get("platforms")
            if not isinstance(platforms, list):
                continue
        else:
            continue
        try:
            result = psn.confirm_entry_decision(db, current_user, str(key), [str(p) for p in platforms])
        except psn.ConfirmCreatedNothing:
            blocked += 1  # already in the library on that platform; stays queued (#235)
            continue
        except ValueError:
            continue  # already decided, or no longer in the queue
        confirmed += 1
        created += result["created"]

    if confirmed and psn.review_pending_count(db, current_user.id) == 0:
        integrations.kick_psn_enrichment(current_user)

    entries = f"{created} library entr{'ies' if created != 1 else 'y'}"
    body = f"Confirmed {confirmed} game{'s' if confirmed != 1 else ''} — added {entries}."
    if blocked:
        kept = f"{blocked} row{'s' if blocked != 1 else ''}"
        body += f" {kept} stayed in the queue: already in your library on that platform."
        if not confirmed:
            body = f"Nothing was added. {kept} stayed in the queue: already in your library on that platform."
    return templates.TemplateResponse(
        request=request,
        name="partials/_toast.html",
        context={
            "kind": "success" if confirmed else "error",
            "body": body if confirmed or blocked else "Nothing was confirmed — those rows are no longer pending.",
        },
        # The blocked rows left the screen on the click but are still pending:
        # re-render the queue so they come back.
        headers={"HX-Trigger-After-Settle": "cgt:psnSiblingsStale"} if blocked else None,
    )


@router.post("/tools/psn-review/bulk-dismiss")
async def psn_review_bulk_dismiss(
    request: Request,
    keys: str = Form(""),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_web_user),
):
    """Dismiss a batch of rows — "own it on nothing", creating nothing."""
    from . import integrations, psn

    key_list = [k for k in keys.split(",") if k.strip()]
    if not key_list:
        return Response("No rows selected.", status_code=422)
    dismissed = 0
    for key in key_list:
        try:
            psn.dismiss_entry_decision(db, current_user, key.strip())
        except ValueError:
            continue
        dismissed += 1
    if dismissed and psn.review_pending_count(db, current_user.id) == 0:
        integrations.kick_psn_enrichment(current_user)
    return templates.TemplateResponse(
        request=request,
        name="partials/_toast.html",
        context={"kind": "success" if dismissed else "error", "body": f"Dismissed {dismissed} game{'s' if dismissed != 1 else ''}."},
    )


def _review_chrome_ctx(db: Session, user: models.User, kind: str) -> dict:
    """Counts + kind for the out-of-band chrome on a row-action response.

    Without it the tab badges and the pending count only refresh on a full
    swap, so deciding rows left both showing the number you started with.
    """
    from . import psn

    return {
        "oob": True,
        "kind": kind,
        "counts": {
            "cross_play": psn.count_pending_review_rows(db, user.id),
            "played_only": len([r for r in psn.played_only_rows(db, user.id) if not r["decision"]]),
        },
    }


def _played_only_done(request: Request, db: Session, user: models.User, key: str, name: str, verb: str):
    """Row replacement after a played-only action — same contract as the
    cross-play confirm: the click IS the action, the response retires the row."""
    return templates.TemplateResponse(
        request=request,
        name="partials/_psn_review_done.html",
        context={"key": key, "name": name, "detail": verb, **_review_chrome_ctx(db, user, "played_only")},
        headers={"HX-Retarget": f"#psn-row-{key}", "HX-Reswap": "outerHTML"},
    )


@router.post("/tools/psn-review/{key}/played-only/import")
async def psn_played_only_import(
    key: str,
    request: Request,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_web_user),
):
    """Import one played-only row as its own library entry."""
    from . import psn

    try:
        name = psn.import_played_only(db, current_user, key)
    except ValueError:
        return Response("That row is no longer in the PSN review queue.", status_code=404)
    _maybe_enrich(db, current_user)
    return _played_only_done(request, db, current_user, key, name, "added to your library")


@router.post("/tools/psn-review/{key}/played-only/skip")
async def psn_played_only_skip(
    key: str,
    request: Request,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_web_user),
):
    """Skip one played-only row so it stops asking."""
    from . import psn

    rows = {r["external_id"]: r["name"] for r in psn.played_only_rows(db, current_user.id)}
    try:
        psn.skip_played_only(db, current_user, key)
    except ValueError:
        return Response("That row is no longer in the PSN review queue.", status_code=404)
    _maybe_enrich(db, current_user)
    return _played_only_done(request, db, current_user, key, rows.get(key, key), "skipped")


@router.post("/tools/psn-review/{key}/played-only/attach")
async def psn_played_only_attach(
    key: str,
    request: Request,
    entry_id: int = Form(...),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_web_user),
):
    """Attach a played-only row's play stats to an entry you already own.

    The DMC5-SE-on-disc case: the activity row and the owned game wear
    different Sony names, and the playtime exists nowhere else."""
    from . import psn

    try:
        name = psn.attach_played_only(db, current_user, key, entry_id)
    except ValueError:
        return Response("That row is no longer in the PSN review queue.", status_code=404)
    _maybe_enrich(db, current_user)
    return _played_only_done(request, db, current_user, key, name, "play stats attached")


@router.post("/tools/psn-review/{key}/reopen")
async def psn_review_reopen(
    key: str,
    request: Request,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_web_user),
):
    """Put a decided row back in the queue so the call can be changed."""
    from . import psn

    try:
        psn.reopen_decision(db, current_user, key)
    except ValueError:
        return Response("That row is not in the PSN review queue.", status_code=404)
    return templates.TemplateResponse(
        request=request,
        name="partials/_toast.html",
        context={"kind": "success", "body": "Back in the review queue.", "oob": False},
    )


@router.get("/tools/psn-review/rows")
def psn_review_rows(
    request: Request,
    key: list[str] = Query(default=[]),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_web_user),
):
    """Just these rows, freshly built -- the in-place refresh after a confirm
    changed what a sibling set may claim. The client swaps each over the row
    with the same id; a key missing from the answer tells it to re-render the
    queue instead."""
    from . import psn

    rows = psn.import_review_rows(db, current_user.id, only_keys=key) if key else []
    return templates.TemplateResponse(
        request=request,
        name="partials/_psn_review_rows.html",
        context={"rows": rows, "current_user": current_user},
    )


@router.get("/tools/psn-review/more")
def psn_review_more(
    request: Request,
    page: int = Query(2, ge=1),
    platform: str = Query(""),
    q: str = Query(""),
    sort: str = Query("name"),
    dir: str = Query("next"),
    after: str = Query(""),
    before: str = Query(""),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_web_user),
):
    """One more page of review rows, plus the sentinel for the page beyond it.

    Same contract as /library/more: the sentinel swaps ITSELF for this response,
    so it has to carry the next one or scrolling stops silently. The list is
    WINDOWED on the client -- rows more than two pages from the one just
    loaded are dropped -- so dir=prev serves the page above with a sentinel
    for the one before that, and the DOM stays three pages deep however far
    you scroll. Nine hundred rows each carrying a hero, a dropdown and a
    popover was what made the queue crawl toward the end.
    """
    from . import psn

    index_rows = psn.review_row_index(db, current_user.id)
    if platform:
        index_rows = [i for i in index_rows if platform in i["platforms"]]
    if q:
        needle = q.casefold()
        index_rows = [i for i in index_rows if needle in (i["name"] or "").casefold()]
    index_rows = _sort_index_rows(index_rows, sort)

    # Anchored to the rows on screen when the client names them: the row after
    # the last one shown, or the rows before the first. By position alone, every
    # row decided since the list loaded shifted the rest up, so "page 2" began
    # that many rows too far down and they were never shown. The position stays
    # as the fallback for a key that has since left the queue.
    all_keys = [i["key"] for i in index_rows]
    start = (page - 1) * _LIST_PAGE_SIZE
    end = start + _LIST_PAGE_SIZE
    if dir != "prev" and after in all_keys:
        start = all_keys.index(after) + 1
        end = start + _LIST_PAGE_SIZE
    elif dir == "prev" and before in all_keys:
        end = all_keys.index(before)
        start = max(0, end - _LIST_PAGE_SIZE)
    keys = all_keys[start:end]
    built = {r["key"]: r for r in psn.import_review_rows(db, current_user.id, only_keys=keys)}
    rows = [built[k] for k in keys if k in built]
    return templates.TemplateResponse(
        request=request,
        name="partials/_psn_review_rows.html",
        context={
            "rows": rows,
            "page": page,
            "current_user": current_user,
            "next_page_url": (_psn_more_url(page + 1, platform, q, sort) if dir != "prev" and end < len(all_keys) else None),
            "prev_page_url": _psn_more_url(page - 1, platform, q, sort, "prev") if dir == "prev" and page > 1 and start > 0 else None,
        },
    )


@router.get("/tools/psn-review/{key}/edit")
async def psn_review_edit_form(
    key: str,
    request: Request,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_web_user),
):
    """Edit body for one row. Same shape as import review's edit modal."""
    from . import psn

    rows = psn.import_review_rows(db, current_user.id, only_keys=[key])
    if not rows:
        return Response("That row is no longer in the PSN review queue.", status_code=404)
    return templates.TemplateResponse(
        request=request,
        name="partials/_psn_edit_modal.html",
        context={"r": rows[0], "current_user": current_user},
    )


@router.post("/tools/psn-review/{key}/edit")
async def psn_review_edit(
    key: str,
    request: Request,
    title: str = Form(...),
    igdb_id: str = Form(default=""),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_web_user),
):
    """Save an edited name (and any corrected IGDB match) and re-render the row."""
    from . import psn

    chosen_id = None
    if igdb_id.strip().isdigit():
        chosen_id = int(igdb_id.strip())
    try:
        psn.rename_candidate(db, current_user, key, title, igdb_id=chosen_id)
    except ValueError:
        return Response("That row is no longer in the PSN review queue.", status_code=404)
    rows = psn.import_review_rows(db, current_user.id, only_keys=[key])
    return templates.TemplateResponse(
        request=request,
        name="partials/_psn_review_rows.html",
        context={"rows": rows, "current_user": current_user},
    )


@router.post("/tools/psn-review/{key}/reject-name")
async def psn_review_reject_name(
    key: str,
    request: Request,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_web_user),
):
    """Reject an IGDB name suggestion — the row reverts to raw PSN data (#180).

    The whole match goes, not only the name: a lookup wrong about the name has
    no claim to be right about the platforms it returned. The row stays pending
    with its original title and full platform options, because the proposal was
    stored alongside them rather than applied over them.
    """
    from . import psn

    try:
        psn.reject_proposal(db, current_user, key)
    except ValueError:
        return Response("That row is no longer in the PSN review queue.", status_code=404)
    rows = psn.import_review_rows(db, current_user.id, only_keys=[key])
    return templates.TemplateResponse(
        request=request,
        name="partials/_psn_review_rows.html",
        context={"rows": rows, "current_user": current_user},
    )


@router.post("/tools/psn-review/{key}/confirm")
async def psn_review_confirm(
    key: str,
    request: Request,
    platforms: list[str] = Form(default=[]),
    custom_title: str = Form(default=""),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_web_user),
):
    """Confirm one row: create the entries for the ticked platforms and retire
    the row. Mirrors import review's per-candidate confirm — the click IS the
    action, and the response is the row's replacement.

    Approving a name and choosing platforms is ONE decision on ONE row (#180),
    so the name isn't posted: accepting or rejecting the IGDB suggestion already
    wrote that decision to the candidate, and confirm reads it back."""
    from . import psn

    try:
        result = psn.confirm_entry_decision(db, current_user, key, [p.upper() for p in platforms], custom_title=custom_title)
    except psn.ConfirmCreatedNothing:
        # The row comes back and this sentence is the toast (#235).
        return Response(
            "Nothing was added: this game is already in your library on that platform, so the row stays in the queue.",
            status_code=409,
        )
    except ValueError:
        # Fixed text, not the exception's: a 404 here only ever means the row
        # isn't in the queue (stale page, already actioned), and echoing an
        # internal message back to the client is what CodeQL flags.
        return Response("That row is no longer in the PSN review queue.", status_code=404)
    _maybe_enrich(db, current_user)
    return templates.TemplateResponse(
        request=request,
        name="partials/_psn_review_done.html",
        context={"key": key, "name": result["name"], "created": result["created"], **_review_chrome_ctx(db, current_user, "cross_play")},
        headers={
            "HX-Retarget": f"#psn-row-{key}",
            "HX-Reswap": "outerHTML",
            # A sibling set for the same title is already on screen offering
            # platforms this row just claimed. Named by key, so the list swaps
            # just those rows where they sit; re-rendering the whole queue
            # threw you back up the list mid-batch.
            **(
                {"HX-Trigger-After-Settle": _json.dumps({"cgt:psnSiblingsStale": {"keys": result["stale_keys"]}})}
                if result.get("stale_keys")
                else {}
            ),
        },
    )


@router.post("/tools/psn-review/{key}/dismiss")
async def psn_review_dismiss(
    key: str,
    request: Request,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_web_user),
):
    """Dismiss one row — records "own it on nothing" so it stops asking."""
    from . import psn

    try:
        result = psn.dismiss_entry_decision(db, current_user, key)
    except ValueError:
        return Response("That row is no longer in the PSN review queue.", status_code=404)
    # A dismiss creates nothing itself, but it can be the click that empties the
    # queue — and earlier confirms in the same session did create entries.
    _maybe_enrich(db, current_user)
    return templates.TemplateResponse(
        request=request,
        name="partials/_psn_review_done.html",
        context={"key": key, "name": result["name"], "created": 0, **_review_chrome_ctx(db, current_user, "cross_play")},
        headers={"HX-Retarget": f"#psn-row-{key}", "HX-Reswap": "outerHTML"},
    )


_SOURCE_LABEL = {"steam": "Steam sync", "psn": "PSN sync"}


def _achievement_set_key(release: "models.GameRelease | None") -> tuple[str, str] | None:
    """The synced release's achievement set: a Steam game's appid, a PSN
    game's trophy list, shared with another game or not (#242). A PC trophy
    list attached to a Steam game is not shown on a match row."""
    if release is None:
        return None
    if release.source == "steam" and release.external_id:
        return ("steam", release.external_id)
    if release.source == "psn":
        npwr = (achievements.trophy_item_of(release) or {}).get("npCommunicationId")
        return ("psn", npwr) if npwr else None
    return None


def _hours(minutes: int | None) -> str | None:
    return f"{minutes / 60:.1f} hrs" if minutes else None


def _plural(n: int, word: str) -> str:
    return f"{n:,} {word}{'' if n == 1 else 's'}"


def _attach_results(db: Session, user_id: int, enriched: list[dict]) -> None:
    """What Confirm produces, on each row, for the result-first list (#221).

    The merge keeps the SYNCED entry -- its title, art, playtime and
    achievements -- and moves your completions onto it, then deletes your
    entry. So the result is the synced game plus both sides' completions, and
    the two source lines say what each side had, with your title marked as
    the one that goes when it differs.
    """
    keys = {k for row in enriched if (k := _achievement_set_key(row["synced_release"]))}
    sets: dict[tuple[str, str], models.UserAchievementSet] = {}
    if keys:
        for s in db.query(models.UserAchievementSet).filter(
            models.UserAchievementSet.user_id == user_id,
            models.UserAchievementSet.set_id.in_({sid for _, sid in keys}),
        ):
            sets[(s.source, s.set_id)] = s
    for row in enriched:
        release, synced, manual = row["synced_release"], row["synced_entry"], row["manual_entry"]
        key = _achievement_set_key(release)
        summary = sets.get(key) if key else None
        noun = "trophies" if key and key[0] == "psn" else "achievements"
        progress = f"{summary.earned:,}/{summary.total:,} {noun}" if summary and summary.total else None
        hours = _hours(synced.playtime_minutes if synced else None)
        mine = list(manual.completions)
        theirs = list(synced.completions) if synced else []
        together = len(mine) + len(theirs)
        latest = max(mine, key=lambda c: c.completed_at) if mine else None
        synced_title = row["candidate"].synced_title or ""
        manual_title = manual.release.game.display_title or ""
        row["result"] = {
            # One slot each, aligned down the list; an empty one is a dash.
            "hours": hours,
            "progress": progress,
            "completions": _plural(together, "completion") if together else None,
            "source_label": _SOURCE_LABEL.get(release.source if release else "", "Sync"),
            "source_facts": [f for f in (hours, progress) if f],
            "yours_title": manual_title,
            # Exact, not case-folded: "of the Night" becoming "Of The Night"
            # is a visible change, and the one the merge will make.
            "yours_replaced": synced_title.strip() != manual_title.strip(),
            "yours_completions": len(mine),
            "yours_latest": latest,
            "yours_platform_differs": bool(release) and manual.release.display_platform != release.display_platform,
        }


# The page's tabs, in order -- the same button group import and PSN review
# use (#221). Confidence, then entries with several candidates, then what
# you've said isn't a match. A tab holds only its own rows, so its badge is
# its count and nothing in it is faded.
MATCH_TABS = (
    ("high", "High"),
    ("medium", "Medium"),
    ("low", "Low"),
    ("several", "Several matches"),
    ("dismissed", "Dismissed"),
)


def _match_tab_of(group: dict) -> str:
    if group["candidates"][0]["candidate"].status == "dismissed":
        return "dismissed"
    if group["multi"]:
        return "several"
    return group["candidates"][0]["label"].lower()


@router.get("/tools/match-review")
def match_review_page(
    request: Request,
    tab: str = Query(""),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_web_user),
):
    candidates = match_review.get_candidates(db, current_user, include_skipped=True)
    # Attach the synced release object to each candidate for the template
    # (look up by platform_source + external_id)
    enriched = []
    for c in candidates:
        synced_release = db.query(models.GameRelease).filter_by(source=c.platform_source, external_id=c.external_id).first()
        synced_entry = None
        if synced_release:
            synced_entry = db.query(models.UserLibraryEntry).filter_by(user_id=current_user.id, release_id=synced_release.id).first()
        enriched.append(
            {
                "candidate": c,
                "manual_entry": c.manual_entry,
                "synced_release": synced_release,
                "synced_entry": synced_entry,
                "label": match_review.confidence_label(c.match_score),
                "color": match_review.confidence_css(c.match_score),
            }
        )

    _attach_results(db, current_user.id, enriched)

    # Pending candidates group by manual entry, so an entry that matched
    # several games is one "pick one" group. A dismissed candidate stands on
    # its own: it is an answer you gave, not a choice still to make.
    groups: list[dict] = []
    _seen: dict[int, dict] = {}
    for row in enriched:
        if row["candidate"].status == "dismissed":
            groups.append({"manual_entry": row["manual_entry"], "candidates": [row], "multi": False})
            continue
        mid = row["candidate"].manual_entry_id
        if mid not in _seen:
            g = {"manual_entry": row["manual_entry"], "candidates": [], "multi": False}
            _seen[mid] = g
            groups.append(g)
        _seen[mid]["candidates"].append(row)
    for g in groups:
        g["multi"] = len(g["candidates"]) > 1
        g["tab"] = _match_tab_of(g)

    counts = {key: 0 for key, _ in MATCH_TABS}
    for g in groups:
        counts[g["tab"]] += 1
    # The requested tab, else the first one with something to review.
    keys = [key for key, _ in MATCH_TABS]
    if tab not in keys:
        tab = next((key for key in keys[:-1] if counts[key]), "high")
    shown = [g for g in groups if g["tab"] == tab]
    # Strongest first inside a confidence tab; by title elsewhere.
    shown.sort(key=lambda g: (-g["candidates"][0]["candidate"].match_score, g["manual_entry"].title.lower()))
    if tab in ("several", "dismissed"):
        shown.sort(key=lambda g: g["manual_entry"].title.lower())

    pending = match_review.pending_count(db, current_user)
    return templates.TemplateResponse(
        request=request,
        name="match_review.html",
        context={
            "current_user": current_user,
            "platforms": _get_all_platforms(db),  # suggestions in the pane's Edit game
            "groups": shown,
            "tab": tab,
            "tabs": [(key, label, counts[key]) for key, label in MATCH_TABS],
            "pending": pending,
            **_base_ctx(db, current_user, request),
        },
    )


@router.post("/tools/match-review/{candidate_id}/clear")
def match_review_clear(
    candidate_id: int,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_web_user),
):
    """Forget one "not a match" answer (#221). The dismissed record is the only
    thing that stops the scanner re-proposing the pair, so deleting it puts
    the pair back in review on the next scan. Dismissed rows only: clearing a
    pending one would just delete a question nobody answered."""
    candidate = (
        db.query(models.SyncMatchCandidate)
        .join(models.UserLibraryEntry, models.SyncMatchCandidate.manual_entry_id == models.UserLibraryEntry.id)
        .filter(
            models.SyncMatchCandidate.id == candidate_id,
            models.SyncMatchCandidate.status == "dismissed",
            models.UserLibraryEntry.user_id == current_user.id,
        )
        .first()
    )
    if candidate is None:
        return Response(status_code=404)
    db.delete(candidate)
    db.commit()
    return Response(status_code=204)


@router.post("/tools/match-review/{candidate_id}/merge")
def match_review_merge(
    candidate_id: int,
    request: Request,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_web_user),
):
    candidate = (
        db.query(models.SyncMatchCandidate)
        .join(models.UserLibraryEntry, models.SyncMatchCandidate.manual_entry_id == models.UserLibraryEntry.id)
        .filter(models.SyncMatchCandidate.id == candidate_id, models.UserLibraryEntry.user_id == current_user.id)
        .first()
    )
    if not candidate:
        return Response(status_code=404)
    ok = match_review.merge_candidate(db, candidate, current_user)
    kind = "success" if ok else "danger"
    body = "Entries merged." if ok else "Merge failed — synced entry not found."
    return templates.TemplateResponse(
        request=request,
        name="partials/_toast.html",
        context={"kind": kind, "body": body},
        headers={"HX-Reswap": "none"},
    )


@router.post("/tools/match-review/{candidate_id}/skip")
def match_review_skip(
    candidate_id: int,
    request: Request,
    note: str = Form(""),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_web_user),
):
    candidate = (
        db.query(models.SyncMatchCandidate)
        .join(models.UserLibraryEntry, models.SyncMatchCandidate.manual_entry_id == models.UserLibraryEntry.id)
        .filter(models.SyncMatchCandidate.id == candidate_id, models.UserLibraryEntry.user_id == current_user.id)
        .first()
    )
    if not candidate:
        return Response(status_code=404)
    match_review.dismiss_candidate(db, candidate, note=note or None)
    return templates.TemplateResponse(
        request=request,
        name="partials/_toast.html",
        context={"kind": "success", "body": "Kept separate."},
        headers={"HX-Reswap": "none"},
    )


@router.get("/tools/match-review/{candidate_id}/preview")
def match_review_preview(
    candidate_id: int,
    request: Request,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_web_user),
):
    """The library detail pane for the entry Confirm would produce: the synced
    entry (whose title, art and playtime survive the merge) carrying both
    sides' completions, with Cancel / Not a match / Confirm in the footer.
    It renders the real pane, not a copy of it (#221)."""
    candidate = (
        db.query(models.SyncMatchCandidate)
        .join(models.UserLibraryEntry, models.SyncMatchCandidate.manual_entry_id == models.UserLibraryEntry.id)
        .filter(models.SyncMatchCandidate.id == candidate_id, models.UserLibraryEntry.user_id == current_user.id)
        .first()
    )
    if not candidate:
        return Response(status_code=404)

    # Load the synced (surviving) entry
    synced_entry = (
        db.query(models.UserLibraryEntry)
        .options(
            joinedload(models.UserLibraryEntry.release).joinedload(models.GameRelease.game),
            joinedload(models.UserLibraryEntry.release).joinedload(models.GameRelease.artwork),
            joinedload(models.UserLibraryEntry.release).joinedload(models.GameRelease.platform_obj),
            joinedload(models.UserLibraryEntry.completions),
            selectinload(models.UserLibraryEntry.user_artwork),
        )
        .join(models.GameRelease)
        .filter(
            models.GameRelease.external_id == candidate.external_id,
            models.GameRelease.source == candidate.platform_source,
            models.UserLibraryEntry.user_id == current_user.id,
        )
        .first()
    )

    # Load the manual entry (the one that will be removed)
    manual_entry = (
        db.query(models.UserLibraryEntry)
        .options(
            joinedload(models.UserLibraryEntry.release).joinedload(models.GameRelease.game),
            joinedload(models.UserLibraryEntry.completions),
            selectinload(models.UserLibraryEntry.user_artwork),
        )
        .filter_by(id=candidate.manual_entry_id)
        .first()
    )

    if not synced_entry:
        return HTMLResponse(
            '<div class="offcanvas-body p-3"><p class="text-secondary small">Synced entry not found — it may have been removed.</p></div>'
        )

    # The merged entry's completions: yours move onto the synced entry on
    # confirm, and the synced entry keeps any it already had. Showing only
    # yours under-reported the result.
    together = list(manual_entry.completions if manual_entry else []) + list(synced_entry.completions)

    return templates.TemplateResponse(
        request=request,
        name="partials/library_detail.html",
        context={
            **_library_detail_context(db, synced_entry, current_user),
            "completions": sorted(together, key=lambda c: c.completed_at, reverse=True),
            "merge_candidate": candidate,
            # Links inside the pane (parent, DLC rows) open in this pane.
            "pane_target": "#match-review-detail-content",
            # A preview fires none of the pane's open-time side effects.
            "needs_refresh": False,
            "fresh_open": False,
        },
    )


@router.post("/tools/match-review/merge-bulk")
def match_review_merge_bulk(
    request: Request,
    candidate_ids: str = Form(...),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_web_user),
):
    ids = [int(x) for x in candidate_ids.split(",") if x.strip().isdigit()]
    merged = 0
    failed = 0
    for cid in ids:
        candidate = (
            db.query(models.SyncMatchCandidate)
            .join(models.UserLibraryEntry, models.SyncMatchCandidate.manual_entry_id == models.UserLibraryEntry.id)
            .filter(models.SyncMatchCandidate.id == cid, models.UserLibraryEntry.user_id == current_user.id)
            .first()
        )
        if candidate and match_review.merge_candidate(db, candidate, current_user):
            merged += 1
        else:
            failed += 1
    parts = [f"{merged} merged"]
    if failed:
        parts.append(f"{failed} failed")
    msg = "Bulk merge complete — " + ", ".join(parts) + "."
    kind = "danger" if failed and not merged else "success"
    return templates.TemplateResponse(
        request=request,
        name="partials/_toast.html",
        context={"kind": kind, "body": msg},
        headers={"HX-Refresh": "true"},
    )


@router.post("/tools/match-review/clear-dismissed")
def match_review_clear_dismissed(
    request: Request,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_web_user),
):
    """Delete all dismissed candidates for this user so they can be re-detected on next scan."""
    deleted = (
        db.query(models.SyncMatchCandidate)
        .join(models.UserLibraryEntry, models.SyncMatchCandidate.manual_entry_id == models.UserLibraryEntry.id)
        .filter(
            models.UserLibraryEntry.user_id == current_user.id,
            models.SyncMatchCandidate.status == "dismissed",
        )
        .delete(synchronize_session=False)
    )
    db.commit()
    body = f"{deleted} dismissed match{'es' if deleted != 1 else ''} cleared — they'll resurface on next scan."
    return templates.TemplateResponse(
        request=request,
        name="partials/_toast.html",
        context={"kind": "success", "body": body},
        headers={"HX-Reswap": "none"},
    )
