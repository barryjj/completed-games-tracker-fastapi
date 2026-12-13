"""Account & settings routes: the settings page and its platform-management
section, the account redirect, platform edit/alias CRUD, and the credential
changes (display name, username, password, delete account).

Moved verbatim out of `pages.py` — no behaviour changes. Since then: the
Artwork section's routes (the local artwork cache, #142).
"""

import asyncio

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import RedirectResponse, Response
from sqlalchemy.orm import Session, joinedload

from . import artcache, models, users
from .models import get_db
from .pages_common import _base_ctx, _get_all_platforms, get_web_user, templates

router = APIRouter()


def _annotate_platforms_in_library(
    db: Session,
    user: "models.User",
    platforms: list["models.Platform"],
) -> tuple[list["models.Platform"], bool]:
    """Set .in_library on each Platform and return (platforms, has_any).

    .in_library is True when the user has at least one GameRelease linked to
    that platform via platform_id.  has_any is True when any platform matched.
    """
    used_ids: set[int] = {
        row[0]
        for row in db.query(models.GameRelease.platform_id)
        .join(models.UserLibraryEntry)
        .filter(
            models.UserLibraryEntry.user_id == user.id,
            models.GameRelease.platform_id.isnot(None),
        )
        .distinct()
        .all()
    }
    for p in platforms:
        p.in_library = p.id in used_ids
    return platforms, bool(used_ids)


@router.get("/settings")
def settings_page(
    request: Request,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_web_user),
):
    """Settings area with grouped left nav: Account (profile/security/appearance)
    + Configuration (platforms, integrations). Section switching is client-side
    via ?section=, same pattern the old account tabs used."""
    platforms = _get_all_platforms(db)
    platforms, has_library_platforms = _annotate_platforms_in_library(db, current_user, platforms)
    return templates.TemplateResponse(
        request=request,
        name="settings.html",
        context={
            "current_user": current_user,
            "platforms": platforms,
            "ctp_accents": models.CTP_ACCENTS,
            "has_library_platforms": has_library_platforms,
            "art_cache_mode": artcache.get_mode(),
            "art_cache_large_kb": artcache.LARGE_BYTES // 1024,
            **_base_ctx(db, current_user, request),
        },
    )


# ── Settings -> Artwork: the local artwork cache (#142) ──────────────────────
# Everything about the cache lives here -- the setting, its size, Clear and
# Retry. They're upkeep on a setting, not something you do to the library,
# so they stay off the Tools page.

_ART_CACHE_SAVED = {
    "all": "Artwork cache on: everything pages show is saved locally.",
    "large": "Artwork cache on, large files only.",
    "off": "Artwork cache off. Art loads from the web; saved files stay until cleared.",
}


def _art_cache_toast(request: Request, body: str, refresh: bool = False) -> Response:
    resp = templates.TemplateResponse(request=request, name="partials/_toast.html", context={"kind": "success", "body": body})
    if refresh:
        # The section's numbers re-read themselves on this event.
        resp.headers["HX-Trigger"] = "cgt-artcache-changed"
    return resp


@router.post("/settings/artwork-cache")
def set_artwork_cache_mode(
    request: Request,
    enabled: str | None = Form(None),
    scope: str = Form("all"),
    current_user: models.User = Depends(get_web_user),
):
    """The on/off switch and the Everything | Large files only choice. Off
    wins; the choice is greyed out while off, so it doesn't post then.
    Machine-wide, so it's a file beside the cache rather than a column on
    the user."""
    mode = "off" if not enabled else ("large" if scope == "large" else "all")
    artcache.set_mode(mode)
    return _art_cache_toast(request, _ART_CACHE_SAVED[mode])


@router.get("/settings/artwork-cache/stats")
async def artwork_cache_stats(request: Request, current_user: models.User = Depends(get_web_user)):
    """The section's numbers. Loaded after the page: one pass over ~50k files."""
    stats = await asyncio.to_thread(artcache.stats)
    stats["size"] = artcache.human_size(stats["bytes"])
    return templates.TemplateResponse(request=request, name="partials/_art_cache_stats.html", context={"s": stats})


@router.post("/settings/artwork-cache/clear")
async def artwork_cache_clear(request: Request, current_user: models.User = Depends(get_web_user)):
    removed = await asyncio.to_thread(artcache.clear)
    files = f"{removed:,} file" + ("" if removed == 1 else "s")
    return _art_cache_toast(request, f"Artwork cache cleared ({files}). Art reloads from the web as you browse.", refresh=True)


@router.post("/settings/artwork-cache/retry-failed")
async def artwork_cache_retry_failed(request: Request, current_user: models.User = Depends(get_web_user)):
    cleared = await asyncio.to_thread(artcache.retry_failed)
    if not cleared:
        return _art_cache_toast(request, "No failed images to retry.", refresh=True)
    images = f"{cleared:,} failed image" + ("" if cleared == 1 else "s")
    return _art_cache_toast(request, f"{images} will be tried again as pages show them.", refresh=True)


# Section names of the settings page — also the complete set of legal
# ?section= values for the /account -> /settings redirect below.
_SETTINGS_SECTIONS = {"profile", "security", "appearance", "platforms", "integrations", "artwork"}


@router.get("/account")
def account_page(request: Request, tab: str = ""):
    """Old account page — content moved to /settings. Tab names map 1:1 to
    settings sections, so deep links keep working. The redirect target is built
    from a value taken out of the known-sections set (not from the request), so
    request data never flows into the URL (CodeQL: untrusted URL redirection)."""
    section = next((s for s in _SETTINGS_SECTIONS if s == tab), None)
    target = f"/settings?section={section}" if section else "/settings"
    return RedirectResponse(target, status_code=302)


@router.get("/account/platforms/{platform_id}/cancel")
def cancel_platform_edit(
    request: Request,
    platform_id: int,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_web_user),
):
    """Return the compact row, discarding any unsaved edits."""
    platform = (
        db.query(models.Platform)
        .options(joinedload(models.Platform.aliases), joinedload(models.Platform.family))
        .filter(models.Platform.id == platform_id)
        .first()
    )
    if not platform:
        return Response(status_code=404)
    in_library = (
        db.query(models.GameRelease)
        .join(models.UserLibraryEntry)
        .filter(
            models.UserLibraryEntry.user_id == current_user.id,
            models.GameRelease.platform_id == platform.id,
        )
        .limit(1)
        .first()
        is not None
    )
    platform.in_library = in_library
    return templates.TemplateResponse(
        request=request,
        name="partials/platform_row.html",
        context={"platform": platform, "ctp_accents": models.CTP_ACCENTS},
    )


@router.get("/account/platforms/{platform_id}/edit")
def edit_platform_row(
    request: Request,
    platform_id: int,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_web_user),
):
    """Return the expanded editing row for a platform."""
    platform = (
        db.query(models.Platform)
        .options(joinedload(models.Platform.aliases), joinedload(models.Platform.family))
        .filter(models.Platform.id == platform_id)
        .first()
    )
    if not platform:
        return Response(status_code=404)
    return templates.TemplateResponse(
        request=request,
        name="partials/platform_row_edit.html",
        context={"platform": platform, "ctp_accents": models.CTP_ACCENTS},
    )


@router.post("/account/platforms/{platform_id}")
def update_platform(
    request: Request,
    platform_id: int,
    display_name: str = Form(""),
    color: str = Form(""),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_web_user),
):
    """Update a platform's display_name and/or color. Returns the updated row partial."""
    platform = (
        db.query(models.Platform)
        .options(joinedload(models.Platform.aliases), joinedload(models.Platform.family))
        .filter(models.Platform.id == platform_id)
        .first()
    )
    if not platform:
        return Response(status_code=404)
    display_name = display_name.strip()
    color = color.strip()
    platform.display_name = display_name if display_name else None
    if color in models.CTP_ACCENTS:
        platform.color = color
    elif color == "":
        platform.color = None
    db.commit()
    db.refresh(platform)
    in_library = (
        db.query(models.GameRelease)
        .join(models.UserLibraryEntry)
        .filter(
            models.UserLibraryEntry.user_id == current_user.id,
            models.GameRelease.platform_id == platform.id,
        )
        .limit(1)
        .first()
        is not None
    )
    platform.in_library = in_library
    return templates.TemplateResponse(
        request=request,
        name="partials/platform_row.html",
        context={
            "platform": platform,
            "ctp_accents": models.CTP_ACCENTS,
        },
    )


@router.post("/account/platforms/{platform_id}/aliases")
def add_platform_alias(
    request: Request,
    platform_id: int,
    alias: str = Form(...),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_web_user),
):
    """Add an alias to a platform. Returns the updated aliases partial."""
    platform = db.query(models.Platform).options(joinedload(models.Platform.aliases)).filter(models.Platform.id == platform_id).first()
    if not platform:
        return Response(status_code=404)
    alias = alias.strip()
    if alias:
        db.add(models.PlatformAlias(platform_id=platform_id, alias=alias))
        db.commit()
        db.expire(platform)
        db.refresh(platform)
    return templates.TemplateResponse(
        request=request,
        name="partials/platform_aliases.html",
        context={"platform": platform},
    )


@router.delete("/account/platforms/aliases/{alias_id}")
def delete_platform_alias(
    request: Request,
    alias_id: int,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_web_user),
):
    """Delete a platform alias. Returns the updated aliases partial."""
    alias = db.query(models.PlatformAlias).filter(models.PlatformAlias.id == alias_id).first()
    if not alias:
        return Response(status_code=404)
    platform_id = alias.platform_id
    db.delete(alias)
    db.commit()
    platform = db.query(models.Platform).options(joinedload(models.Platform.aliases)).filter(models.Platform.id == platform_id).first()
    return templates.TemplateResponse(
        request=request,
        name="partials/platform_aliases.html",
        context={"platform": platform},
    )


@router.post("/account/display-name")
def update_display_name(
    request: Request,
    name: str = Form(...),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_web_user),
):
    users.update_display_name(db, current_user, name)
    return templates.TemplateResponse(
        request=request,
        name="partials/account_flash.html",
        context={"message": "Display name updated."},
    )


@router.post("/account/username")
def update_username(
    request: Request,
    new_username: str = Form(...),
    current_password: str = Form(...),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_web_user),
):
    result = users.update_username(db, current_user, new_username, current_password)
    if result == "incorrect_password":
        return templates.TemplateResponse(
            request=request,
            name="partials/account_flash.html",
            context={"error": "Current password is incorrect."},
            status_code=422,
        )
    if result == "username_taken":
        return templates.TemplateResponse(
            request=request,
            name="partials/account_flash.html",
            context={"error": "That username is already taken."},
            status_code=422,
        )
    return templates.TemplateResponse(
        request=request,
        name="partials/account_flash.html",
        context={"message": "Username updated."},
    )


@router.post("/account/password")
def update_password(
    request: Request,
    current_password: str = Form(...),
    new_password: str = Form(...),
    new_password_confirm: str = Form(...),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_web_user),
):
    if new_password != new_password_confirm:
        return templates.TemplateResponse(
            request=request,
            name="partials/account_flash.html",
            context={"error": "New passwords do not match."},
            status_code=422,
        )
    result = users.update_password(db, current_user, current_password, new_password)
    if result == "incorrect_password":
        return templates.TemplateResponse(
            request=request,
            name="partials/account_flash.html",
            context={"error": "Current password is incorrect."},
            status_code=422,
        )
    return templates.TemplateResponse(
        request=request,
        name="partials/account_flash.html",
        context={"message": "Password updated."},
    )


@router.post("/account/delete")
def delete_account(
    request: Request,
    confirm_username: str = Form(...),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_web_user),
):
    if confirm_username.strip() != current_user.username:
        return templates.TemplateResponse(
            request=request,
            name="partials/account_flash.html",
            context={"error": "Username did not match. Account not deleted.", "target": "flash-delete"},
            status_code=422,
        )
    db.delete(current_user)
    db.commit()
    response = RedirectResponse("/login", status_code=302)
    response.delete_cookie("session")
    return response
