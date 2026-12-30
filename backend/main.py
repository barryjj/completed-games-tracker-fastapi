import asyncio
import logging
import os
import time
from contextlib import asynccontextmanager

from alembic.config import Config
from fastapi import Depends, FastAPI, HTTPException
from fastapi.responses import FileResponse, RedirectResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from sqlalchemy.orm import Session
from starlette.requests import Request

from alembic import command

from . import artcache, models, users, worker_state
from .models import SessionLocal, get_db

_worker_logger = logging.getLogger("steam.enrichment")
_verify_logger = logging.getLogger("steam.artwork_verification")
_timing_logger = logging.getLogger("cgt.timing")


async def _timed_batch(label: str, fn, db) -> int:
    """Run one worker batch in a thread and log how long it held the process.
    The workers share the interpreter (and the GIL) with page requests; when
    a page is slow, these lines beside the SLOW line say whether a batch was
    running at the time."""
    started = time.perf_counter()
    result = await asyncio.to_thread(fn, db)
    took_ms = (time.perf_counter() - started) * 1000
    if took_ms >= 500:
        _timing_logger.warning("WORKER %s batch took %.0f ms", label, took_ms)
    return result


async def _enrichment_worker():
    """
    Ambient background task: quietly enriches Steam appdetails metadata for any
    entries that haven't been processed yet. Runs for the lifetime of the server.
    - Processes 5 entries per cycle at 0.3s each (~1.5s of work per cycle)
    - Sleeps 2s between cycles when there's a backlog, 5min when caught up
    - Pauses automatically while a library sync is running
    - Naturally resumable: metadata_fetched_at tracks what's done
    """
    await asyncio.sleep(15)  # let the app finish starting up first
    while True:
        try:
            if worker_state.is_paused():
                await asyncio.sleep(1)
                continue
            db = SessionLocal()
            try:
                from . import steam

                pending = await _timed_batch("enrichment", steam.enrich_next_batch, db)
                if pending == 0:
                    # NULL queue drained — re-queue a batch of stale entries
                    # (metadata older than _METADATA_STALE_DAYS) so the worker
                    # keeps cycling through the library on a rolling basis.
                    requeued = await _timed_batch("enrichment requeue", steam.requeue_stale_metadata, db)
                    if requeued == 0:
                        await asyncio.sleep(300)  # nothing stale yet, check again in 5 min
                    # if entries were re-queued, loop immediately so the next
                    # enrich_next_batch call picks them up without delay
                else:
                    _worker_logger.debug("Enrichment: %d entries remaining", pending)
                    await asyncio.sleep(2)
            finally:
                db.close()
        except Exception as e:
            _worker_logger.warning("Enrichment worker error: %s", e)
            await asyncio.sleep(30)


async def _base_game_worker():
    """
    Ambient background task: finds the base game of DLC the store no longer
    describes, from Steam's app records (steam.link_dlc_parents).
    - Processes 5 entries per cycle, a couple of seconds each
    - Sleeps 5min when caught up, or when the lookup service is unreachable
    - Naturally resumable: raw_data["app_info"] marks what's been asked
    """
    await asyncio.sleep(45)  # after the other two have started
    while True:
        try:
            if worker_state.is_paused():
                await asyncio.sleep(1)
                continue
            db = SessionLocal()
            try:
                from . import steam

                pending = await _timed_batch("base games", steam.link_dlc_parents, db)
            finally:
                db.close()
            await asyncio.sleep(2 if pending else 300)
        except Exception as e:
            _worker_logger.warning("Base game lookup failed, trying again in 5 minutes: %s", e)
            await asyncio.sleep(300)


async def _artwork_verification_worker():
    """
    Ambient background task: HEAD-checks GameArtwork URLs and stamps is_valid.
    - Processes up to 50 URLs per cycle at 0.5s each (~25s of work per cycle)
    - Sleeps 10min when caught up (URLs rarely change after initial import)
    - Sleeps 5s between cycles when there's a backlog
    - Naturally resumable: verified_at tracks what's done
    """
    await asyncio.sleep(30)  # let enrichment worker start first
    while True:
        try:
            if worker_state.is_paused():
                await asyncio.sleep(1)
                continue
            db = SessionLocal()
            try:
                from . import steam

                pending = await _timed_batch("artwork verification", steam.verify_artwork_batch, db)
                if pending == 0:
                    await asyncio.sleep(600)  # fully caught up, check again in 10 min
                else:
                    _verify_logger.debug("Artwork verification: %d URLs remaining", pending)
                    await asyncio.sleep(5)
            finally:
                db.close()
        except Exception as e:
            _verify_logger.warning("Artwork verification worker error: %s", e)
            await asyncio.sleep(30)


security = HTTPBearer()

TEMPLATES_DIR = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", "frontend", "templates"))
STATIC_DIR = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", "frontend", "static"))
templates = Jinja2Templates(directory=TEMPLATES_DIR)


def _compute_static_version() -> str:
    """Newest mtime under static/ — the cache-bust query string on <link> and
    <script> tags, so browsers fetch the freshest CSS and JS without a manual
    version bump.

    Computed PER RENDER, not once at import. `uvicorn --reload` watches .py
    only, so a CSS- or JS-only edit produced no restart, no new version, and a
    browser that correctly kept serving the old file — which cost this project
    three separate bug hunts (stale app.js, a stale review queue, and an
    unstyled toast) for changes that had already shipped. Six files and ~0.07 ms
    per call; there was never a reason to cache it.
    """
    try:
        latest = max(os.path.getmtime(os.path.join(root, f)) for root, _, files in os.walk(STATIC_DIR) for f in files)
        return str(int(latest))
    except (ValueError, OSError):
        return "dev"


# Kept as a module attribute for callers that want a snapshot; templates use the
# callable below so they always see the current one.
STATIC_VERSION = _compute_static_version()


@asynccontextmanager
async def lifespan(app: FastAPI):
    if not os.environ.get("TESTING"):
        try:
            models.engine.dispose()
            base_dir = os.path.normpath(os.path.join(os.path.dirname(__file__), ".."))
            alembic_cfg = Config()
            alembic_cfg.set_main_option("script_location", os.path.join(base_dir, "alembic"))
            alembic_cfg.set_main_option("sqlalchemy.url", models.DB_URL)
            command.upgrade(alembic_cfg, "head")
        except Exception as e:
            logging.getLogger(__name__).warning("Alembic migration failed: %s", e)
        asyncio.create_task(_enrichment_worker())
        asyncio.create_task(_artwork_verification_worker())
        asyncio.create_task(_base_game_worker())
    yield


app = FastAPI(lifespan=lifespan)
app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")


@app.get("/artwork/{name}")
def artwork_file(name: str):
    """A cached artwork file (#142). The name is a hash of the remote URL, and
    replaced art gets a new URL and so a new name -- a file never changes
    under its name, so browsers may keep it forever."""
    found = artcache.path_for(name)
    if found is None:
        raise HTTPException(status_code=404)
    path, media_type = found
    return FileResponse(path, media_type=media_type, headers={"Cache-Control": "public, max-age=31536000, immutable"})


# Redirect unauthenticated web visitors to login
class RequiresLoginException(Exception):
    pass


@app.exception_handler(RequiresLoginException)
async def requires_login_handler(request: Request, exc: RequiresLoginException):
    return RedirectResponse("/login", status_code=302)


@app.middleware("http")
async def _no_store_html(request, call_next):
    """Never let a browser cache an HTML response.

    The asset version lives in the PAGE (<link ...?v=...>), so a cached page
    pins a stale stylesheet no matter how current the file on disk is — the
    WebView never even asks for the new one. That is the mechanism behind every
    "your fix didn't work" in this project so far, and per-route headers didn't
    catch it: exactly one of nine pages had them.

    HTML only. /static stays hard-cacheable, which is the whole point of
    versioning it — a changed file gets a new URL.
    """
    started = time.perf_counter()
    response = await call_next(request)
    # A page that took over a second is worth a line: the review queue showed
    # 12-15s pages that measured 0.2s in isolation, and the question was what
    # else the process was doing at the time. Slow ones only, so the log is
    # readable; the worker lines below say what was running.
    took_ms = (time.perf_counter() - started) * 1000
    if took_ms >= 1000:
        _timing_logger.warning("SLOW %s %s took %.0f ms", request.method, request.url.path, took_ms)
    if response.headers.get("content-type", "").startswith("text/html"):
        response.headers.setdefault("Cache-Control", "no-store")
        # Rendering one of the review pages IS looking at what needs attention;
        # stamp it so the nav badge clears until something new arrives. Here
        # rather than in four route bodies, and only on a real page render --
        # a redirect to /login is not a look.
        if request.method == "GET" and response.status_code == 200:
            from .pages_common import TOOLS_LOOKED_PATHS, stamp_tools_seen

            if request.url.path in TOOLS_LOOKED_PATHS:
                stamp_tools_seen(response)
    return response


# Import and register the pages router after app is created to avoid circular imports
from . import (  # noqa: E402
    integrations,
    pages,
    pages_account,
    pages_collections,
    pages_completions,
    pages_hidden,
    pages_import,
    pages_library,
    pages_match_review,
)

# Share the static cache-bust version across every Jinja2Templates instance so
# {{ static_version }} works in base.html no matter which router rendered the page.
# The page modules all share pages_common's instance, so `pages.templates` covers
# pages_match_review too.
for _t in (templates, pages.templates, integrations.templates):
    # A callable, so every render re-stats static/ rather than baking in the
    # value from process start. base.html calls it: {{ static_version() }}.
    _t.env.globals["static_version"] = _compute_static_version
app.include_router(pages.router)
app.include_router(pages_match_review.router)
app.include_router(pages_import.router)
app.include_router(pages_hidden.router)
app.include_router(pages_completions.router)
app.include_router(pages_account.router)
app.include_router(pages_library.router)
app.include_router(pages_collections.router)
app.include_router(integrations.router)


@app.get("/health")
def health():
    return {"status": "ok"}


def get_current_user(credentials: HTTPAuthorizationCredentials = Depends(security), db: Session = Depends(get_db)) -> models.User:
    token = credentials.credentials
    user = users.get_user_by_token(db, token)
    if not user:
        raise HTTPException(status_code=401, detail="Invalid authentication credentials")
    return user


@app.post("/signup", response_model=users.UserResponse)
def signup(auth: users.AuthRequest, db: Session = Depends(get_db)) -> users.UserResponse:
    existing = db.query(models.User).filter(models.User.username == auth.username).first()
    if existing:
        raise HTTPException(status_code=400, detail="username already exists")
    u = users.signup_user(db, auth.username, auth.password)
    return users.UserResponse.model_validate(u, from_attributes=True)


@app.post("/signin", response_model=users.AuthResponse)
def signin(auth: users.AuthRequest, db: Session = Depends(get_db)) -> users.AuthResponse:
    u = users.authenticate(db, auth.username, auth.password)
    if not u:
        raise HTTPException(status_code=401, detail="invalid username or password")
    return users.AuthResponse(token=u.api_token)


@app.get("/me", response_model=users.UserResponse)
def me(current_user: models.User = Depends(get_current_user)):
    return users.UserResponse.model_validate(current_user, from_attributes=True)


@app.get("/users/{id}", response_model=users.UserResponse)
def get_user(id: int, db: Session = Depends(get_db)) -> users.UserResponse:
    u = users.get_user(db, id)
    return users.UserResponse.model_validate(u, from_attributes=True)
