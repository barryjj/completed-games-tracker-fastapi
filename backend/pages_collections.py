"""The games in a collection (#153, #235).

Import games from IGDB: its list of what a collection holds. The games go in the
library on the collection's own platform, because that's where they are owned and
played; the system a game first came out on is a fact about it (its release
lines), not its platform. A game the user already has there is put in the
collection, never copied, and "already has" is decided by IGDB id or Steam app
id: a title on its own never links two games (Devil May Cry 3: Special Edition
is a standalone Steam game and, remastered, part of the HD Collection).

Some collections' games are its DLC (SEGA Mega Drive, Capcom Arcade Stadium,
Halo: MCC). There the DLC itself goes in the collection: still a DLC, and one of
the games. Nothing is made and its completions stay where they are.

The other way round, from a game's pane: put it in a collection, which is made
if it isn't in the library (Sony lists God of War but not its collection).
"""

import json
import logging
import re
from collections import Counter
from dataclasses import dataclass, field

import httpx
from fastapi import APIRouter, Depends, Form, Query, Request
from fastapi.responses import Response
from sqlalchemy import or_
from sqlalchemy.orm import Session, joinedload, selectinload

from . import igdb, models, titles
from .models import get_db
from .pages_common import _label_same_names, _platform_chips, get_web_user, templates

logger = logging.getLogger(__name__)
router = APIRouter()

_PC = 6  # IGDB's Windows
# Never the one console a whole collection is from: home computers, and Japan's
# name for a console that has another one here.
_NOT_SHARED = {15, 16, 25, 26, 27, 51, 53, 58, 63, 65, 69, 71, 75, 77, 93, 94, 99, 115, 118, 121, 125, 126, 129, 134, 149, 152, 306}


@dataclass
class Row:
    name: str
    was: str = ""  # where and when it first came out: "NES, 1987"
    cover_url: str | None = None
    igdb_id: int | None = None
    entry_id: int | None = None  # already in the library: goes in as it is
    platform: str = ""
    platform_class: str = ""
    platforms: list[models.Platform] = field(default_factory=list)  # where a new collection could be from
    note: str = ""
    warn: bool = False
    ticked: bool = True
    dlc: bool = False  # `entry_id` is a DLC of the collection
    played_on: int | None = None  # the console the whole collection is from
    inside: bool = False  # a collection the game is in: unticking takes it out

    @property
    def pick(self) -> str:
        return json.dumps({"igdb_id": self.igdb_id, "entry_id": self.entry_id, "name": self.name, "played_on": self.played_on})

    @property
    def editable(self) -> bool:
        """Its name and match can still be changed: not the user's own entry."""
        return not self.platforms and not self.inside and (self.dlc or not self.entry_id)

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
    consoles = on_all & igdb.OLD_PLATFORMS.keys() - _NOT_SHARED
    return consoles.pop() if len(consoles) == 1 else None


def _was(db: Session, versions: list[dict], played_on: int | None) -> str:
    """ "NES, 1987", to tell the user this is the right game."""
    original = igdb.history(versions, played_on)["original"]
    chips = _platform_chips(db, original["platforms"])
    return ", ".join(str(x) for x in (chips[0][0] if chips else "", original["year"]) if x)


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
    """Similar, and not by much more: "Batman" isn't every Batman game, and
    "Homeworld" isn't "Homeworld Remastered Campaign w/ BONUS …"."""
    return _similar(x, y) and min(len(x), len(y)) >= 0.6 * max(len(x), len(y))


def _is_on(entry: models.UserLibraryEntry, platform: models.Platform | None) -> bool:
    if platform is None:
        return False
    return entry.release.platform_id == platform.id or entry.release.platform in (platform.name, platform.display_title)


def _spoken_for(entry: models.UserLibraryEntry, collection: models.UserLibraryEntry) -> bool:
    """Another collection's copy, or DLC of something else. Each collection has
    its own games: the Final Fight in Capcom Beat 'Em Up Bundle isn't the one
    sold as DLC for Capcom Arcade Stadium."""
    if entry.release.game.is_dlc:
        return not _is_its_dlc(entry, collection)
    return bool(entry.collections) and collection not in entry.collections


def _dlc_of(db: Session, user: models.User, collection: models.UserLibraryEntry) -> list[models.UserLibraryEntry]:
    release = collection.release
    return (
        _library(db, user)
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
    # nothing else left over fits, on either side. Where most games matched, a
    # name much longer than the other will do ("Landstalker").
    near = _similar if len(found) * 2 > len(listed) else _alike
    rest = [d for d in dlc if d not in found.values()]
    fits = {n: [d for d in rest if near(_words(x.name), _words(d.release.game.title))] for n, x in enumerate(listed) if n not in found}
    for n, close in fits.items():
        if len(close) == 1 and sum(close[0] in other for other in fits.values()) == 1:
            found[n] = close[0]
    return found


def _own_name(dlc: models.UserLibraryEntry, collection: models.UserLibraryEntry) -> str:
    """The game's name without its collection's: "STRIDER" for "Capcom Arcade
    Stadium：STRIDER". Empty when there's nothing to take off."""
    head, *rest = re.split(r"\s*[:：]\s*", dlc.release.game.title, maxsplit=1)
    if not rest or _name_key(head) not in {_name_key(collection.release.game.title), _name_key(collection.title)}:
        return ""
    name = re.sub(r"^A\.K\.A\.?\s+", "", rest[0])
    return re.sub(r"\s+-\s+(.+?)\s+-$", r": \1", name)  # "VARTH - Operation Thunderstorm -"


def _from_dlc(row: Row, dlc: models.UserLibraryEntry, collection: models.UserLibraryEntry, picked: bool = False) -> None:
    """`picked`: the user chose this game for it, so it's called what they chose."""
    row.dlc, row.entry_id = True, dlc.id
    # IGDB's spelling of the same name, but not another region's name for it:
    # Savage Bees, not Exed Exes.
    own = _own_name(dlc, collection)
    if not picked and (not own or row.igdb_id is None or (_name_key(own) != _name_key(row.name) and _words(own) != _words(row.name))):
        row.name = own or dlc.title
    if row.igdb_id is None:
        row.note = "Not matched to an original game"


def _rows(
    db: Session,
    user: models.User,
    collection: models.UserLibraryEntry,
    listed: list[Listed],
    played_on: int | None = None,
) -> tuple[list[Row], int, int]:
    """A row for each game not in the collection yet, how many of them are in it,
    and how many games are in it that aren't among them."""
    members, here = collection.members, collection.release.platform_obj
    games = [x.game for x in listed if x.game]
    shared = played_on or _shared_console(games)
    by_igdb: dict[int, list[models.UserLibraryEntry]] = {}
    for e in _library(db, user).filter(models.Game.igdb_id.in_([g["id"] for g in games])):
        by_igdb.setdefault(e.release.game.igdb_id or 0, []).append(e)
    sold = _sold_as_dlc(user, listed, _dlc_of(db, user, collection))
    # IGDB files the arcade, NES and Famicom Contra as three games. Only a name
    # that's on the list once says which one a game in the collection is.
    named = Counter(_name_key(x.name) for x in listed)

    have = 0
    known: dict[int, list[dict]] = {}  # member entry id -> its IGDB versions
    rows: list[Row] = []
    for n, x in enumerate(listed):
        g, dlc = x.game, sold.get(n)
        there = {m.id for m in members if m is dlc or (g and m.release.game.igdb_id == g["id"])}
        there = there or {
            m.id for m in members if _words(m.title) == _words(x.name) and (named[_name_key(x.name)] == 1 or m.release.game.igdb_id is None)
        }
        if there:
            have += 1
            known.update(dict.fromkeys(there, x.versions))
            continue
        if g is None:
            if dlc:
                row = Row(name=x.name)
                _from_dlc(row, dlc, collection)
                rows.append(row)
            continue
        row = Row(name=g["name"], was=_was(db, x.versions, shared), cover_url=g["cover_url"], igdb_id=g["id"], played_on=shared)
        copies = [e for e in by_igdb.get(g["id"], []) if _is_on(e, here) and e.id != collection.id]
        mine = next((e for e in copies if not _spoken_for(e, collection)), None)
        if dlc:
            _from_dlc(row, dlc, collection)
        elif mine:
            _use(row, mine)
        rows.append(row)
    _check_similar(db, user, collection, rows)
    for m in members:
        if known.get(m.id):
            _remember_version(m.release, known[m.id], shared)
    db.commit()
    return rows, have, len({m.id for m in members} - known.keys())


def _remember_version(release: models.GameRelease, versions: list[dict], played_on: int | None) -> None:
    """Keep what IGDB just said about a game, where it had nothing: older
    entries were saved without it, so three Contras looked the same."""
    raw = dict(release.raw_data or {})
    saved = dict(raw.get("igdb") or {})
    facts = {"year": versions[0]["year"], "history": igdb.history(versions, played_on), "played_on": played_on}
    missing = {k: v for k, v in facts.items() if saved.get(k) in (None, {}) and v is not None}
    if missing:
        raw["igdb"] = {**saved, **missing}
        release.raw_data = raw


def _use(row: Row, entry: models.UserLibraryEntry) -> None:
    row.entry_id = entry.id
    row.platform = entry.release.display_platform
    row.platform_class = entry.release.platform_tag_class
    row.note = "Already in your library"


def _check_similar(db: Session, user: models.User, collection: models.UserLibraryEntry, rows: list[Row]) -> None:
    """Library games with a similar name and no IGDB id: ask IGDB which game
    the Steam app is. The same one is used; one it doesn't know is only noted,
    and the row starts unticked."""
    here = collection.release.platform_id
    open_rows = [row for row in rows if row.entry_id is None]
    if not open_rows or here is None:
        return
    titles_owned = (
        db.query(models.UserLibraryEntry.id, models.Game.title)
        .join(models.GameRelease, models.UserLibraryEntry.release_id == models.GameRelease.id)
        .join(models.Game, models.GameRelease.game_id == models.Game.id)
        .filter(
            models.UserLibraryEntry.user_id == user.id,
            models.UserLibraryEntry.id != collection.id,
            models.GameRelease.platform_id == here,
            models.Game.igdb_id.is_(None),
            models.Game.is_dlc.is_(False),
            models.Game.is_collection.is_(False),
            ~models.UserLibraryEntry.collections.any(),
        )
    )
    owned = [(entry_id, _words(title)) for entry_id, title in titles_owned]
    close: list[tuple[Row, int, models.GameRelease]] = []
    for row in open_rows:
        name = _words(row.name)
        for entry_id, words in owned:
            entry = _entry(db, user, entry_id) if _similar(name, words) else None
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
    by_dlc = False  # IGDB only knows the games as this collection's DLC
    if credentials is None:
        summary = "Add your IGDB keys in Settings to get the list of games. You can still pick games from your library."
    else:
        try:
            collection_id = _collection_igdb_id(current_user, entry)
            found = _listed(igdb.games_in_collection(*credentials, collection_id)) if collection_id else []
            if collection_id and not found and entry.release.game.is_collection:
                sold = igdb.games_sold_as_dlc(*credentials, collection_id)
                found = [Listed(name, g.get("versions") or [g] if g else [], dlc_id) for dlc_id, name, g in sold]
                by_dlc = bool(found)
            listed = len(found)
            rows, have, extra = _rows(db, current_user, entry, found)
            if by_dlc and any(r.dlc for r in rows):
                rows = [r for r in rows if r.dlc]  # the rest are DLC they don't own
            summary = f"IGDB lists {listed} game{'' if listed == 1 else 's'}." if listed else "IGDB has no list of games for this one."
        except httpx.HTTPError as exc:
            logger.warning("collections: IGDB list failed for entry %d: %s", entry_id, type(exc).__name__)
            summary = "IGDB didn’t answer. Close this and try again, or pick games from your library."
    if have:
        summary += " You already have them all" if have == listed else f" You already have {have}"
        summary += f", plus {extra} that IGDB doesn’t list." if extra else "."
    members = sorted(entry.members, key=lambda m: (m.title.casefold(), m.release.display_platform))
    _label_same_names(db, members)
    return templates.TemplateResponse(
        request=request,
        name="partials/_collection_games.html",
        context={
            "entry": entry,
            "rows": rows,
            "members": members,
            "summary": summary,
            "dlc": sum(r.dlc for r in rows),
            "new": sum(r.entry_id is None for r in rows),
            "played_on": next((r.played_on for r in rows if r.played_on), None),
        },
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
    played_on: int | None = Query(None),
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
            row = Row(name=mine.title, was=templates.env.filters["release_year"](mine.release) or "", cover_url=art)
            _use(row, mine)
            rows = [row]
    elif igdb_id and credentials:
        try:
            rows, _, _ = _rows(db, current_user, entry, _listed(igdb.games_by_id(*credentials, [igdb_id])), played_on)
        except httpx.HTTPError as exc:
            logger.warning("collections: IGDB lookup of game %d failed: %s", igdb_id, type(exc).__name__)
    # Another match for one of the collection's DLC.
    dlc = _entry(db, current_user, dlc_entry_id) if dlc_entry_id else None
    if rows and dlc and _is_its_dlc(dlc, entry):
        _from_dlc(rows[0], dlc, entry, picked=True)
    return templates.TemplateResponse(request=request, name="partials/_collection_rows.html", context={"rows": rows})


def _is_its_dlc(dlc: models.UserLibraryEntry, collection: models.UserLibraryEntry) -> bool:
    game = dlc.release.game
    return game.is_dlc and game.parent_id == collection.release.game_id


def _keep_played_on(release: models.GameRelease, pick: dict) -> None:
    """The console the whole collection is from, for the release lines."""
    if pick.get("played_on"):
        raw = dict(release.raw_data or {})
        raw["igdb"] = {**(raw.get("igdb") or {}), "played_on": int(pick["played_on"])}
        release.raw_data = raw


def _match_dlc(db: Session, dlc: models.UserLibraryEntry, collection: models.UserLibraryEntry, pick: dict) -> int | None:
    """A DLC that is one of the games: its match and its name. Returns the IGDB
    id to fetch details for, if it was matched just now."""
    game = dlc.release.game
    name = str(pick.get("shown") or "").strip()
    if not name and not game.display_name_user_set and _own_name(dlc, collection):
        name = str(pick.get("name") or "").strip() or _own_name(dlc, collection)
    if name and name != game.display_title:
        game.display_name, game.display_name_user_set = name, True
    igdb_id = int(pick["igdb_id"]) if pick.get("igdb_id") else None
    if igdb_id is None or game.igdb_id == igdb_id:
        return None
    if game.igdb_id is None:
        game.igdb_id = igdb_id
        db.flush()
    _keep_played_on(dlc.release, pick)
    return igdb_id


def _find_or_create(
    db: Session, user: models.User, pick: dict, platform: models.Platform, collection: models.UserLibraryEntry | None = None
) -> tuple[models.UserLibraryEntry, bool]:
    """The user's copy of this IGDB game on this platform, made if missing. For
    a collection, one that isn't another collection's. Without an IGDB id it's
    a collection the user named."""
    igdb_id = int(pick["igdb_id"]) if pick.get("igdb_id") else None
    if igdb_id:
        same = db.query(models.Game).filter(models.Game.igdb_id == igdb_id, models.Game.is_dlc.is_(False))
    else:
        named = models.Game.title == str(pick["name"]).strip()
        same = db.query(models.Game).filter(named, models.Game.igdb_id.is_(None), models.Game.is_collection.is_(True))
    names = (platform.name, platform.display_title)
    game = release = None
    for g in same.order_by(models.Game.id):
        there = next((r for r in g.releases if r.platform_id == platform.id or r.platform in names), None)
        entry = db.query(models.UserLibraryEntry).filter_by(user_id=user.id, release_id=there.id).first() if there else None
        if entry is not None and not (collection and _spoken_for(entry, collection)):
            return entry, False
        if entry is None and game is None:
            game, release = g, there  # a record with room for a copy here
    if game is None:
        # Chosen by hand from IGDB, so no title guess may change it later.
        name = str(pick["name"]).strip()
        game = models.Game(
            title=name,
            display_name=str(pick.get("shown") or "").strip() or name,
            igdb_id=igdb_id,
            display_name_user_set=True,
            is_dlc_user_set=True,
            is_collection_user_set=True,
            parent_id_user_set=True,
        )
        db.add(game)
        db.flush()
    if release is None:
        release = models.GameRelease(game_id=game.id, platform=platform.display_title, platform_id=platform.id, source="manual")
        _keep_played_on(release, pick)
        db.add(release)
        db.flush()
    entry = models.UserLibraryEntry(user_id=user.id, release_id=release.id, import_source="manual")
    db.add(entry)
    db.flush()
    return entry, True


@router.post("/library/entries/{entry_id}/collection-games")
def add_collection_games(
    entry_id: int,
    pick: list[str] = Form([]),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_web_user),
):
    """Put the picked games in the collection: new ones on its platform, the
    user's own as they are, and its DLC as the games they are."""
    collection = _entry(db, current_user, entry_id)
    if collection is None:
        return Response(status_code=404)
    here = collection.release.platform_obj
    if not pick or here is None or collection.release.game.is_dlc:
        return Response(status_code=400)
    created: list[tuple[models.UserLibraryEntry, int]] = []
    matched: list[tuple[models.UserLibraryEntry, int]] = []
    dlc = 0
    for raw in pick:
        try:
            data = json.loads(raw)
        except ValueError:
            data = None
        data = data if isinstance(data, dict) else {}
        member, new = None, False
        if data.get("entry_id"):
            member = _entry(db, current_user, int(data["entry_id"]))
        elif data.get("igdb_id") and str(data.get("name") or "").strip():
            member, new = _find_or_create(db, current_user, data, here, collection)
        theirs = member is not None and member.release.game.is_dlc
        if member is None or member.id == collection.id or (theirs and not _is_its_dlc(member, collection)):
            db.rollback()
            return Response(status_code=400)
        if new:
            created.append((member, int(data["igdb_id"])))
        elif theirs:
            dlc += 1
            found = _match_dlc(db, member, collection, data)
            if found:
                matched.append((member, found))
        if member not in collection.members:
            collection.members.append(member)
    collection.release.game.is_collection = True
    collection.release.game.is_collection_user_set = True
    db.commit()

    _save_details(db, current_user, [*created, *matched])
    # `new`: the popup looks for the art these don't have yet.
    return {"added": len(created), "linked": len(pick) - len(created) - dlc, "dlc": dlc, "new": [e.id for e, _ in created]}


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
    row.was = templates.env.filters["release_year"](entry.release) or ""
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
            row = Row(name=g["name"], was=str(g["year"] or ""), cover_url=g["cover_url"], igdb_id=g["id"], platforms=options)
            row.note, row.ticked = "Not in your library yet", False
            rows.append(row)
    return sorted(rows, key=lambda r: (r.entry_id is None, r.name.casefold()))


def _game_entry(db: Session, user: models.User, entry_id: int) -> models.UserLibraryEntry | None:
    """An entry that can be in a collection: a game, or a DLC that is one."""
    entry = _entry(db, user, entry_id)
    return entry if entry and not entry.release.game.is_collection else None


def _base_game(db: Session, user: models.User, entry: models.UserLibraryEntry) -> models.UserLibraryEntry | None:
    """For a DLC, the copy of its base game: the collection it's most likely in."""
    game = entry.release.game
    if not game.is_dlc or not game.parent_id:
        return None
    same_store = models.GameRelease.source == entry.release.source
    return _library(db, user).filter(models.GameRelease.game_id == game.parent_id, same_store).first()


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
        summary = "It isn’t matched to IGDB, so search for the collection."
    else:
        try:
            found = igdb.collections_with(*credentials, igdb_id)
            rows = _collection_rows(db, current_user, entry, found)
            count = f"{len(found)} collection{'' if len(found) == 1 else 's'}"
            summary = f"IGDB has it in {count}." if found else "IGDB doesn’t have it in a collection."
        except httpx.HTTPError as exc:
            logger.warning("collections: IGDB lookup for entry %d failed: %s", entry_id, type(exc).__name__)
            summary = "IGDB didn’t answer. Close this and try again, or search your own collections."
    base = _base_game(db, current_user, entry)
    if base and base not in entry.collections and base.id not in {r.entry_id for r in rows}:
        rows.insert(0, _collection_row(base))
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
