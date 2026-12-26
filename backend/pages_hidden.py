"""Hidden games: what auto-hide put away, and the few it may have got wrong.

Auto-hide keeps things that aren't games (soundtracks, costumes, passes) out of
the library and the completion search. It works from titles, so now and then it
hides something you'd play. This page asks one question per entry -- is this
something you'd play? -- and records the answer in is_hidden_user_set, which
auto-hide never overrides. A third tab lists what you've shown, to change your
mind about.

Nothing here is specific to Steam. Steam is simply the only source that
auto-hides anything today.
"""

import re
from collections import Counter
from dataclasses import dataclass
from types import SimpleNamespace
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, Form, Query, Request
from fastapi.responses import Response
from sqlalchemy import and_, func
from sqlalchemy.orm import Session, aliased, joinedload, selectinload

from . import models
from .models import get_db
from .pages_common import _base_ctx, _grid_cover_url, _playtime_human, _resolve_view_mode, get_web_user, templates

router = APIRouter()

_PAGE_SIZE = 100

# Why an entry was hidden, in the order they're tested: each entry is exactly
# one of these, and whatever fits nothing else is a pack.
WHYS = {
    "packs": "Packs and passes",
    "skins": "Costumes and skins",
    "sound": "Soundtracks and art books",
    "video": "Videos",
    "beta": "Betas and demos",
    "unnamed": "Unnamed",
}
_UNNAMED_RE = re.compile(r"^App \d+$")
_BETA_RE = re.compile(r"\bbeta\b|\bpublic\s+test\b|\bdemo\b", re.IGNORECASE)
_SOUND_RE = re.compile(r"soundtrack|\bost\b|original\s+sound|art\s*book|wallpaper", re.IGNORECASE)
_SKIN_RE = re.compile(r"skin|costume|outfit|cosmetic|emote|avatar|customi[sz]ation", re.IGNORECASE)

# A pack whose name says there's something to play in it.
_PLAYABLE_RE = re.compile(
    r"\b(expansions?|missions?|(level|adventure)\s+packs?|campaigns?|story|chapters?|quests?)\b",
    re.IGNORECASE,
)
_PACK_RE = re.compile(r"\bpacks?\b", re.IGNORECASE)
# Never worth asking about: what a pass unlocks has entries of its own.
_PASS_RE = re.compile(r"\bpass\b", re.IGNORECASE)


@dataclass
class HiddenRow:
    id: int
    title: str
    name: str  # the title without its base game's name in front
    why: str
    reason: str  # why it was hidden, in words; Worth checking leaves it out
    extra: str  # what makes this one stand out: that it was played
    is_game: bool  # tagged Game rather than DLC
    group: int  # the base game's id; 0 when there isn't one
    group_title: str
    by_hand: bool  # hidden, and by the user
    showing: bool  # not hidden: a row on "Shown by you"
    worth: bool
    state: str = "open"  # open | shown | kept -- the last two only right after a click
    was: str = "auto"  # auto | hand | shown -- what Undo puts back
    thumb: str | None = None
    description: str = ""  # the store's own words: what says whether it's playable

    @property
    def sort_key(self) -> tuple:
        return (self.group == 0, self.group_title.casefold(), self.group, self.title.casefold(), self.id)


def _short_name(title: str, base: str) -> str:
    """ "Dinosaur Hunt - Guns Expansion Pack" under Dinosaur Hunt is just
    "Guns Expansion Pack"."""
    if not base or not title.casefold().startswith(base.casefold()):
        return title
    rest = title[len(base) :]
    if rest[:1].isalnum():
        return title  # "Portal" and "Portal2 Pack": a longer word, not a prefix
    return rest.strip(" -–—:|,") or title


def _why(title: str, app_type: str) -> str:
    if _UNNAMED_RE.match(title):
        return "unnamed"
    if app_type in ("beta", "demo") or _BETA_RE.search(title):
        return "beta"
    if app_type in ("video", "episode"):
        return "video"
    if app_type == "music" or _SOUND_RE.search(title):
        return "sound"
    return "skins" if _SKIN_RE.search(title) else "packs"


def _worth_checking(title: str, name: str, why: str, app_type: str, playtime: int) -> bool:
    if _PASS_RE.search(title):
        return False
    if app_type == "game" or playtime:
        return True
    # On the short name: in "Ruined King: A League of Legends Story - Starter
    # Pack", the word "Story" is the base game's.
    return why in ("packs", "skins") and bool(_PACK_RE.search(name) and _PLAYABLE_RE.search(name))


def _shown_by_user():
    """Entries the user has unhidden, here or from the library."""
    return and_(models.UserLibraryEntry.is_hidden.is_(False), models.UserLibraryEntry.is_hidden_user_set.is_(True))


def _load_rows(db: Session, user: models.User, *, q: str = "", ids: list[int] | None = None, shown: bool = False) -> list[HiddenRow]:
    """Hidden entries in display order, or with `shown` the ones the user has
    unhidden, or exactly `ids` whether hidden or not.

    Columns rather than objects: this runs over every hidden entry for a count,
    and raw_data is large."""
    parent = aliased(models.Game)
    query = (
        db.query(
            models.UserLibraryEntry.id,
            models.UserLibraryEntry.playtime_minutes,
            models.UserLibraryEntry.is_hidden,
            models.UserLibraryEntry.is_hidden_user_set,
            models.Game.title,
            models.Game.display_name,
            models.Game.is_dlc,
            parent.id,
            parent.title,
            parent.display_name,
            func.json_extract(models.GameRelease.raw_data, "$.appdetails.type"),
        )
        .select_from(models.UserLibraryEntry)
        .join(models.GameRelease, models.UserLibraryEntry.release_id == models.GameRelease.id)
        .join(models.Game, models.GameRelease.game_id == models.Game.id)
        .outerjoin(parent, models.Game.parent_id == parent.id)
        .filter(models.UserLibraryEntry.user_id == user.id)
    )
    if ids is not None:
        query = query.filter(models.UserLibraryEntry.id.in_(ids))
    elif shown:
        query = query.filter(_shown_by_user())
    else:
        query = query.filter(models.UserLibraryEntry.is_hidden.is_(True))
    if q.strip():
        query = query.filter(models.title_search(q.strip(), models.Game.title, models.Game.display_name, parent.title, parent.display_name))

    rows = []
    for entry_id, playtime, hidden, user_set, raw_title, display, is_dlc, parent_id, parent_title, parent_display, app_type in query:
        title = display or raw_title or ""
        by_hand = hidden and user_set
        base = parent_display or parent_title or ""
        name = _short_name(title, base)
        app_type = app_type or ""
        why = _why(title, app_type)
        rows.append(
            HiddenRow(
                id=entry_id,
                title=title,
                name=name,
                why=why,
                reason="Hidden by you" if by_hand else WHYS[why],
                extra=f"{_playtime_human(playtime)} played" if playtime else "",
                is_game=app_type == "game" or not is_dlc,
                group=parent_id or 0,
                group_title=base,
                by_hand=by_hand,
                showing=not hidden,
                worth=not by_hand and _worth_checking(title, name, why, app_type, playtime or 0),
                was="hand" if by_hand else "auto",
            )
        )
    rows.sort(key=lambda r: r.sort_key)
    return rows


def hidden_counts(db: Session, user: models.User) -> dict:
    """How many are worth checking, how many are hidden, how many of each kind,
    and how many the user has shown: for the tabs, the filter, and the Tools and
    Home cards."""
    rows = _load_rows(db, user)
    whys = Counter(r.why for r in rows)
    shown = db.query(models.UserLibraryEntry.id).filter(models.UserLibraryEntry.user_id == user.id, _shown_by_user()).count()
    return {"worth": sum(r.worth for r in rows), "all": len(rows), "whys": {k: whys[k] for k in WHYS}, "shown": shown}


def _add_details(db: Session, user: models.User, rows: list[HiddenRow]) -> dict[int, str]:
    """Descriptions, and header art for each base game, by its id. Entries
    without a base game get their own art on the row instead.

    Only for rows about to be shown: _load_rows runs over every hidden entry."""
    by_id = {r.id: r for r in rows}
    descriptions = (
        db.query(models.UserLibraryEntry.id, func.json_extract(models.GameRelease.raw_data, "$.appdetails.short_description"))
        .join(models.GameRelease, models.UserLibraryEntry.release_id == models.GameRelease.id)
        .filter(models.UserLibraryEntry.id.in_(by_id))
    )
    for entry_id, description in descriptions:
        by_id[entry_id].description = (description or "").strip()

    alone = {r.id: r for r in rows if not r.group}
    if alone:
        entries = (
            db.query(models.UserLibraryEntry)
            .options(
                selectinload(models.UserLibraryEntry.user_artwork),
                joinedload(models.UserLibraryEntry.release).selectinload(models.GameRelease.artwork),
            )
            .filter(models.UserLibraryEntry.id.in_(alone))
        )
        for entry in entries:
            alone[entry.id].thumb = _grid_cover_url(entry, "grid_h")

    art: dict[int, str] = {}
    parents = {r.group for r in rows if r.group}
    if not parents:
        return art
    releases = (
        db.query(models.GameRelease)
        .options(
            selectinload(models.GameRelease.artwork),
            selectinload(models.GameRelease.library_entries).selectinload(models.UserLibraryEntry.user_artwork),
        )
        .filter(models.GameRelease.game_id.in_(parents))
    )
    for release in releases:
        mine = [e for e in release.library_entries if e.user_id == user.id]
        # A base game can be linked without being owned; its art still counts.
        url = _grid_cover_url(mine[0] if mine else SimpleNamespace(user_artwork=[], release=release), "grid_h")
        if url and (mine or release.game_id not in art):
            art[release.game_id] = url
    return art


def _grouped(rows: list[HiddenRow], art: dict[int, str]) -> list[dict]:
    """Rows (already in order) under their base game: a box in the list, or a
    card. An entry without a base game is a group of its own."""
    groups: list[dict] = []
    for r in rows:
        key = f"g{r.group}" if r.group else f"e{r.id}"
        if not groups or groups[-1]["key"] != key:
            alone = not r.group
            title = r.title if alone else r.group_title
            groups.append({"key": key, "title": title, "art": r.thumb if alone else art.get(r.group), "alone": alone, "rows": []})
        groups[-1]["rows"].append(r)
    return groups


def _everything_page(db: Session, user: models.User, q: str, why: str, after: int = 0) -> tuple[list[HiddenRow], str | None]:
    """One screenful of "Everything hidden", and the URL of the next."""
    rows = _load_rows(db, user, q=q)
    # Unnamed entries are "App 298981" and nothing else: nothing to read or
    # decide on, so they only show when asked for.
    rows = [r for r in rows if (r.why == why if why else r.why != "unnamed")]
    if after:
        # By where the last row on screen sorts, not by a page number: showing
        # a row takes it out of this list, and a count would skip that many.
        last = _load_rows(db, user, ids=[after])
        rows = [r for r in rows if last and r.sort_key > last[0].sort_key]
    page = rows[:_PAGE_SIZE]
    more = None
    if len(rows) > _PAGE_SIZE:
        more = "/tools/hidden/more?" + urlencode({"after": page[-1].id, "q": q, "why": why})
    return page, more


@router.get("/tools/hidden")
def hidden_page(
    request: Request,
    tab: str = Query("worth"),
    view: str | None = Query(None),
    q: str = Query(""),
    why: str = Query(""),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_web_user),
):
    """Three tabs: the handful auto-hide may have got wrong, as a list or cards;
    everything hidden, as a list to look things up in; and what the user has
    shown, to hide again."""
    tab = tab if tab in ("worth", "all", "shown") else "worth"
    why = why if why in WHYS else ""
    chosen = _resolve_view_mode(request, view, "cgt-hidden-view", {"list", "card"})
    # Cards are for working through a queue; 3,000 soundtracks aren't one.
    as_cards = tab == "worth" and chosen == "card"

    more = None
    if tab == "all":
        rows, more = _everything_page(db, current_user, q, why)
    elif tab == "shown":
        rows = _load_rows(db, current_user, q=q, shown=True)
    else:
        rows = [r for r in _load_rows(db, current_user, q=q) if r.worth]
    art = _add_details(db, current_user, rows)

    ctx = {
        "tab": tab,
        "view": "card" if as_cards else "list",
        "q": q,
        "why": why,
        "whys": WHYS,
        "groups": _grouped(rows, art),
        "more_url": more,
    }
    if request.headers.get("HX-Request"):
        return templates.TemplateResponse(request=request, name="partials/_hidden_content.html", context=ctx)
    ctx |= {
        "current_user": current_user,
        "counts": hidden_counts(db, current_user),
        **_base_ctx(db, current_user, request),
    }
    response = templates.TemplateResponse(request=request, name="hidden_review.html", context=ctx)
    if view:
        response.set_cookie("cgt-hidden-view", chosen, max_age=60 * 60 * 24 * 365, samesite="lax")
    return response


@router.get("/tools/hidden/more")
def hidden_more(
    request: Request,
    after: int = Query(...),
    q: str = Query(""),
    why: str = Query(""),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_web_user),
):
    """The next screenful of "Everything hidden"."""
    rows, more = _everything_page(db, current_user, q, why if why in WHYS else "", after)
    groups = _grouped(rows, _add_details(db, current_user, rows))
    last = _load_rows(db, current_user, ids=[after])
    # Mid-group, the box is already on screen and only wants the rows.
    continues = bool(groups and last and groups[0]["key"] == f"g{last[0].group}")
    return templates.TemplateResponse(
        request=request,
        name="partials/_hidden_groups.html",
        context={"groups": groups, "more_url": more, "continues": continues, "tab": "all"},
    )


@router.post("/tools/hidden/decide")
def hidden_decide(
    request: Request,
    ids: str = Form(...),
    action: str = Form(...),
    was: str = Form("auto"),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_web_user),
):
    """Show entries, keep them hidden for good, or undo either. Answers with
    just those rows and the tab counts, swapped in where they sit."""
    if action not in ("show", "keep", "undo"):
        return Response(status_code=422)
    wanted = [int(i) for i in ids.split(",") if i.strip().isdigit()]
    entries = (
        db.query(models.UserLibraryEntry)
        .filter(models.UserLibraryEntry.user_id == current_user.id, models.UserLibraryEntry.id.in_(wanted))
        .all()
    )
    if not entries:
        return Response(status_code=404)

    restores = {}
    for entry in entries:
        restores[entry.id] = "auto" if not entry.is_hidden_user_set else "hand" if entry.is_hidden else "shown"
        if action == "undo":
            # Only ever undoes an answer; an entry nobody answered is left be.
            if entry.is_hidden_user_set:
                entry.is_hidden = was != "shown"
                entry.is_hidden_user_set = was in ("hand", "shown")
        else:
            entry.is_hidden = action == "keep"
            entry.is_hidden_user_set = True
    db.commit()

    rows = _load_rows(db, current_user, ids=[e.id for e in entries])
    _add_details(db, current_user, rows)
    if action != "undo":
        for r in rows:
            r.state = "shown" if action == "show" else "kept"
            r.was = restores[r.id]
    return templates.TemplateResponse(
        request=request,
        name="partials/_hidden_decided.html",
        context={"rows": rows, "counts": hidden_counts(db, current_user)},
    )
