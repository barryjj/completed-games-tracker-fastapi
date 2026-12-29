import datetime
import os
from collections.abc import Iterator

from sqlalchemy import (
    Boolean,
    Column,
    Date,
    DateTime,
    Float,
    ForeignKey,
    Integer,
    String,
    Table,
    Text,
    UniqueConstraint,
    create_engine,
    event,
)
from sqlalchemy.orm import Mapped, Session, declarative_base, mapped_column, relationship, sessionmaker
from sqlalchemy.types import JSON

from . import titles

# All 14 Catppuccin accent names valid for the Platform.color field.
CTP_ACCENTS = (
    "rosewater",
    "flamingo",
    "pink",
    "mauve",
    "red",
    "maroon",
    "peach",
    "yellow",
    "green",
    "teal",
    "sky",
    "sapphire",
    "blue",
    "lavender",
)


def _platform_heuristic_css(name: str) -> str:
    """Return a tag-platform-* CSS class from a raw platform name string.

    Used when no Platform row is linked (fallback). Outputs Catppuccin accent
    class names (tag-platform-red, etc.) to match the DB-driven path.
    Checks are ordered from most-specific to least to avoid false matches
    (e.g. "pc engine" must come before the generic "pc" check).
    """
    p = name.lower()
    if "steam" in p:
        return "tag-platform-teal"
    if "playdate" in p:
        return "tag-platform-rosewater"
    if "wonderswan" in p:
        return "tag-platform-pink"
    if "arcade" in p:
        return "tag-platform-flamingo"
    if any(kw in p for kw in ("quest", "oculus")):
        return "tag-platform-blue"
    if "neo geo" in p:
        return "tag-platform-maroon"
    if any(kw in p for kw in ("turbografx", "pc engine", "supergrafx")):
        return "tag-platform-mauve"
    if any(kw in p for kw in ("atari", "3do", "evercade")):
        return "tag-platform-peach"
    # Blue, matching the Sega family in the platforms table -- the logo, Sonic.
    # Yellow is now reserved for "this platform string matched nothing", which
    # would otherwise render the same as a recognised-but-unlinked Sega name.
    if any(kw in p for kw in ("sega", "dreamcast", "genesis", "saturn", "master system", "game gear", "mega drive", "sg-1000")):
        return "tag-platform-blue"
    if "ps" in p or "playstation" in p:
        return "tag-platform-lavender"
    if any(
        kw in p
        for kw in (
            "switch",
            "nintendo",
            "wii",
            "nes",
            "snes",
            "famicom",
            "virtual boy",
            "game boy",
            "gameboy",
            "n64",
            "gamecube",
            "satellaview",
            "64dd",
            "dsi",
        )
    ):
        return "tag-platform-red"
    if "xbox" in p:
        return "tag-platform-green"
    if "android" in p:
        return "tag-platform-green"
    if any(kw in p for kw in ("ios", "mac", "apple", "iphone", "ipad", "browser")):
        return "tag-platform-sky"
    if any(kw in p for kw in ("amiga", "dos", "linux")):
        return "tag-platform-sapphire"
    if "pc" in p and "engine" not in p:
        return "tag-platform-sapphire"
    if "windows" in p:
        return "tag-platform-sapphire"
    return "tag-platform-other"


DB_URL = os.getenv("DATABASE_URL", "sqlite:///backend/app.db")
engine = create_engine(
    DB_URL,
    connect_args={"check_same_thread": False, "timeout": 15} if DB_URL.startswith("sqlite") else {},
)

if DB_URL.startswith("sqlite"):
    from sqlalchemy import event as _sa_event

    @_sa_event.listens_for(engine, "connect")
    def _set_sqlite_pragma(conn, _record):
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=10000")
        conn.execute("PRAGMA foreign_keys=ON")
        titles.register_sqlite_functions(conn)


def title_search(q: str, *columns, word_start: bool = False):
    """Filter clause for a title search box: matches if the query appears in
    any of `columns`, compared through titles.search_fold — accents, case,
    punctuation and spaces ignored, numerals compared both as typed and
    canonicalised (see search_fold for why both).

    word_start=True keeps a quick-find's "starts a word" rule instead of
    matching anywhere; spaces have to stay for that, so "spiderman" won't
    find "Spider-Man" there (it will everywhere else).
    """
    from sqlalchemy import String, func, literal, or_, true

    clauses = []
    for sql_fn, numbers in ((func.cgt_fold, False), (func.cgt_fold_num, True)):
        needle = titles.search_fold(q, numbers)
        if not needle:
            continue
        for col in columns:
            folded = sql_fn(col, type_=String)
            if word_start:
                clauses.append(func.instr(literal(" ") + folded, " " + needle) > 0)
            else:
                clauses.append(func.instr(func.replace(folded, " ", ""), needle.replace(" ", "")) > 0)
    return or_(*clauses) if clauses else true()


SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False)
Base = declarative_base()


class User(Base):
    __tablename__ = "users"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    name: Mapped[str] = mapped_column(String, nullable=False)
    username: Mapped[str] = mapped_column(String, unique=True, nullable=True, index=True)
    password_hash: Mapped[str] = mapped_column(String, nullable=True)
    api_token: Mapped[str] = mapped_column(String, unique=True, nullable=True, index=True)
    steam_id64: Mapped[str | None] = mapped_column(String, nullable=True)
    steam_api_key: Mapped[str | None] = mapped_column(String, nullable=True)
    # Steam's display name from the OpenID flow. Stored only for "Signed in
    # as <name>" UI affordance — not used in any lookup or auth decision.
    steam_persona_name: Mapped[str | None] = mapped_column(String, nullable=True)
    # Steam profile avatar URL (medium size from GetPlayerSummaries).
    # Decorative only — shown next to persona name on the Steam configure page.
    steam_avatar_url: Mapped[str | None] = mapped_column(String, nullable=True)
    steam_last_synced_at: Mapped[datetime.datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    steam_last_dlc_synced_at: Mapped[datetime.datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    steam_session_id: Mapped[str | None] = mapped_column(String, nullable=True)
    steam_login_secure: Mapped[str | None] = mapped_column(String, nullable=True)
    # The long-lived half of a Steam session. steam_login_secure is a 24-hour
    # access token -- its own JWT claims say so, and carry an rt_exp naming this
    # token's expiry, months out. Capturing only the access token is why the
    # desktop app wanted a sign-in every day (#208).
    steam_refresh_token: Mapped[str | None] = mapped_column(String, nullable=True)
    # From the access token's rt_exp claim, so the app knows when the refresh
    # token genuinely dies rather than discovering it mid-sync.
    steam_refresh_expires_at: Mapped[datetime.datetime | None] = mapped_column(DateTime, nullable=True)
    # PSN tracks psn_npsso_captured_at; Steam had no equivalent, so nothing
    # could say how old the credentials were or warn before a sync failed.
    steam_cookies_captured_at: Mapped[datetime.datetime | None] = mapped_column(DateTime, nullable=True)
    # PSN credentials (capture framework — Tauri step 3). The NPSSO token is
    # captured via the desktop WebView (or pasted manually); it's exchanged
    # for access/refresh tokens by the PSN sync when that phase lands. The
    # Online ID is needed to resolve accountId for the library crawl.
    psn_npsso: Mapped[str | None] = mapped_column(String, nullable=True)
    psn_npsso_captured_at: Mapped[datetime.datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    psn_online_id: Mapped[str | None] = mapped_column(String, nullable=True)
    # PSN profile avatar URL (largest size from the profile2 avatarUrls list).
    psn_avatar_url: Mapped[str | None] = mapped_column(String, nullable=True)
    # Telemetry from the last PSN crawl — fetched-vs-reported counts per feed,
    # membership and platform breakdowns. Genuinely about the crawl rather than
    # the library, so it's stored rather than derived; on the User because
    # there is exactly one current value per account.
    psn_last_sync_report: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    psn_last_synced_at: Mapped[datetime.datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # SteamGridDB API key — used to look up community cover art for manual
    # entries, PSN entries, or any DLC/game whose Steam art is missing/ugly.
    steamgriddb_api_key: Mapped[str | None] = mapped_column(String, nullable=True)
    # Twitch / IGDB credentials (client credentials flow — no user OAuth).
    # Used for IGDB game search, cover art, and platform data.
    twitch_client_id: Mapped[str | None] = mapped_column(String, nullable=True)
    twitch_client_secret: Mapped[str | None] = mapped_column(String, nullable=True)
    created_at: Mapped[datetime.datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.datetime.now(datetime.UTC))

    __table_args__ = {"sqlite_autoincrement": True}


class PlatformFamily(Base):
    """Groups platforms by manufacturer / ecosystem (PlayStation, Nintendo, etc.).

    color: default Catppuccin accent for all member platforms. Individual
           Platform.color still wins when set — family color is the fallback.
    igdb_id: IGDB platform_family id, nullable for custom families.
    """

    __tablename__ = "platform_families"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    name: Mapped[str] = mapped_column(String, nullable=False, unique=True)
    igdb_id: Mapped[int | None] = mapped_column(Integer, nullable=True, unique=True)
    color: Mapped[str | None] = mapped_column(String, nullable=True)

    platforms: Mapped[list["Platform"]] = relationship("Platform", back_populates="family")

    __table_args__ = {"sqlite_autoincrement": True}


class Platform(Base):
    """A gaming platform — either sourced from IGDB or user-created.

    name: IGDB canonical name (immutable for IGDB rows). For custom rows, the
          user-set name used for matching against GameRelease.platform strings.
    display_name: What shows in the UI. Defaults to name. User can rename freely
                  (e.g. "Nintendo Entertainment System" → "NES").
    color: A Catppuccin accent key ("red", "green", "teal", …). None = inherit
           from family, then fall back to string heuristic.
    family_id: FK to PlatformFamily — nullable, used for grouping and bulk
               color assignment.
    is_custom: True for non-IGDB entries (e.g. the "Steam" custom platform).
    """

    __tablename__ = "platforms"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    igdb_id: Mapped[int | None] = mapped_column(Integer, nullable=True, unique=True)
    name: Mapped[str] = mapped_column(String, nullable=False, unique=True)
    display_name: Mapped[str | None] = mapped_column(String, nullable=True)
    color: Mapped[str | None] = mapped_column(String, nullable=True)
    family_id: Mapped[int | None] = mapped_column(Integer, ForeignKey("platform_families.id"), nullable=True)
    is_custom: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)

    family: Mapped["PlatformFamily | None"] = relationship("PlatformFamily", back_populates="platforms")
    releases: Mapped[list["GameRelease"]] = relationship("GameRelease", back_populates="platform_obj")
    aliases: Mapped[list["PlatformAlias"]] = relationship("PlatformAlias", back_populates="platform", cascade="all, delete-orphan")

    @property
    def display_title(self) -> str:
        return self.display_name or self.name

    @property
    def effective_color(self) -> str | None:
        """Own color → family color → None."""
        return self.color or (self.family.color if self.family else None)

    @property
    def css_class(self) -> str:
        c = self.effective_color
        if c:
            return f"tag-platform-{c}"
        return _platform_heuristic_css(self.name)

    __table_args__ = {"sqlite_autoincrement": True}


class PlatformAlias(Base):
    """User-managed alternate names / abbreviations for a platform.

    e.g. "PS4", "PSX", "SNES" all resolve to their canonical Platform rows
    via resolve_platform_id(). No restrictions on alias content — users can
    add whatever they recognise.
    """

    __tablename__ = "platform_aliases"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    platform_id: Mapped[int] = mapped_column(Integer, ForeignKey("platforms.id", ondelete="CASCADE"), nullable=False, index=True)
    alias: Mapped[str] = mapped_column(String, nullable=False)
    created_at: Mapped[datetime.datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.datetime.now(datetime.UTC))

    platform: Mapped["Platform"] = relationship("Platform", back_populates="aliases")

    __table_args__ = {"sqlite_autoincrement": True}


def _norm_platform(s: str) -> str:
    """Normalize a platform string for fuzzy comparison: lowercase, strip punctuation and spaces."""
    import re

    s = s.lower()
    s = re.sub(r"[^\w]", "", s)  # strip all non-alphanumeric
    return s


# The platforms table is a dozen rows that never change during a request, and
# resolve_platform_id was reading it from the database on every single call --
# up to five queries each, two of them full-table scans. Building the PSN
# review queue calls it once per platform per row: 3,369 queries and 534ms for
# 561 rows, nearly all of it re-reading the same twelve rows. Read once per
# session and answered from memory, the same build is 5 queries and 32ms.
#
# Same lookup order, same results; the only thing that changes is where the
# data comes from. Invalidated on flush whenever a Platform or PlatformAlias is
# touched, so a caller that adds a platform mid-session still sees it (#196).
_PLATFORM_INDEX_KEY = "_cgt_platform_index"


class _PlatformIndex:
    """Every lookup resolve_platform_id needs, resolved in memory."""

    __slots__ = ("by_name", "by_display", "by_alias", "normalized", "igdb_by_id")

    def __init__(self, platforms: list, aliases: list):
        self.by_name: dict[str, int] = {}
        self.by_display: dict[str, int] = {}
        self.by_alias: dict[str, int] = {}
        self.normalized: dict[str, int] = {}
        self.igdb_by_id: dict[int, int | None] = {}
        # First row wins, matching what .first() returned on an unordered query.
        for p in platforms:
            self.igdb_by_id[p.id] = p.igdb_id
            if p.name:
                self.by_name.setdefault(p.name, p.id)
                self.normalized.setdefault(_norm_platform(p.name), p.id)
            if p.display_name:
                self.by_display.setdefault(p.display_name.casefold(), p.id)
                self.normalized.setdefault(_norm_platform(p.display_name), p.id)
        for a in aliases:
            if a.alias:
                self.by_alias.setdefault(a.alias.casefold(), a.platform_id)
                self.normalized.setdefault(_norm_platform(a.alias), a.platform_id)


def platform_index(db: Session) -> _PlatformIndex:
    """The session's platform index, built on first use."""
    idx = db.info.get(_PLATFORM_INDEX_KEY)
    if idx is None:
        idx = _PlatformIndex(db.query(Platform).order_by(Platform.id).all(), db.query(PlatformAlias).all())
        db.info[_PLATFORM_INDEX_KEY] = idx
    return idx


@event.listens_for(Session, "after_flush")
def _drop_platform_index(session, _flush_context):
    """Any change to a platform or an alias throws the index away.

    Without this, a caller that adds a platform and then resolves against it in
    the same session would be answered from a stale copy -- which is exactly
    what the tests do.
    """
    for obj in (*session.new, *session.dirty, *session.deleted):
        if isinstance(obj, (Platform, PlatformAlias)):
            session.info.pop(_PLATFORM_INDEX_KEY, None)
            return


def resolve_platform_id(db: Session, platform_name: str) -> int | None:
    """Look up a Platform row by name, display_name, or alias and return its id.

    Checks in order:
      1. Exact match on Platform.name
      2. Case-insensitive match on Platform.display_name
      3. Case-insensitive match on PlatformAlias.alias
      4. Normalized match (strip punctuation/spaces) against all names and aliases
      5. Substring match — input normalized is contained in a platform's normalized name or vice versa
      6. Fuzzy similarity match via SequenceMatcher (threshold: 0.82)

    Returns None only if nothing scores above the threshold.
    Never creates new Platform rows.
    """
    from difflib import SequenceMatcher

    if not platform_name:
        return None
    name = platform_name.strip()
    idx = platform_index(db)

    # 1. Exact name
    if name in idx.by_name:
        return idx.by_name[name]

    # 2. Case-insensitive display_name
    folded = name.casefold()
    if folded in idx.by_display:
        return idx.by_display[folded]

    # 3. Case-insensitive alias
    if folded in idx.by_alias:
        return idx.by_alias[folded]

    # Ambiguous brand-only strings — too vague to fuzzy-match confidently.
    # Return None unless an explicit alias already matched above.
    _AMBIGUOUS = {"nintendo", "sega", "atari", "sony", "microsoft", "nec", "snk", "bandai", "namco"}
    if _norm_platform(name) in _AMBIGUOUS:
        return None

    needle = _norm_platform(name)
    if not needle:
        return None
    candidates = idx.normalized

    # 4. Normalized exact match
    if needle in candidates:
        return candidates[needle]

    # 5. Substring match — the shorter string must be at least 50% of the longer one
    # to avoid short tokens like "nes" matching "genesis" or "nintendo" matching everything.
    for cand, pid in candidates.items():
        if not cand:
            continue
        shorter, longer = (needle, cand) if len(needle) <= len(cand) else (cand, needle)
        if shorter in longer and len(shorter) >= len(longer) * 0.5:
            return pid

    # 6. Fuzzy similarity
    best_score = 0.0
    best_pid = None
    for cand, pid in candidates.items():
        if not cand:
            continue
        score = SequenceMatcher(None, needle, cand).ratio()
        if score > best_score:
            best_score = score
            best_pid = pid

    if best_score >= 0.79:
        return best_pid

    return None


class Game(Base):
    __tablename__ = "games"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    title: Mapped[str] = mapped_column(String, nullable=False, index=True)
    # User-facing title override — strips junk suffixes (™, ®, ©) from imported titles.
    # If set, use this everywhere; fall back to title when None.
    display_name: Mapped[str | None] = mapped_column(String, nullable=True)
    # True if this entry is a DLC (add-on for another game)
    is_dlc: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, index=True)
    # True if this entry is itself a collection (e.g. Anniversary Collection)
    is_collection: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, index=True)
    # DLC -> base game. Collections are UserLibraryEntry.collections, not this.
    parent_id: Mapped[int | None] = mapped_column(Integer, ForeignKey("games.id", ondelete="SET NULL"), nullable=True, index=True)
    igdb_id: Mapped[int | None] = mapped_column(Integer, nullable=True, unique=True)
    # User-override flags. When True, the corresponding field has been explicitly
    # set by the user and no heuristic (sync's _clean_title, enrichment worker,
    # backfills) is allowed to touch it. The user's edit is law.
    display_name_user_set: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    is_dlc_user_set: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    is_collection_user_set: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    parent_id_user_set: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    created_at: Mapped[datetime.datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.datetime.now(datetime.UTC))

    @property
    def display_title(self) -> str:
        return self.display_name or self.title

    parent: Mapped["Game | None"] = relationship("Game", remote_side="Game.id", back_populates="children")
    children: Mapped[list["Game"]] = relationship("Game", back_populates="parent")
    releases: Mapped[list["GameRelease"]] = relationship("GameRelease", back_populates="game")
    canonical_artwork: Mapped[list["GameArtwork"]] = relationship(
        "GameArtwork",
        back_populates="game",
        primaryjoin="GameArtwork.game_id == Game.id",
        foreign_keys="GameArtwork.game_id",
    )
    __table_args__ = {"sqlite_autoincrement": True}

    user_artwork: Mapped[list["UserArtwork"]] = relationship(
        "UserArtwork",
        back_populates="game",
        primaryjoin="UserArtwork.game_id == Game.id",
        foreign_keys="UserArtwork.game_id",
    )


class GameRelease(Base):
    """One row per game+platform combination. Holds platform-specific metadata and the raw API payload."""

    __tablename__ = "game_releases"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    game_id: Mapped[int] = mapped_column(Integer, ForeignKey("games.id"), nullable=False, index=True)
    # e.g. "Steam", "PS5", "PS4", "Switch", "iOS", "Manual"
    platform: Mapped[str] = mapped_column(String, nullable=False)
    # FK to the platforms table — nullable so old/unrecognised strings still work.
    platform_id: Mapped[int | None] = mapped_column(Integer, ForeignKey("platforms.id"), nullable=True, index=True)
    # "steam" | "psn" | "manual"
    source: Mapped[str] = mapped_column(String, nullable=False, index=True)
    # steam_app_id or psn_title_id — stored as string to handle both
    external_id: Mapped[str | None] = mapped_column(String, nullable=True, index=True)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    # full API payload — mine later without needing schema changes
    raw_data: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    # set when appdetails enrichment has run for this entry (null = never enriched)
    metadata_fetched_at: Mapped[datetime.datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime.datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.datetime.now(datetime.UTC))

    game: Mapped["Game"] = relationship("Game", back_populates="releases")
    platform_obj: Mapped["Platform | None"] = relationship("Platform", back_populates="releases")
    artwork: Mapped[list["GameArtwork"]] = relationship("GameArtwork", back_populates="release")
    library_entries: Mapped[list["UserLibraryEntry"]] = relationship("UserLibraryEntry", back_populates="release")

    __table_args__ = (
        UniqueConstraint("game_id", "platform", name="uq_release_game_platform"),
        {"sqlite_autoincrement": True},
    )

    @property
    def display_platform(self) -> str:
        """Display label — linked Platform's display_title when available, else raw string."""
        if self.platform_obj:
            return self.platform_obj.display_title
        return self.platform

    @property
    def platform_tag_class(self) -> str:
        """CSS class for the platform badge — DB colour when linked, heuristic fallback."""
        if self.platform_obj:
            return self.platform_obj.css_class
        return _platform_heuristic_css(self.platform)


class GameArtwork(Base):
    """Visual assets for a game release or game (platform-sourced or auto-fetched).

    Scope:
      - release_id set, game_id null  → platform-specific art (Steam CDN, PSN, etc.)
      - game_id set, release_id null  → game-level canonical art for grouped view
      At least one must be set.

    artwork_type values: 'cover_v' | 'cover_h' | 'hero' | 'logo' | 'icon' | 'background'
    source values:       'steam' | 'psn' | 'sgdb' | 'igdb'

    Resolution priority (lower = more specific, wins first):
      UserArtwork (entry or game level) > GameArtwork native (steam/psn) > GameArtwork sgdb

    sort_order: within a (release/game, artwork_type, source) group, 0 = preferred candidate.
    is_valid: set False when the URL is confirmed broken during the verification pass.
    """

    __tablename__ = "game_artwork"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    # One of release_id / game_id must be set.
    release_id: Mapped[int | None] = mapped_column(Integer, ForeignKey("game_releases.id", ondelete="CASCADE"), nullable=True)
    game_id: Mapped[int | None] = mapped_column(Integer, ForeignKey("games.id", ondelete="CASCADE"), nullable=True)
    artwork_type: Mapped[str] = mapped_column(String, nullable=False)
    source: Mapped[str] = mapped_column(String, nullable=False)
    # The native API field name this URL came from, e.g. 'header_image',
    # 'GAMEHUB_COVER_ART'. Useful for debugging and future re-fetching.
    source_type_raw: Mapped[str | None] = mapped_column(String, nullable=True)
    url: Mapped[str] = mapped_column(String, nullable=False)
    mime_type: Mapped[str | None] = mapped_column(String, nullable=True)
    width: Mapped[int | None] = mapped_column(Integer, nullable=True)
    height: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # Verification state — set by the background URL-check pass.
    is_valid: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    verified_at: Mapped[datetime.datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # Within a (release/game, artwork_type, source) group: 0 = preferred, higher = alternatives.
    sort_order: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    created_at: Mapped[datetime.datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    release: Mapped["GameRelease | None"] = relationship("GameRelease", back_populates="artwork")
    game: Mapped["Game | None"] = relationship("Game", back_populates="canonical_artwork", foreign_keys=[game_id])

    __table_args__ = (
        # SQLite treats NULLs as distinct in unique constraints, so:
        #   release-level rows (release_id set, game_id null) → governed by first constraint
        #   game-level rows (game_id set, release_id null)    → governed by second constraint
        UniqueConstraint("release_id", "artwork_type", "source", name="uq_artwork_release_type_source"),
        UniqueConstraint("game_id", "artwork_type", "source", name="uq_artwork_game_type_source"),
        {"sqlite_autoincrement": True},
    )


class UserArtwork(Base):
    """Artwork explicitly chosen by a user — overrides GameArtwork at render time.

    Scope:
      - entry_id set, game_id null → override for a specific platform entry (unique view)
      - game_id set, entry_id null → canonical for this game in grouped/cross-platform view
      One of the two must be set.

    source values: 'sgdb' (auto-fill or picker), 'user_url', 'user_upload'
    For user_upload, file_path is set; url is derived from the upload-serve route.
    """

    __tablename__ = "user_artwork"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    user_id: Mapped[int] = mapped_column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    entry_id: Mapped[int | None] = mapped_column(Integer, ForeignKey("user_library.id", ondelete="CASCADE"), nullable=True, index=True)
    game_id: Mapped[int | None] = mapped_column(Integer, ForeignKey("games.id", ondelete="CASCADE"), nullable=True, index=True)
    artwork_type: Mapped[str] = mapped_column(String, nullable=False)
    source: Mapped[str] = mapped_column(String, nullable=False)
    url: Mapped[str | None] = mapped_column(String, nullable=True)
    file_path: Mapped[str | None] = mapped_column(String, nullable=True)  # user_upload only
    mime_type: Mapped[str | None] = mapped_column(String, nullable=True)
    width: Mapped[int | None] = mapped_column(Integer, nullable=True)
    height: Mapped[int | None] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime.datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.datetime.now(datetime.UTC))

    user: Mapped["User"] = relationship("User")
    entry: Mapped["UserLibraryEntry | None"] = relationship("UserLibraryEntry", back_populates="user_artwork")
    game: Mapped["Game | None"] = relationship("Game", back_populates="user_artwork", foreign_keys=[game_id])

    __table_args__ = (
        UniqueConstraint("user_id", "entry_id", "artwork_type", name="uq_user_artwork_entry_type"),
        UniqueConstraint("user_id", "game_id", "artwork_type", name="uq_user_artwork_game_type"),
        {"sqlite_autoincrement": True},
    )


# Which games are in which collection, between two library entries (#153): each
# copy of a collection holds its own games, and a game can be in several.
collection_members = Table(
    "collection_members",
    Base.metadata,
    Column("collection_entry_id", Integer, ForeignKey("user_library.id", ondelete="CASCADE"), primary_key=True),
    Column("member_entry_id", Integer, ForeignKey("user_library.id", ondelete="CASCADE"), primary_key=True, index=True),
)

# A DLC that is a whole game (Steam sells SEGA Mega Drive's games that way), and
# the library entry for that game. Completions go on the game, not the DLC.
dlc_games = Table(
    "dlc_games",
    Base.metadata,
    Column("dlc_entry_id", Integer, ForeignKey("user_library.id", ondelete="CASCADE"), primary_key=True),
    Column("game_entry_id", Integer, ForeignKey("user_library.id", ondelete="CASCADE"), nullable=False, index=True),
)


class UserLibraryEntry(Base):
    """User's ownership of a specific game release. One row per user+release combo."""

    __tablename__ = "user_library"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    user_id: Mapped[int] = mapped_column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    release_id: Mapped[int] = mapped_column(Integer, ForeignKey("game_releases.id"), nullable=False, index=True)
    playtime_minutes: Mapped[int | None] = mapped_column(Integer, nullable=True)
    last_played_at: Mapped[datetime.datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # True = entry hidden from the default library view (soundtracks, artbooks, etc.)
    is_hidden: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, index=True)
    # True when the user explicitly toggled is_hidden — the auto-hide heuristic
    # must not touch this entry. Same pattern as the *_user_set flags on Game.
    is_hidden_user_set: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    # Detail-pane hero logo placement — preset anchor ('top-left', 'top-center',
    # 'top-right', 'center', 'bottom-center', 'bottom-right') or 'hidden'.
    # NULL = default bottom-left. Cosmetic, per entry.
    logo_position: Mapped[str | None] = mapped_column(String, nullable=True)
    # Hero-logo size preset: 'small' | 'large' | 'xlarge'; NULL = default.
    logo_scale: Mapped[str | None] = mapped_column(String, nullable=True)
    # "steam_import" | "psn_import" | "manual"
    import_source: Mapped[str] = mapped_column(String, nullable=False, default="manual", index=True)
    # if access comes from owning a parent collection, points to that collection's library entry
    parent_entry_id: Mapped[int | None] = mapped_column(Integer, ForeignKey("user_library.id", ondelete="CASCADE"), nullable=True)
    imported_at: Mapped[datetime.datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.datetime.now(datetime.UTC))
    updated_at: Mapped[datetime.datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.datetime.now(datetime.UTC), onupdate=lambda: datetime.datetime.now(datetime.UTC)
    )

    user: Mapped["User"] = relationship("User")
    release: Mapped["GameRelease"] = relationship("GameRelease", back_populates="library_entries")
    parent_entry: Mapped["UserLibraryEntry | None"] = relationship(
        "UserLibraryEntry", remote_side="UserLibraryEntry.id", back_populates="child_entries"
    )
    child_entries: Mapped[list["UserLibraryEntry"]] = relationship("UserLibraryEntry", back_populates="parent_entry")
    # The collections this copy is in, and (on a collection) the games in it.
    collections: Mapped[list["UserLibraryEntry"]] = relationship(
        "UserLibraryEntry",
        secondary=collection_members,
        primaryjoin=lambda: UserLibraryEntry.id == collection_members.c.member_entry_id,
        secondaryjoin=lambda: UserLibraryEntry.id == collection_members.c.collection_entry_id,
        order_by=lambda: collection_members.c.collection_entry_id,
        back_populates="members",
    )
    members: Mapped[list["UserLibraryEntry"]] = relationship(
        "UserLibraryEntry",
        secondary=collection_members,
        primaryjoin=lambda: UserLibraryEntry.id == collection_members.c.collection_entry_id,
        secondaryjoin=lambda: UserLibraryEntry.id == collection_members.c.member_entry_id,
        back_populates="collections",
    )
    # On a DLC: the entry for the game it is. On that entry: the DLC.
    played_as: Mapped["UserLibraryEntry | None"] = relationship(
        "UserLibraryEntry",
        secondary=dlc_games,
        primaryjoin=lambda: UserLibraryEntry.id == dlc_games.c.dlc_entry_id,
        secondaryjoin=lambda: UserLibraryEntry.id == dlc_games.c.game_entry_id,
        back_populates="dlc_copies",
        uselist=False,
    )
    dlc_copies: Mapped[list["UserLibraryEntry"]] = relationship(
        "UserLibraryEntry",
        secondary=dlc_games,
        primaryjoin=lambda: UserLibraryEntry.id == dlc_games.c.game_entry_id,
        secondaryjoin=lambda: UserLibraryEntry.id == dlc_games.c.dlc_entry_id,
        back_populates="played_as",
    )
    completions: Mapped[list["Completion"]] = relationship("Completion", back_populates="library_entry")
    user_artwork: Mapped[list["UserArtwork"]] = relationship("UserArtwork", back_populates="entry")

    __table_args__ = (
        UniqueConstraint("user_id", "release_id", name="uq_library_user_release"),
        {"sqlite_autoincrement": True},
    )

    @property
    def title(self) -> str:
        return self.release.game.display_name or self.release.game.title

    @property
    def for_completions(self) -> "UserLibraryEntry":
        """Where a completion of this belongs: the game, for a DLC that is one."""
        return self.played_as or self


class AchievementDefinition(Base):
    """One achievement or trophy as the GAME defines it, in one set (#136).

    Keyed by the SET, not the release: (source, set_id) -- a PSN NPWR id, a
    Steam appid. The set is the identity. Nioh's two PS4 SKUs share one
    trophy list, Shovel Knight PS4 and Vita share one, and a PSN review
    candidate that has no release yet still has a set worth reading (the
    platinum's description is what says which God of War it is). A release
    or a candidate finds its definitions by set id; nothing points the other
    way. The first cut keyed these by release and could not hold a set for
    anything in the review queue, which is most of the library.

    Shared: two users who own the same PS4 release read the same rows here and
    keep their own progress in UserAchievement. Facts, not meaning -- a row says
    what the achievement is (name, tier, icon, rarity) and nothing about what
    earning it signifies. "Is the platinum a completion" is a rule the app may
    adopt later, over data that does not care. What varies between sources is
    nullable rather than modelled separately, because Steam achievements and
    PSN trophies are far more alike than different:

        tier             PSN bronze/silver/gold/platinum; Steam null
        group_id/name    PSN trophy group ("default", or a DLC pack -- #191)
        icon_locked_url  Steam ships a greyed icon; PSN ships one
        points           Xbox gamerscore, if that day comes

    Not covered yet, on purpose -- named so each is a decision, not a gap:
      - Xbox gets `points` reserved and nothing else.
      - Nintendo has no achievements and gets nothing.
      - Progress-type achievements (PS5 "32/50") get two nullable columns on
        UserAchievement and no UI. Stored when the source provides it.
      - Completion semantics are not modelled. Platinum is tier == "platinum";
        100% is a count; "finished with it" is whatever rule comes later.

    set_id is the source's own container for the set, which is not always the
    release's external_id: a PSN release keyed by its store SKU (CUSA...) has
    its trophies under NPWR....
    """

    __tablename__ = "achievement_definitions"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    source: Mapped[str] = mapped_column(String, nullable=False)  # "psn" | "steam"
    set_id: Mapped[str] = mapped_column(String, nullable=False, index=True)
    # PSN trophyId (as text) or Steam apiname.
    external_id: Mapped[str] = mapped_column(String, nullable=False)
    name: Mapped[str] = mapped_column(String, nullable=False)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    hidden: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    tier: Mapped[str | None] = mapped_column(String, nullable=True)
    points: Mapped[int | None] = mapped_column(Integer, nullable=True)
    group_id: Mapped[str | None] = mapped_column(String, nullable=True)
    group_name: Mapped[str | None] = mapped_column(String, nullable=True)
    icon_url: Mapped[str | None] = mapped_column(String, nullable=True)
    icon_locked_url: Mapped[str | None] = mapped_column(String, nullable=True)
    # Share of players who have it, 0-100. PSN trophyEarnedRate; Steam global %.
    rarity_pct: Mapped[float | None] = mapped_column(Float, nullable=True)
    sort_order: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    # Whatever the source sent that has no column, kept whole.
    raw_data: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    created_at: Mapped[datetime.datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.datetime.now(datetime.UTC))
    updated_at: Mapped[datetime.datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    earned_by: Mapped[list["UserAchievement"]] = relationship("UserAchievement", back_populates="definition", cascade="all, delete-orphan")

    __table_args__ = (
        UniqueConstraint("source", "set_id", "external_id", name="uq_achievement_set_external"),
        {"sqlite_autoincrement": True},
    )


class UserAchievement(Base):
    """What one ACCOUNT has done with one achievement (#136, #222).

    Keyed by the user, not by a library entry. Trophies belong to the account:
    a platinum earned on a game's Steam copy through PSN's PC integration is
    on the PSN profile whether or not any PlayStation entry exists, and one
    set is shared by a PS5 copy and a Steam copy, by cross-buy PS4/Vita
    releases, and by a later rebuy. Keying by entry needed a row per entry
    for one set of trophies, and recorded nothing at all for a set with no
    entry yet -- which is most of a PSN library, since it sits in review.

    Which entries SHOW a set is a lookup (achievements.owners), not a column:
    a release's own set, plus the PC-copy link on a Steam release. An unowned
    set still counts; it just displays nowhere.

    Absent means never fetched; present with earned=False means fetched and
    not earned -- the distinction is what makes "how much of this set have
    you seen" answerable.
    """

    __tablename__ = "user_achievements"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    user_id: Mapped[int] = mapped_column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    definition_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("achievement_definitions.id", ondelete="CASCADE"), nullable=False, index=True
    )
    earned: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    earned_at: Mapped[datetime.datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # PS5 trophy progress ("32/50"); Steam does not expose it. Stored, not shown.
    progress_value: Mapped[int | None] = mapped_column(Integer, nullable=True)
    progress_target: Mapped[int | None] = mapped_column(Integer, nullable=True)
    raw_data: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    updated_at: Mapped[datetime.datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    definition: Mapped["AchievementDefinition"] = relationship("AchievementDefinition", back_populates="earned_by")

    __table_args__ = (
        UniqueConstraint("user_id", "definition_id", name="uq_user_achievement_user_definition"),
        {"sqlite_autoincrement": True},
    )


class UserAchievementSet(Base):
    """One achievement set as it stands on one account (#222).

    The source's own summary -- earned, total, per-tier counts, percent --
    recorded at sync for EVERY set the source reports: library, review
    queue, a PC copy with no entry. For PSN that is the trophy-titles feed,
    which adds up to the profile exactly; for Steam, the batch progress call
    or the rows the pass wrote. Totals read this table, so they are right as
    soon as a sync has run, not once the per-trophy pass has caught up.

    It is also the PSN trophy pass's work list: a set with no entry and no
    review row is still here to be fetched.
    """

    __tablename__ = "user_achievement_sets"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    user_id: Mapped[int] = mapped_column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    source: Mapped[str] = mapped_column(String, nullable=False)  # "psn" | "steam"
    set_id: Mapped[str] = mapped_column(String, nullable=False)  # NPWR id / appid
    title: Mapped[str | None] = mapped_column(String, nullable=True)
    platform: Mapped[str | None] = mapped_column(String, nullable=True)
    earned: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    total: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    # PSN only: {"platinum": {"earned": 1, "total": 1}, "gold": {...}, ...}
    tiers: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    progress: Mapped[int | None] = mapped_column(Integer, nullable=True)
    last_earned_at: Mapped[datetime.datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # What the passes need to fetch the set (service, version, stamps).
    raw_data: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    updated_at: Mapped[datetime.datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        UniqueConstraint("user_id", "source", "set_id", name="uq_user_achievement_set"),
        {"sqlite_autoincrement": True},
    )


class SyncMatchCandidate(Base):
    """Potential duplicate match between a manual library entry and a synced platform game.

    Created by the match-detection pass (run automatically after sync, or on demand).
    Reviewed by the user on /tools/match-review.

    status values:
      pending       – awaiting review
      merged        – user approved the merge; manual entry absorbed the synced data
      dismissed – user chose to keep entries distinct (filtered from default view,
                      re-surfaceable via "Show previously skipped" toggle)
    """

    __tablename__ = "sync_match_candidates"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    # The manual UserLibraryEntry that may be a duplicate
    manual_entry_id: Mapped[int] = mapped_column(Integer, ForeignKey("user_library.id", ondelete="CASCADE"), nullable=False, index=True)
    # The platform source and external ID of the synced game
    platform_source: Mapped[str] = mapped_column(String, nullable=False)  # "steam" | "psn"
    external_id: Mapped[str] = mapped_column(String, nullable=False)  # appid or psn title id
    synced_title: Mapped[str] = mapped_column(String, nullable=False)  # title from the sync source
    # 0.0–1.0 confidence score
    match_score: Mapped[float] = mapped_column(Float, nullable=False)
    # pending | merged | dismissed
    status: Mapped[str] = mapped_column(String, nullable=False, default="pending", index=True)
    # optional user note when keeping separate
    note: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime.datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.datetime.now(datetime.UTC))
    reviewed_at: Mapped[datetime.datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    manual_entry: Mapped["UserLibraryEntry"] = relationship("UserLibraryEntry", foreign_keys=[manual_entry_id])

    __table_args__ = (
        UniqueConstraint("manual_entry_id", "platform_source", "external_id", name="uq_match_candidate"),
        {"sqlite_autoincrement": True},
    )


class ImportCandidate(Base):
    """One proposed library entry from a spreadsheet import.

    Groups all spreadsheet rows that resolve to the same game+platform identity.
    status values:
      pending    – awaiting user review
      confirmed  – user approved; library entry + completions created
      dismissed  – user rejected
    proposed_action values:
      add_to_existing  – matched an existing UserLibraryEntry; just log completions
      create_new       – no existing entry found; will create Game+Release+Entry on confirm
      needs_review     – platform unresolved or ambiguous; requires manual decision before confirm
    """

    __tablename__ = "import_candidates"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    user_id: Mapped[int] = mapped_column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    raw_title: Mapped[str] = mapped_column(String, nullable=False)
    raw_platform: Mapped[str] = mapped_column(String, nullable=False)
    platform_id: Mapped[int | None] = mapped_column(Integer, ForeignKey("platforms.id"), nullable=True)
    # Set when proposed_action == "add_to_existing"
    library_entry_id: Mapped[int | None] = mapped_column(Integer, ForeignKey("user_library.id", ondelete="SET NULL"), nullable=True)
    status: Mapped[str] = mapped_column(String, nullable=False, default="pending", index=True)
    proposed_action: Mapped[str] = mapped_column(String, nullable=False, default="needs_review")
    # SGDB grid URL fetched by raw_title for create_new/needs_review candidates
    # (no library_entry to auto-fetch art for yet) — background job populates
    # this after import finishes so the review list isn't all blank thumbnails.
    thumbnail_url: Mapped[str | None] = mapped_column(String, nullable=True)
    created_at: Mapped[datetime.datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.datetime.now(datetime.UTC))
    reviewed_at: Mapped[datetime.datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    platform: Mapped["Platform | None"] = relationship("Platform")
    library_entry: Mapped["UserLibraryEntry | None"] = relationship("UserLibraryEntry")
    rows: Mapped[list["ImportRow"]] = relationship("ImportRow", back_populates="candidate", cascade="save-update, merge")

    __table_args__ = {"sqlite_autoincrement": True}


class ImportRow(Base):
    """One raw spreadsheet row attached to an ImportCandidate.

    Multiple rows can belong to the same candidate when they resolve to the
    same game+platform (e.g. three completions of Super Mario World on SNES).
    Each row becomes one Completion on confirm.
    """

    __tablename__ = "import_rows"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    candidate_id: Mapped[int] = mapped_column(Integer, ForeignKey("import_candidates.id", ondelete="CASCADE"), nullable=False)
    raw_title: Mapped[str] = mapped_column(String, nullable=False)
    raw_platform: Mapped[str] = mapped_column(String, nullable=False)
    raw_date: Mapped[str | None] = mapped_column(String, nullable=True)
    raw_playthroughs: Mapped[str | None] = mapped_column(String, nullable=True)
    raw_notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    raw_collection: Mapped[str | None] = mapped_column(String, nullable=True)
    source_tab: Mapped[str | None] = mapped_column(String, nullable=True)
    row_number: Mapped[int | None] = mapped_column(Integer, nullable=True)  # spreadsheet # column
    # Normalized at parse time
    completed_at: Mapped[datetime.date | None] = mapped_column(Date, nullable=True)
    # 'day' | 'month' | 'year' — what precision raw_date actually specified.
    # NULL for rows written before this column existed; backfilled from
    # raw_date by rematch_pending_candidates-adjacent tooling.
    completed_at_precision: Mapped[str | None] = mapped_column(String, nullable=True)
    playthroughs: Mapped[str | None] = mapped_column(String, nullable=True)
    # Completion this row created when its candidate was confirmed — lets
    # Reopen delete exactly what confirm made. Plain int (no FK DDL; SQLite
    # ALTER can't add enforced constraints and doesn't enforce them anyway).
    # NULL for rows confirmed before this column existed; Reopen falls back
    # to matching entry + date + sort_order for those.
    created_completion_id: Mapped[int | None] = mapped_column(Integer, nullable=True)

    candidate: Mapped["ImportCandidate"] = relationship("ImportCandidate", back_populates="rows")

    __table_args__ = {"sqlite_autoincrement": True}


class PsnReviewCandidate(Base):
    """One PSN game the sync could not place on its own.

    PSN sync adds every game whose platform Sony settles straight to the
    library, the way Steam sync does. Two questions are left that Sony's data
    genuinely cannot answer, and they land here as rows to resolve — the same
    shape ImportCandidate gives the spreadsheet queue.

    This replaces the review state that used to live inside the crawl's JSON
    snapshot. That file was a proof of concept: it existed because the original
    PSN PR promised zero library writes and so needed somewhere outside the DB
    to stage a crawl. Once sync became one click (#157) that promise was gone,
    but the file stayed in the read path — which let it drift from the library
    it described (surviving a DB restore still holding decisions about entries
    that no longer existed).

    kind values:
      cross_play   – trophy set spans several platforms; which do you own?
      played_only  – activity with no purchase or trophy behind it (a disc, a
                     demo, someone else's account on your console)

    status values:
      pending / confirmed / dismissed — a decided row simply stops being
      pending, so decisions persist across a re-sync with no extra machinery.
    """

    __tablename__ = "psn_review_candidates"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    user_id: Mapped[int] = mapped_column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    # titleId | npCommunicationId | productId — stable across re-crawls, which
    # is what lets a re-sync update a row instead of duplicating it.
    external_id: Mapped[str] = mapped_column(String, nullable=False, index=True)
    title: Mapped[str] = mapped_column(String, nullable=False)
    kind: Mapped[str] = mapped_column(String, nullable=False, default="cross_play", index=True)
    status: Mapped[str] = mapped_column(String, nullable=False, default="pending", index=True)
    # Platforms the user picked on confirm. [] is a real answer ("own it on
    # nothing") and is why this is nullable-JSON rather than a delimited string.
    # A played-only row stores its decision here instead, a dict (see
    # psn._record_decision) -- hence the wider type; the column is JSON either way.
    chosen_platforms: Mapped[list | dict | None] = mapped_column(JSON, nullable=True)
    # SGDB art fetched by title — these rows have no library entry to borrow it
    # from, exactly like ImportCandidate.thumbnail_url. Three types because the
    # two views want different shapes: the list shows a horizontal grid, the
    # card shows a hero with the logo overlaid, same as every other review card.
    thumbnail_url: Mapped[str | None] = mapped_column(String, nullable=True)
    hero_url: Mapped[str | None] = mapped_column(String, nullable=True)
    logo_url: Mapped[str | None] = mapped_column(String, nullable=True)
    # The merged crawl item. Display fields (candidate platforms, trophy
    # progress, play history) are derived from this at render time rather than
    # flattened into columns, the same way GameRelease.raw_data works.
    raw_data: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    # ── IGDB title proposal (#180) ─────────────────────────────────────────
    # A trophy-only entry is named after its trophy SET, and those names are
    # often wrong: localized (閃乱カグラ SHINOVI VERSUS), abbreviated (GTA IV),
    # or missing the franchise prefix (Modern Warfare 2). The proposal lives
    # HERE rather than being applied to the Game, so rejecting it is lossless —
    # the raw trophy name and its full original platform options survive
    # underneath with nothing to undo.
    #
    # proposed_platforms is IGDB's platform list intersected with Sony
    # hardware, and is also the CORRECTION: Shinovi Versus' trophy set claims
    # PS3 + Vita, IGDB says Vita, and the phantom PS3 vanishing is the fix.
    # Accepting narrows the platform picker to this set; rejecting restores the
    # trophy set's own claim.
    #
    # proposal_status: None (never looked up) | "pending" | "accepted" |
    # "rejected". A rejected row keeps its proposal for the audit trail but
    # must never store proposed_igdb_id on the game — rejecting the name
    # rejects the whole match, since a lookup that got the name wrong has no
    # claim to be right about the platforms it returned.
    proposed_title: Mapped[str | None] = mapped_column(String, nullable=True)
    proposed_igdb_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    proposed_platforms: Mapped[list | None] = mapped_column(JSON, nullable=True)
    proposal_status: Mapped[str | None] = mapped_column(String, nullable=True)
    created_at: Mapped[datetime.datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.datetime.now(datetime.UTC))
    reviewed_at: Mapped[datetime.datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        UniqueConstraint("user_id", "external_id", name="uq_psn_review_user_external"),
        {"sqlite_autoincrement": True},
    )


class Completion(Base):
    __tablename__ = "completions"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    user_id: Mapped[int] = mapped_column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    library_entry_id: Mapped[int] = mapped_column(Integer, ForeignKey("user_library.id", ondelete="CASCADE"), nullable=False)
    completed_at: Mapped[datetime.date] = mapped_column(Date, nullable=False)
    # 'day' | 'month' | 'year' — what precision the source actually knew.
    # Manual/sync entries are always 'day'; historical import can be coarser
    # when the spreadsheet only had "June 2009" or "2009". completed_at
    # itself always holds a full date (1st of month / Jan 1) for sorting —
    # this column controls display formatting only.
    completed_at_precision: Mapped[str] = mapped_column(String, nullable=False, default="day")
    # stored as string to handle "1", "1+", "2", "3+" etc.
    playthroughs: Mapped[str | None] = mapped_column(String, nullable=True)
    notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Tiebreaker for same-date completions from historical import (spreadsheet row number).
    # NULL for completions added manually or via sync — sort those last within a date.
    sort_order: Mapped[int | None] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime.datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.datetime.now(datetime.UTC))

    user: Mapped["User"] = relationship("User")
    library_entry: Mapped["UserLibraryEntry"] = relationship("UserLibraryEntry", back_populates="completions")

    __table_args__ = {"sqlite_autoincrement": True}


def get_db() -> Iterator[Session]:
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def init_db():
    Base.metadata.create_all(bind=engine)
