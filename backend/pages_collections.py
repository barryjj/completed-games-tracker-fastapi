"""Adding the games in a collection (#153, #235).

IGDB's list of what a collection holds, with a platform suggested for each game.
Nothing is written until the user picks and confirms. A game the user already
has on that platform is put in the collection, never copied, and "already has"
is decided by IGDB id or Steam app id: a title on its own never links two games
(Devil May Cry 3: Special Edition is a standalone Steam game and, remastered,
part of the HD Collection).
"""

import json
import logging
import re
from dataclasses import dataclass, field

import httpx
from fastapi import APIRouter, Depends, Form, Query, Request
from fastapi.responses import Response
from sqlalchemy.orm import Session, joinedload, selectinload

from . import igdb, models, titles
from .models import get_db
from .pages_common import get_web_user, templates, version_label

logger = logging.getLogger(__name__)
router = APIRouter()

_REMADE = {8, 9}  # remake, remaster: a new game, on what the collection runs on
_PC = 6  # IGDB's Windows; a Steam collection's games are PC games
_YEAR = 366 * 24 * 60 * 60


@dataclass
class Row:
    name: str
    version: str = ""
    cover_url: str | None = None
    igdb_id: int | None = None
    entry_id: int | None = None  # already in the library: goes in as it is
    platform: str = ""
    platform_class: str = ""
    platforms: list[models.Platform] = field(default_factory=list)  # to choose from, suggested first
    note: str = ""
    ticked: bool = True

    @property
    def pick(self) -> str:
        return json.dumps({"igdb_id": self.igdb_id, "entry_id": self.entry_id, "name": self.name})


def _entry(db: Session, user: models.User, entry_id: int) -> models.UserLibraryEntry | None:
    return (
        db.query(models.UserLibraryEntry)
        .options(joinedload(models.UserLibraryEntry.release).joinedload(models.GameRelease.game))
        .filter_by(id=entry_id, user_id=user.id)
        .first()
    )


def _library(db: Session, user: models.User):
    return (
        db.query(models.UserLibraryEntry)
        .join(models.GameRelease)
        .join(models.Game)
        .options(
            joinedload(models.UserLibraryEntry.release).joinedload(models.GameRelease.game),
            joinedload(models.UserLibraryEntry.release).joinedload(models.GameRelease.platform_obj),
            joinedload(models.UserLibraryEntry.release).selectinload(models.GameRelease.artwork),
            selectinload(models.UserLibraryEntry.user_artwork),
        )
        .filter(models.UserLibraryEntry.user_id == user.id)
    )


def _credentials(user: models.User) -> tuple[str, str] | None:
    if user.twitch_client_id and user.twitch_client_secret:
        return user.twitch_client_id, user.twitch_client_secret
    return None


def _suggest(db: Session, game: dict, collection: models.GameRelease) -> list[models.Platform]:
    """The platforms a game could be on, the likeliest first.

    A remaster, or a game that came out on the collection's platform to begin
    with, is on that platform. Anything else is a re-release of an old game,
    which is the original: the platform it came out on first.
    """
    here = collection.platform_obj
    on_steam = here is not None and here.name == "Steam"
    by_igdb = {p.igdb_id: p for p in db.query(models.Platform).filter(models.Platform.igdb_id.in_([pid for pid, _ in game["platforms"]]))}
    if on_steam:
        by_igdb[_PC] = here
    known = [(by_igdb[pid], date) for pid, date in game["platforms"] if pid in by_igdb]
    options = [p for p, _ in known]
    if here is not None:
        first = next((date for _, date in known if date), None)
        at_first = [p for p, date in known if first and date and date - first < _YEAR]
        if game["game_type"] in _REMADE or here in at_first or not options:
            options.insert(0, here)
        else:
            options.append(here)
    return list(dict.fromkeys(options))


def _words(title: str) -> set[str]:
    return set(re.findall(r"[a-z0-9]+", titles.search_fold(title).lower())) - {"the", "a", "of", "and"}


def _similar(x: set[str], y: set[str]) -> bool:
    """One name holds every word of the other. A different number is a
    different game."""
    numbers = {w for w in x if w.isdigit()}, {w for w in y if w.isdigit()}
    return bool(x and y) and numbers[0] == numbers[1] and (x <= y or y <= x)


def _alike(x: set[str], y: set[str]) -> bool:
    """Similar enough to mention when nothing can say: "Batman" isn't worth a
    note about every Batman game."""
    return _similar(x, y) and min(len(x), len(y)) >= 0.6 * max(len(x), len(y))


def _is_on(entry: models.UserLibraryEntry, platform: models.Platform | None) -> bool:
    if platform is None:
        return False
    return entry.release.platform_id == platform.id or entry.release.platform in (platform.name, platform.display_title)


def _rows(db: Session, user: models.User, collection: models.UserLibraryEntry, games: list[dict]) -> tuple[list[Row], int, int]:
    """A row for each game not in the collection yet, how many of them are in it,
    and how many games are in it that aren't among them."""
    members = collection.members
    by_igdb: dict[int, list[models.UserLibraryEntry]] = {}
    for e in _library(db, user).filter(models.Game.igdb_id.in_([g["id"] for g in games])):
        by_igdb.setdefault(e.release.game.igdb_id or 0, []).append(e)

    have = 0
    named: dict[int, dict] = {}  # member entry id -> its IGDB game
    by_id: dict[int, dict] = {}
    rows: list[tuple[Row, models.Platform | None]] = []
    for g in games:
        options = _suggest(db, g, collection.release)
        suggested = options[0] if options else None
        # In this collection, a title and platform do say which game it is:
        # IGDB files the arcade, NES and Famicom Contra as three games.
        same = {m.id: g for m in members if _is_on(m, suggested) and _words(m.title) == _words(g["name"])}
        linked = {m.id: g for m in members if m.release.game.igdb_id == g["id"]}
        named.update(same)
        by_id.update(linked)
        if same or linked:
            have += 1
            continue
        row = Row(
            name=g["name"], version=version_label(g["year"], g["game_type"]), cover_url=g["cover_url"], igdb_id=g["id"], platforms=options
        )
        mine = next((e for e in by_igdb.get(g["id"], []) if _is_on(e, suggested) and e.id != collection.id), None)
        if mine:
            _use(row, mine)
        rows.append((row, suggested))
    _check_similar(db, user, collection, rows)
    facts = {**by_id, **named}
    for m in members:
        if m.id in facts:
            _remember_version(m.release, facts[m.id])
    db.commit()
    return [row for row, _ in rows], have, len({m.id for m in members} - facts.keys())


def _remember_version(release: models.GameRelease, game: dict) -> None:
    """Keep the year and kind IGDB just gave, where the game had none: older
    entries were saved without them, so three Contras looked the same."""
    raw = dict(release.raw_data or {})
    saved = dict(raw.get("igdb") or {})
    missing = {k: game[k] for k in ("year", "game_type") if saved.get(k) is None and game[k] is not None}
    if missing:
        raw["igdb"] = {**saved, **missing}
        release.raw_data = raw


def _use(row: Row, entry: models.UserLibraryEntry) -> None:
    row.entry_id = entry.id
    row.platform = entry.release.display_platform
    row.platform_class = entry.release.platform_tag_class
    row.note = "Already in your library. It goes in this collection as it is."


def _check_similar(
    db: Session, user: models.User, collection: models.UserLibraryEntry, rows: list[tuple[Row, models.Platform | None]]
) -> None:
    """Library games with a similar name and no IGDB id: ask IGDB which game
    the Steam app is. The same one is used; one it doesn't know is only noted,
    and the row starts unticked."""
    open_rows = [(row, p) for row, p in rows if row.entry_id is None and p is not None]
    if not open_rows:
        return
    titles_owned = (
        db.query(models.UserLibraryEntry.id, models.Game.title, models.GameRelease.platform_id)
        .join(models.GameRelease, models.UserLibraryEntry.release_id == models.GameRelease.id)
        .join(models.Game, models.GameRelease.game_id == models.Game.id)
        .filter(
            models.UserLibraryEntry.user_id == user.id,
            models.UserLibraryEntry.id != collection.id,
            models.GameRelease.platform_id.in_({p.id for _, p in open_rows}),
            models.Game.igdb_id.is_(None),
            models.Game.is_dlc.is_(False),
            models.Game.is_collection.is_(False),
        )
    )
    owned = [(entry_id, _words(title), platform_id) for entry_id, title, platform_id in titles_owned]
    close: list[tuple[Row, int, models.GameRelease]] = []
    for row, platform in open_rows:
        name = _words(row.name)
        for entry_id, words, platform_id in owned:
            entry = _entry(db, user, entry_id) if platform_id == platform.id and _similar(name, words) else None
            if entry:
                close.append((row, entry_id, entry.release))
    apps = sorted({r.external_id for _, _, r in close if r.source == "steam" and r.external_id})
    credentials = _credentials(user)
    known: dict[str, set[int]] = {}
    if apps and credentials:
        try:
            known = igdb.ids_for_steam_apps(*credentials, apps)
        except httpx.HTTPError as exc:
            logger.warning("collections: IGDB lookup of Steam apps failed: %s", type(exc).__name__)
    for row, entry_id, release in close:
        ids = known.get(release.external_id or "", set()) if release.source == "steam" else set()
        if row.igdb_id in ids:
            entry = _entry(db, user, entry_id)
            if entry:
                _use(row, entry)
                row.ticked = True
        elif not ids and row.entry_id is None and _alike(_words(row.name), _words(release.game.title)):
            theirs = f"“{release.game.display_title}” on {release.display_platform}"
            row.note = f"You have {theirs}. Couldn’t check if it’s this one, so it’s left alone."
            row.ticked = False


def _collection_igdb_id(user: models.User, entry: models.UserLibraryEntry) -> int | None:
    """IGDB's id for the collection: the saved one, or by its Steam app."""
    release = entry.release
    saved = release.game.igdb_id or (release.raw_data or {}).get("igdbId")
    if saved:
        return int(saved)
    credentials = _credentials(user)
    if credentials and release.source == "steam" and release.external_id:
        ids = igdb.ids_for_steam_apps(*credentials, [release.external_id]).get(release.external_id)
        return min(ids) if ids else None
    return None


@router.get("/library/entries/{entry_id}/collection-games")
def collection_games(request: Request, entry_id: int, db: Session = Depends(get_db), current_user: models.User = Depends(get_web_user)):
    entry = _entry(db, current_user, entry_id)
    if entry is None:
        return Response(status_code=404)
    credentials = _credentials(current_user)
    rows: list[Row] = []
    listed = have = extra = 0
    if credentials is None:
        summary = "Add your IGDB keys in Settings to get the list of games. You can still pick games from your library."
    else:
        try:
            collection_id = _collection_igdb_id(current_user, entry)
            games = igdb.games_in_collection(*credentials, collection_id) if collection_id else []
            listed = len(games)
            rows, have, extra = _rows(db, current_user, entry, games)
            summary = f"IGDB lists {listed} game{'' if listed == 1 else 's'}." if listed else "IGDB has no list of games for this one."
        except httpx.HTTPError as exc:
            logger.warning("collections: IGDB list failed for entry %d: %s", entry_id, type(exc).__name__)
            summary = "IGDB didn’t answer. Close this and try again, or pick games from your library."
    if have:
        summary += " You already have them all" if have == listed else f" You already have {have}"
        summary += f", plus {extra} that IGDB doesn’t list." if extra else "."
    members = sorted(entry.members, key=lambda m: (m.title.casefold(), m.release.display_platform))
    return templates.TemplateResponse(
        request=request,
        name="partials/_collection_games.html",
        context={"entry": entry, "rows": rows, "members": members, "summary": summary},
    )


@router.get("/library/entries/{entry_id}/collection-games/search")
def search_for_collection(
    request: Request, entry_id: int, q: str = Query(""), db: Session = Depends(get_db), current_user: models.User = Depends(get_web_user)
):
    """The user's own games first, then IGDB's."""
    entry = _entry(db, current_user, entry_id)
    q = q.strip()
    if entry is None or len(q) < 2:
        return Response("")
    inside = {entry.id, *(m.id for m in entry.members)}
    mine = (
        _library(db, current_user)
        .filter(
            models.title_search(q, models.Game.title, models.Game.display_name),
            models.Game.is_dlc.is_(False),
            models.Game.is_collection.is_(False),
            models.UserLibraryEntry.id.notin_(inside),
        )
        .order_by(models.Game.title)
        .limit(8)
        .all()
    )
    found: list[dict] = []
    credentials = _credentials(current_user)
    if credentials:
        try:
            found = igdb.search_games(*credentials, q.replace('"', ""))
        except httpx.HTTPError as exc:
            logger.warning("collections: IGDB search failed: %s", type(exc).__name__)
    return templates.TemplateResponse(
        request=request,
        name="partials/_collection_search.html",
        context={"entry": entry, "mine": mine, "found": found},
    )


@router.get("/library/entries/{entry_id}/collection-games/row")
def collection_row(
    request: Request,
    entry_id: int,
    igdb_id: int | None = Query(None),
    pick_entry_id: int | None = Query(None),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_web_user),
):
    """One more row for the list: a search result that was clicked."""
    entry = _entry(db, current_user, entry_id)
    if entry is None:
        return Response(status_code=404)
    rows: list[Row] = []
    credentials = _credentials(current_user)
    if pick_entry_id:
        mine = _entry(db, current_user, pick_entry_id)
        if mine is not None and mine.id != entry.id:
            art = next((a.url for a in mine.release.artwork if a.artwork_type == "cover_v" and a.is_valid), None)
            row = Row(name=mine.title, version=templates.env.filters["release_version"](mine.release), cover_url=art)
            _use(row, mine)
            rows = [row]
    elif igdb_id and credentials:
        try:
            rows, _, _ = _rows(db, current_user, entry, igdb.games_by_id(*credentials, [igdb_id]))
        except httpx.HTTPError as exc:
            logger.warning("collections: IGDB lookup of game %d failed: %s", igdb_id, type(exc).__name__)
    return templates.TemplateResponse(request=request, name="partials/_collection_rows.html", context={"rows": rows})


def _find_or_create(db: Session, user: models.User, pick: dict, platform: models.Platform) -> tuple[models.UserLibraryEntry, bool]:
    """The user's copy of this IGDB game on this platform, made if missing."""
    game = db.query(models.Game).filter(models.Game.igdb_id == int(pick["igdb_id"])).first()
    if game is None:
        # Chosen by hand from IGDB, so no title guess may change it later.
        name = str(pick["name"]).strip()
        game = models.Game(
            title=name,
            display_name=name,
            igdb_id=int(pick["igdb_id"]),
            display_name_user_set=True,
            is_dlc_user_set=True,
            is_collection_user_set=True,
            parent_id_user_set=True,
        )
        db.add(game)
        db.flush()
    releases = db.query(models.GameRelease).filter(models.GameRelease.game_id == game.id).all()
    names = (platform.name, platform.display_title)
    release = next((r for r in releases if r.platform_id == platform.id or r.platform in names), None)
    if release is None:
        release = models.GameRelease(game_id=game.id, platform=platform.display_title, platform_id=platform.id, source="manual")
        db.add(release)
        db.flush()
    entry = db.query(models.UserLibraryEntry).filter_by(user_id=user.id, release_id=release.id).first()
    if entry is not None:
        return entry, False
    entry = models.UserLibraryEntry(user_id=user.id, release_id=release.id, import_source="manual")
    db.add(entry)
    db.flush()
    return entry, True


@router.post("/library/entries/{entry_id}/collection-games")
def add_collection_games(
    entry_id: int,
    pick: list[str] = Form([]),
    platform: list[int] = Form([]),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_web_user),
):
    """Put the picked games in the collection. `platform` runs alongside `pick`
    (0 for a game already in the library, which keeps its own)."""
    collection = _entry(db, current_user, entry_id)
    if collection is None:
        return Response(status_code=404)
    if not pick or len(pick) != len(platform) or collection.release.game.is_dlc:
        return Response(status_code=400)
    created: list[tuple[models.UserLibraryEntry, int]] = []
    for raw, platform_id in zip(pick, platform, strict=True):
        try:
            data = json.loads(raw)
        except ValueError:
            data = None
        if not isinstance(data, dict):
            db.rollback()
            return Response(status_code=400)
        if data.get("entry_id"):
            member, new = _entry(db, current_user, int(data["entry_id"])), False
        else:
            chosen = db.get(models.Platform, platform_id)
            member, new = _find_or_create(db, current_user, data, chosen) if chosen and data.get("igdb_id") else (None, False)
        if member is None or member.id == collection.id:
            db.rollback()
            return Response(status_code=400)
        if new:
            created.append((member, int(data["igdb_id"])))
        if member not in collection.members:
            collection.members.append(member)
    collection.release.game.is_collection = True
    collection.release.game.is_collection_user_set = True
    db.commit()

    credentials = _credentials(current_user)
    for member, igdb_id in created if credentials else []:
        assert credentials
        try:
            igdb.save_igdb_cover(db, member, igdb_id, *credentials)
            igdb.save_igdb_metadata(db, member.release, igdb_id, *credentials)
        except Exception as exc:  # the games are in; art and details can be refreshed later
            db.rollback()
            logger.warning("collections: IGDB details failed for game %d: %s", igdb_id, type(exc).__name__)
    return {"added": len(created), "linked": len(pick) - len(created)}
