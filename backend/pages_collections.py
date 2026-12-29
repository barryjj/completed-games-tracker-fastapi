"""Adding the games in a collection (#153, #235).

IGDB's list of what a collection holds, with a platform suggested for each game.
Nothing is written until the user picks and confirms. A game the user already
has on that platform is put in the collection, never copied, and "already has"
is decided by IGDB id or Steam app id: a title on its own never links two games
(Devil May Cry 3: Special Edition is a standalone Steam game and, remastered,
part of the HD Collection).

A game's platform is what the version played was built for: an emulated game
keeps its own (NES, Arcade), a remaster, a remake or a real port is on what the
collection runs on. Steam sells some collections' games as DLC; adding one makes
the game's own entry, and the DLC's completions move to it.

The other way round, from a game's pane: put it in a collection, which is made
if it isn't in the library (Sony lists God of War but not its collection).
"""

import json
import logging
import re
from dataclasses import dataclass, field

import httpx
from fastapi import APIRouter, Depends, Form, Query, Request
from fastapi.responses import Response
from sqlalchemy import or_
from sqlalchemy.orm import Session, joinedload, selectinload

from . import igdb, models, titles
from .models import get_db
from .pages_common import _platform_chips, get_web_user, templates, version_label

logger = logging.getLogger(__name__)
router = APIRouter()

_PC, _DOS = 6, 13  # IGDB's Windows and DOS: both just PC here
# Old computers. A game they shared with DOS is the DOS game when it's sold on PC.
_COMPUTERS = {15, 16, 25, 26, 27, 53, 63, 65, 69, 71, 75, 77, 93, 94, 115, 118, 121, 125, 126, 129, 134, 149, 152}
# Japan's own machines, and the one to use when the game came out on both.
_WEST = {51: 18, 99: 18, 58: 19, 306: 19}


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
    warn: bool = False
    ticked: bool = True
    dlc_entry_id: int | None = None  # the DLC this game is sold as
    unknown: bool = False  # a DLC whose game couldn't be told: found by search
    inside: bool = False  # a collection the game is in: unticking takes it out

    @property
    def pick(self) -> str:
        return json.dumps({"igdb_id": self.igdb_id, "entry_id": self.entry_id, "dlc_entry_id": self.dlc_entry_id, "name": self.name})

    @property
    def key(self) -> str:
        """The same row in the list and among the search results."""
        return f"e{self.entry_id}" if self.entry_id else f"g{self.igdb_id}" if self.igdb_id else f"n{self.name.casefold()}"


@dataclass
class Listed:
    """One game IGDB puts in the collection."""

    name: str
    versions: list[dict]  # the one played, then what it's a version of; empty if unknown
    dlc_id: int | None = None  # IGDB's id for the DLC it's sold as

    @property
    def game(self) -> dict | None:
        return self.versions[0] if self.versions else None


def _listed(games: list[dict]) -> list[Listed]:
    """The games as played, once each."""
    found: dict[int, Listed] = {}
    for g in games:
        own = g.get("versions") or [g]
        versions = igdb.as_played(own)
        if _name_key(versions[0]["name"]) != _name_key(g["name"]):
            # A version with its own name (Samurai Shodown V Perfect) stays
            # itself, on the older one's platforms.
            versions = [{**own[0], "platforms": versions[0]["platforms"]}, *own[1:]]
        found.setdefault(versions[0]["id"], Listed(versions[0]["name"], versions))
    return list(found.values())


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


def _shared_console(games: list[dict]) -> int | None:
    """The one old console every game in the list was on: SEGA's Golden Axe
    began in arcades, but that collection holds the Genesis games."""
    if len(games) < 2:
        return None
    on_all = set.intersection(*({pid for pid, _ in g["platforms"]} for g in games))
    consoles = on_all & igdb.OLD_PLATFORMS.keys() - _COMPUTERS - _WEST.keys()
    return consoles.pop() if len(consoles) == 1 else None


def _suggest(db: Session, game: dict, collection: models.GameRelease, shared: int | None = None) -> list[models.Platform]:
    """The platforms a game could be on, the one it was built for first."""
    here = collection.platform_obj
    listed = [pid for pid, _ in game["platforms"]]
    by_igdb = {p.igdb_id: p for p in db.query(models.Platform).filter(models.Platform.igdb_id.in_([*listed, _PC]))}
    if here is not None and here.name == "Steam":
        by_igdb[_PC] = here
    pc = by_igdb.get(_PC)
    if pc is not None:
        by_igdb[_DOS] = pc
    first = igdb.first_release(game)[0]
    old = next((pid for pid in first if pid in igdb.OLD_PLATFORMS), None)
    if shared:
        best = by_igdb.get(shared)
    elif old in _COMPUTERS and (_PC in listed or _DOS in listed):
        best = pc
    elif old is not None:
        west = _WEST.get(old)
        best = by_igdb.get(west if west in listed else old)
    elif first and set(first) <= {_PC, _DOS} and here is not None and here.igdb_id not in listed:
        best = pc
    else:
        best = here
    options = [best, *(by_igdb.get(pid) for pid in listed), here]
    return list(dict.fromkeys(p for p in options if p is not None))


def _words(title: str) -> set[str]:
    plain = re.sub(r"[™®©]", "", title)  # folded, they would become letters: "Beasttm"
    return set(re.findall(r"[a-z0-9]+", titles.search_fold(plain).lower())) - {"the", "a", "of", "and"}


def _name_key(title: str) -> str:
    """A name without its spacing: "MEGAMAN 2" and "Mega Man 2" are one game."""
    plain = re.sub(r"[™®©]|\bA\.K\.A\b\.?", "", title, flags=re.IGNORECASE)
    return "".join(w for w in re.findall(r"[a-z0-9]+", titles.search_fold(plain).lower()) if w != "the")


_NUMERALS = {"i", "ii", "iii", "iv", "v", "vi", "vii", "viii", "ix", "x", "xi", "xii", "xiii"}


def _similar(x: set[str], y: set[str]) -> bool:
    """One name holds every word of the other. A different number is a
    different game, Roman ones too: Golden Axe isn't Golden Axe II."""
    numbers = {w for w in x if w.isdigit() or w in _NUMERALS}, {w for w in y if w.isdigit() or w in _NUMERALS}
    return bool(x and y) and numbers[0] == numbers[1] and (x <= y or y <= x)


def _alike(x: set[str], y: set[str]) -> bool:
    """Similar enough to mention when nothing can say: "Batman" isn't worth a
    note about every Batman game."""
    return _similar(x, y) and min(len(x), len(y)) >= 0.6 * max(len(x), len(y))


def _is_on(entry: models.UserLibraryEntry, platform: models.Platform | None) -> bool:
    if platform is None:
        return False
    return entry.release.platform_id == platform.id or entry.release.platform in (platform.name, platform.display_title)


def _dlc_of(db: Session, user: models.User, collection: models.UserLibraryEntry) -> list[models.UserLibraryEntry]:
    release = collection.release
    return (
        _library(db, user)
        .options(selectinload(models.UserLibraryEntry.completions), selectinload(models.UserLibraryEntry.played_as))
        .filter(models.Game.parent_id == release.game_id, models.Game.is_dlc.is_(True), models.GameRelease.source == release.source)
        .all()
    )


def _sold_as_dlc(user: models.User, listed: list[Listed], dlc: list[models.UserLibraryEntry]) -> dict[int, models.UserLibraryEntry]:
    """Which of the collection's DLC is which listed game (by its place in the
    list). Within one collection the name says it; IGDB's Steam link does when
    the names differ."""
    by_name = {_name_key(re.split(r"\s*[:：]\s*", d.release.game.title, maxsplit=1)[-1]): d for d in dlc}
    by_name |= {_name_key(d.release.game.title): d for d in dlc}
    found = {n: d for n, x in enumerate(listed) if (d := by_name.get(_name_key(x.name)))}
    left = {d.release.external_id: d for d in dlc if d not in found.values() and d.release.source == "steam" and d.release.external_id}
    credentials = _credentials(user)
    if left and credentials and len(found) < len(listed):
        try:
            known = igdb.ids_for_steam_apps(*credentials, sorted(left))
        except httpx.HTTPError as exc:
            logger.warning("collections: IGDB lookup of DLC failed: %s", type(exc).__name__)
            known = {}
        for n, x in enumerate(listed):
            ids = {x.dlc_id, *(v["id"] for v in x.versions)}
            app = next((a for a, theirs in known.items() if theirs & ids), None) if n not in found else None
            if app:
                found[n] = left[app]
    # "Sonic 3 & Knuckles" for "Sonic the Hedgehog 3 & Knuckles": taken when
    # nothing else left over fits, on either side.
    rest = [d for d in dlc if d not in found.values()]
    fits = {n: [d for d in rest if _similar(_words(x.name), _words(d.release.game.title))] for n, x in enumerate(listed) if n not in found}
    for n, close in fits.items():
        if len(close) == 1 and sum(close[0] in other for other in fits.values()) == 1:
            found[n] = close[0]
    return found


def _when(c: models.Completion) -> str:
    return c.completed_at.strftime({"year": "%Y", "month": "%b %Y"}.get(c.completed_at_precision, "%b %-d, %Y"))


def _from_dlc(row: Row, dlc: models.UserLibraryEntry) -> None:
    row.dlc_entry_id = dlc.id
    row.note = f"You have this as DLC on {dlc.release.display_platform}."
    dates = [_when(c) for c in sorted(dlc.completions, key=lambda c: c.completed_at)]
    if dates:
        row.note += f" Its completion{'s' if len(dates) > 1 else ''} ({', '.join(dates)}) will move to this game."


def _rows(db: Session, user: models.User, collection: models.UserLibraryEntry, listed: list[Listed]) -> tuple[list[Row], int, int]:
    """A row for each game not in the collection yet, how many of them are in it,
    and how many games are in it that aren't among them."""
    members = collection.members
    games = [x.game for x in listed if x.game]
    shared = _shared_console(games)
    by_igdb: dict[int, list[models.UserLibraryEntry]] = {}
    for e in _library(db, user).filter(models.Game.igdb_id.in_([g["id"] for g in games])):
        by_igdb.setdefault(e.release.game.igdb_id or 0, []).append(e)
    sold = _sold_as_dlc(user, listed, _dlc_of(db, user, collection))

    have = 0
    named: dict[int, list[dict]] = {}  # member entry id -> its IGDB versions
    by_id: dict[int, list[dict]] = {}
    inside: set[int] = set()
    rows: list[tuple[Row, models.Platform | None]] = []
    for n, x in enumerate(listed):
        g, dlc = x.game, sold.get(n)
        options = _suggest(db, g, collection.release, shared) if g else []
        suggested = options[0] if options else None
        # In this collection, a title and platform do say which game it is:
        # IGDB files the arcade, NES and Famicom Contra as three games.
        same = {m.id for m in members if _is_on(m, suggested) and _words(m.title) == _words(x.name)}
        linked = {m.id for m in members if m.release.game.igdb_id == g["id"]} if g else set()
        named.update(dict.fromkeys(same, x.versions))
        by_id.update(dict.fromkeys(linked, x.versions))
        played = dlc.played_as if dlc else None
        if played in members:
            inside.update({played.id} if played else ())
        if same or linked or played in members:
            have += 1
            continue
        if g is None:
            row = Row(name=x.name, note="Couldn’t tell which game this is.", warn=True, ticked=False, unknown=True)
            row.dlc_entry_id = dlc.id if dlc else None
            rows.append((row, None))
            continue
        version = version_label(igdb.first_release(g)[1], g["game_type"])
        row = Row(name=g["name"], version=version, cover_url=g["cover_url"], igdb_id=g["id"], platforms=options)
        mine = next((e for e in by_igdb.get(g["id"], []) if _is_on(e, suggested) and e.id != collection.id), None)
        if mine:
            _use(row, mine)
        if dlc and not dlc.played_as:
            _from_dlc(row, dlc)
        rows.append((row, suggested))
    _check_similar(db, user, collection, [(row, p) for row, p in rows if not row.dlc_entry_id])
    facts = {**by_id, **named}
    for m in members:
        if m.id in facts:
            _remember_version(m.release, facts[m.id])
    db.commit()
    return [row for row, _ in rows], have, len({m.id for m in members} - facts.keys() - inside)


def _remember_version(release: models.GameRelease, versions: list[dict]) -> None:
    """Keep what IGDB just said about a game, where it had nothing: older
    entries were saved without it, so three Contras looked the same."""
    raw = dict(release.raw_data or {})
    saved = dict(raw.get("igdb") or {})
    facts = {"year": versions[0]["year"], "game_type": versions[0]["game_type"], "history": igdb.history(versions)}
    missing = {k: v for k, v in facts.items() if saved.get(k) in (None, {}) and v is not None}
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
            row.warn = True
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
            found = _listed(igdb.games_in_collection(*credentials, collection_id)) if collection_id else []
            if collection_id and not found and entry.release.game.is_collection:
                sold = igdb.games_sold_as_dlc(*credentials, collection_id)
                found = [Listed(name, g.get("versions") or [g] if g else [], dlc_id) for dlc_id, name, g in sold]
            listed = len(found)
            rows, have, extra = _rows(db, current_user, entry, found)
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
    dlc_entry_id: int | None = Query(None),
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
            rows, _, _ = _rows(db, current_user, entry, _listed(igdb.games_by_id(*credentials, [igdb_id])))
        except httpx.HTTPError as exc:
            logger.warning("collections: IGDB lookup of game %d failed: %s", igdb_id, type(exc).__name__)
    # Picked for a DLC the list couldn't name.
    dlc = _entry(db, current_user, dlc_entry_id) if dlc_entry_id else None
    if rows and dlc and _is_its_dlc(dlc, entry):
        _from_dlc(rows[0], dlc)
    return templates.TemplateResponse(request=request, name="partials/_collection_rows.html", context={"rows": rows})


def _is_its_dlc(dlc: models.UserLibraryEntry, collection: models.UserLibraryEntry) -> bool:
    game = dlc.release.game
    return game.is_dlc and game.parent_id == collection.release.game_id and dlc.played_as is None


def _play_as(db: Session, dlc: models.UserLibraryEntry, game: models.UserLibraryEntry) -> int:
    """From now on `dlc` is `game`: its completions, and the import rows waiting
    for it, go there. Returns how many completions moved."""
    dlc.played_as = game
    db.query(models.ImportCandidate).filter_by(library_entry_id=dlc.id).update({"library_entry_id": game.id})
    completions = db.query(models.Completion).filter_by(library_entry_id=dlc.id).update({"library_entry_id": game.id})
    db.expire(dlc, ["completions"])
    db.expire(game, ["completions"])
    return completions


def _find_or_create(db: Session, user: models.User, pick: dict, platform: models.Platform) -> tuple[models.UserLibraryEntry, bool]:
    """The user's copy of this IGDB game on this platform, made if missing.
    Without an IGDB id it's a collection the user named."""
    igdb_id = int(pick["igdb_id"]) if pick.get("igdb_id") else None
    if igdb_id:
        game = db.query(models.Game).filter(models.Game.igdb_id == igdb_id).first()
    else:
        named = models.Game.title == str(pick["name"]).strip()
        game = db.query(models.Game).filter(named, models.Game.igdb_id.is_(None), models.Game.is_collection.is_(True)).first()
    if game is None:
        # Chosen by hand from IGDB, so no title guess may change it later.
        name = str(pick["name"]).strip()
        game = models.Game(
            title=name,
            display_name=name,
            igdb_id=igdb_id,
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
    moved = 0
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
        if data.get("dlc_entry_id"):
            dlc = _entry(db, current_user, int(data["dlc_entry_id"]))
            if dlc is None or dlc.id == member.id or not _is_its_dlc(dlc, collection):
                db.rollback()
                return Response(status_code=400)
            moved += _play_as(db, dlc, member)
    collection.release.game.is_collection = True
    collection.release.game.is_collection_user_set = True
    db.commit()

    _save_details(db, current_user, created)
    return {"added": len(created), "linked": len(pick) - len(created), "moved": moved}


def _save_details(db: Session, user: models.User, created: list[tuple[models.UserLibraryEntry, int]]) -> None:
    credentials = _credentials(user)
    if created and credentials:
        try:
            igdb.save_new_games(db, created, *credentials)
        except Exception as exc:  # the games are in; art and details can be refreshed later
            db.rollback()
            logger.warning("collections: IGDB details failed for %d games: %s", len(created), type(exc).__name__)


# --- from a game: the collections it's in ---


def _collection_row(entry: models.UserLibraryEntry, inside: bool = False) -> Row:
    art = templates.env.filters["grid_cover_url"](entry, "grid_v")
    row = Row(name=entry.title, cover_url=art, entry_id=entry.id, ticked=inside, inside=inside)
    row.version = templates.env.filters["release_version"](entry.release)
    row.platform, row.platform_class = entry.release.display_platform, entry.release.platform_tag_class
    return row


def _bought_on(db: Session, user: models.User, entry: models.UserLibraryEntry, listed: list[int]) -> list[models.Platform]:
    """Where a collection could have been bought: the game's own platform first
    if it came out there. Without IGDB's list, any platform in the library."""
    here = entry.release.platform_obj
    if listed:
        found = {p.igdb_id: p for p in db.query(models.Platform).filter(models.Platform.igdb_id.in_(listed))}
        options = [found[i] for i in listed if i in found]
        if _PC in listed:
            steam = db.query(models.Platform).filter_by(name="Steam").first()
            options = [steam, *options] if steam else options
        if here in options:
            options.insert(0, here)
    else:
        ids = db.query(models.GameRelease.platform_id).join(models.UserLibraryEntry).filter(models.UserLibraryEntry.user_id == user.id)
        used = db.query(models.Platform).filter(models.Platform.id.in_(ids.distinct())).all()
        options = [here, *sorted(used, key=lambda p: p.display_title.casefold())]
    return list(dict.fromkeys(p for p in options if p is not None))


def _collection_rows(db: Session, user: models.User, entry: models.UserLibraryEntry, found: list[dict]) -> list[Row]:
    """A row for each collection IGDB found that the game isn't in: the user's
    own copies, and one to make where there's none on the likely platform."""
    mine: dict[int, list[models.UserLibraryEntry]] = {}
    apps: dict[str, models.UserLibraryEntry] = {}
    held = or_(models.Game.is_collection.is_(True), models.Game.igdb_id.in_([g["id"] for g in found]))
    for c in _library(db, user).filter(held, models.Game.is_dlc.is_(False)) if found else []:
        if c.release.game.igdb_id:
            mine.setdefault(c.release.game.igdb_id, []).append(c)
        elif c.release.source == "steam" and c.release.external_id:
            apps[c.release.external_id] = c
    credentials = _credentials(user)
    if apps and credentials:
        for app, ids in igdb.ids_for_steam_apps(*credentials, sorted(apps)).items():
            for i in ids:
                mine.setdefault(i, []).append(apps[app])
    rows = []
    for g in found:
        owned = mine.get(g["id"], [])
        rows += [_collection_row(c) for c in owned if c not in entry.collections]
        options = _bought_on(db, user, entry, [pid for pid, _ in g["platforms"]])
        if options and not any(_is_on(c, options[0]) for c in owned):
            row = Row(name=g["name"], version=str(g["year"] or ""), cover_url=g["cover_url"], igdb_id=g["id"], platforms=options)
            row.note, row.ticked = "Not in your library yet", False
            rows.append(row)
    return sorted(rows, key=lambda r: (r.entry_id is None, r.name.casefold()))


def _game_entry(db: Session, user: models.User, entry_id: int) -> models.UserLibraryEntry | None:
    """An entry that can be in a collection: a game, not a DLC or a collection."""
    entry = _entry(db, user, entry_id)
    return entry if entry and not entry.release.game.is_dlc and not entry.release.game.is_collection else None


@router.get("/library/entries/{entry_id}/in-collections")
def in_collections(request: Request, entry_id: int, db: Session = Depends(get_db), current_user: models.User = Depends(get_web_user)):
    entry = _game_entry(db, current_user, entry_id)
    if entry is None:
        return Response(status_code=404)
    credentials, igdb_id = _credentials(current_user), entry.release.game.igdb_id
    rows: list[Row] = []
    if credentials is None:
        summary = "Add your IGDB keys in Settings to see which collections it’s in. You can still search your own."
    elif not igdb_id:
        summary = "This game isn’t matched to IGDB, so search for the collection."
    else:
        try:
            found = igdb.collections_with(*credentials, igdb_id)
            rows = _collection_rows(db, current_user, entry, found)
            count = f"{len(found)} collection{'' if len(found) == 1 else 's'}"
            summary = f"IGDB has it in {count}." if found else "IGDB doesn’t have it in a collection."
        except httpx.HTTPError as exc:
            logger.warning("collections: IGDB lookup for entry %d failed: %s", entry_id, type(exc).__name__)
            summary = "IGDB didn’t answer. Close this and try again, or search your own collections."
    rows = [*(_collection_row(c, inside=True) for c in entry.collections), *rows]
    return templates.TemplateResponse(
        request=request, name="partials/_in_collections.html", context={"entry": entry, "rows": rows, "summary": summary}
    )


@router.get("/library/entries/{entry_id}/in-collections/search")
def search_collections(
    request: Request, entry_id: int, q: str = Query(""), db: Session = Depends(get_db), current_user: models.User = Depends(get_web_user)
):
    """The user's own collections, then IGDB's, then the typed name as a new one."""
    entry = _game_entry(db, current_user, entry_id)
    q = q.strip()
    if entry is None or len(q) < 2:
        return Response("")
    mine = (
        _library(db, current_user)
        .filter(models.title_search(q, models.Game.title, models.Game.display_name), models.Game.is_collection.is_(True))
        .order_by(models.Game.title)
        .limit(8)
        .all()
    )
    found: list[dict] = []
    credentials = _credentials(current_user)
    if credentials:
        try:
            found = igdb.search_collections(*credentials, q)
        except httpx.HTTPError as exc:
            logger.warning("collections: IGDB search failed: %s", type(exc).__name__)
    # One the user has where it'd be made is already in the list above.
    found = [
        g
        for g in found
        if not any(
            _is_on(c, next(iter(_bought_on(db, current_user, entry, [pid for pid, _ in g["platforms"]])), None))
            for c in mine
            if c.release.game.igdb_id == g["id"] or _name_key(c.title) == _name_key(g["name"])
        )
    ]
    found = [{**g, "platforms": [name for name, _ in _platform_chips(db, [pid for pid, _ in g["platforms"]])]} for g in found]
    exact = _name_key(q) in {_name_key(x) for x in (*(e.title for e in mine), *(g["name"] for g in found))}
    return templates.TemplateResponse(
        request=request,
        name="partials/_collection_search.html",
        context={"entry": entry, "mine": mine, "found": found, "typed": "" if exact else q},
    )


@router.get("/library/entries/{entry_id}/in-collections/row")
def in_collections_row(
    request: Request,
    entry_id: int,
    igdb_id: int | None = Query(None),
    pick_entry_id: int | None = Query(None),
    name: str = Query(""),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_web_user),
):
    """A search result that was clicked, ticked."""
    entry = _game_entry(db, current_user, entry_id)
    if entry is None:
        return Response(status_code=404)
    rows: list[Row] = []
    credentials = _credentials(current_user)
    if pick_entry_id:
        mine = _entry(db, current_user, pick_entry_id)
        rows = [_collection_row(mine)] if mine and mine.release.game.is_collection else []
    elif igdb_id and credentials:
        try:
            rows = _collection_rows(db, current_user, entry, igdb.games_by_id(*credentials, [igdb_id]))[-1:]
        except httpx.HTTPError as exc:
            logger.warning("collections: IGDB lookup of collection %d failed: %s", igdb_id, type(exc).__name__)
    elif name.strip():
        rows = [Row(name=name.strip(), note="Not on IGDB: added by name", platforms=_bought_on(db, current_user, entry, []))]
    for row in rows:
        row.ticked = True
    return templates.TemplateResponse(request=request, name="partials/_collection_rows.html", context={"rows": rows})


@router.post("/library/entries/{entry_id}/in-collections")
def put_in_collections(
    entry_id: int,
    pick: list[str] = Form([]),
    platform: list[int] = Form([]),
    remove: list[int] = Form([]),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_web_user),
):
    """Put a game in the picked collections and take it out of the `remove` ones.
    The game and its completions stay as they are."""
    entry = _game_entry(db, current_user, entry_id)
    if entry is None:
        return Response(status_code=404)
    if not (pick or remove) or len(pick) != len(platform):
        return Response(status_code=400)
    created: list[models.UserLibraryEntry] = []
    for raw, platform_id in zip(pick, platform, strict=True):
        try:
            data = json.loads(raw)
        except ValueError:
            data = None
        collection, new = None, False
        if isinstance(data, dict) and data.get("entry_id"):
            collection = _entry(db, current_user, int(data["entry_id"]))
        elif isinstance(data, dict) and str(data.get("name") or "").strip():
            chosen = db.get(models.Platform, platform_id)
            collection, new = _find_or_create(db, current_user, data, chosen) if chosen else (None, False)
        if collection is None or collection.id == entry.id or collection.release.game.is_dlc:
            db.rollback()
            return Response(status_code=400)
        collection.release.game.is_collection = True
        collection.release.game.is_collection_user_set = True
        if new:
            created.append(collection)
        if collection not in entry.collections:
            entry.collections.append(collection)
    gone = [c for c in entry.collections if c.id in remove]
    for c in gone:
        entry.collections.remove(c)
    db.commit()
    _save_details(db, current_user, [(c, i) for c in created if (i := c.release.game.igdb_id)])
    return {"created": len(created), "added": len(pick), "removed": len(gone)}
