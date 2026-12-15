"""Model catalog: the models the apps offer (Auto / Manual picker), managed by admins.

- GET  /models                          public list for the pickers (active models: name, display name, caption)
- GET/PUT /models/default               the signed-in user's default model ('auto' or an offered model),
                                        shared by web Settings and the desktop app
- GET  /admins/models                   every catalog row, with the provider model id
- GET  /admins/models/providers         provider dropdown (and whether the backend has a key for each)
- GET  /admins/models/provider-models   the provider's own model list (suggestions + the accuracy check)
- POST /admins/models, PATCH/DELETE /admins/models/{id}

A saved provider model id is checked against the provider's own model list (with the backend's key; keys never
leave the server). Not listed = saved anyway with a warning (owner decision). Changes reach routing at once on
this instance and within a minute on the others (registry refresh loop).
"""
import asyncio
import logging
import re
import time
import uuid
from typing import Any, Dict, List, Optional, Tuple

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.deps import get_current_user, require_admin_user
from app.core.rate_limiter import rate_limit
from app.db.database import get_db
from app.db.models import ModelCatalogEntry, User

router = APIRouter()
logger = logging.getLogger("roundmate.model_catalog")

PROVIDERS: Dict[str, str] = {
    "google": "Google Gemini",
    "openai": "OpenAI",
    "anthropic": "Anthropic",
    "groq": "Groq",
}
_ALIAS_RE = re.compile(r"^[a-z0-9][a-z0-9._/-]{0,99}$")
_REAL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,99}$")
PROVIDER_LIST_TTL_S = 600.0
PROVIDER_LIST_TIMEOUT_S = 25.0   # a cold first call (SDK import + client + TLS) took ~6.5 s for Google
_provider_cache: Dict[str, Tuple[float, List[str]]] = {}


# ── schemas ──────────────────────────────────────────────────────────────────────────────────────────────────

class CatalogIn(BaseModel):
    alias: str = Field(..., min_length=1, max_length=100)
    provider: str
    real_model_id: str = Field(..., min_length=1, max_length=100)
    display_name: str = Field(..., min_length=1, max_length=100)
    caption: str = Field("", max_length=200)
    in_auto: bool = True
    is_active: bool = True
    sort_order: Optional[int] = Field(None, ge=1, le=10000)   # position (1 = first); omitted = last


class CatalogPatch(BaseModel):
    alias: Optional[str] = Field(None, min_length=1, max_length=100)
    provider: Optional[str] = None
    real_model_id: Optional[str] = Field(None, min_length=1, max_length=100)
    display_name: Optional[str] = Field(None, min_length=1, max_length=100)
    caption: Optional[str] = Field(None, max_length=200)
    in_auto: Optional[bool] = None
    is_active: Optional[bool] = None
    sort_order: Optional[int] = Field(None, ge=1, le=10000)


def _row_out(r: ModelCatalogEntry) -> Dict[str, Any]:
    return {"id": str(r.id), "alias": r.alias, "provider": r.provider,
            "provider_label": PROVIDERS.get(r.provider, r.provider), "real_model_id": r.real_model_id,
            "display_name": r.display_name, "caption": r.caption or "", "in_auto": bool(r.in_auto),
            "is_active": bool(r.is_active), "sort_order": int(r.sort_order or 0),
            "updated_at": r.updated_at.isoformat() if r.updated_at else None}


def _clean(data: Dict[str, Any]) -> Dict[str, Any]:
    """Validate and normalise the fields present in `data`. Raises 422 with a readable message."""
    out = dict(data)
    if "alias" in out and out["alias"] is not None:
        alias = out["alias"].strip().lower()
        if alias == "auto" or not _ALIAS_RE.match(alias):
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY,
                                "Model name: lowercase letters, digits and . _ / - only (and not \"auto\").")
        out["alias"] = alias
    if "provider" in out and out["provider"] is not None:
        if out["provider"] not in PROVIDERS:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "Unknown provider.")
    if "real_model_id" in out and out["real_model_id"] is not None:
        real = out["real_model_id"].strip()
        if not _REAL_RE.match(real):
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY,
                                "Provider model ID: letters, digits and . _ : / - only.")
        out["real_model_id"] = real
    for key in ("display_name", "caption"):
        if key in out and out[key] is not None:
            out[key] = " ".join(out[key].split())
    if out.get("display_name") == "":
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "Display name is required.")
    return out


# ── provider model lists ─────────────────────────────────────────────────────────────────────────────────────

def _configured(provider: str) -> bool:
    from app.services import ai_service
    return ai_service._provider_configured(provider)


async def _fetch_provider_models(provider: str) -> List[str]:
    """The provider's own model ids, with the backend's key. Raises when the provider can't be asked."""
    from app.services import ai_service
    ids: List[str] = []
    if provider in ("openai", "groq"):
        client = {"openai": ai_service.get_openai_client, "groq": ai_service.get_groq_client}[provider]()
        if client is None:
            raise RuntimeError("no client")
        async for m in client.models.list():
            ids.append(str(m.id))
    elif provider == "anthropic":
        client = ai_service.get_anthropic_client()
        if client is None:
            raise RuntimeError("no client")
        async for m in client.models.list(limit=1000):
            ids.append(str(m.id))
    elif provider == "google":
        client = ai_service.get_gemini_client()
        if client is None:
            raise RuntimeError("no client")
        pager = await client.aio.models.list(config={"page_size": 1000})   # one page, not many small ones
        async for m in pager:
            name = str(getattr(m, "name", "") or "")
            ids.append(name.split("/", 1)[1] if name.startswith("models/") else name)
    else:
        raise RuntimeError("unknown provider")
    return sorted({i for i in ids if i})


async def provider_models(provider: str) -> Optional[List[str]]:
    """Cached provider model list (10 min), or None when the provider can't be asked (no key, error, timeout)."""
    hit = _provider_cache.get(provider)
    if hit and time.monotonic() - hit[0] < PROVIDER_LIST_TTL_S:
        return hit[1]
    if not _configured(provider):
        return None
    ids: Optional[List[str]] = None
    for attempt in (1, 2):   # one retry: a cold first call or a blip shouldn't block the admin
        try:
            ids = await asyncio.wait_for(_fetch_provider_models(provider), PROVIDER_LIST_TIMEOUT_S)
            break
        except Exception as exc:
            logger.warning("[ModelCatalog] provider model list unavailable provider=%s attempt=%d (%s)",
                           provider, attempt, type(exc).__name__)
    if ids is None:
        return None
    _provider_cache[provider] = (time.monotonic(), ids)
    return ids


async def check_model(provider: str, real_model_id: str) -> Dict[str, str]:
    """found | not_found | unavailable, with a message for the admin page."""
    ids = await provider_models(provider)
    label = PROVIDERS.get(provider, provider)
    if ids is None:
        return {"status": "unavailable",
                "message": f"Couldn't check {label}'s model list (no API key on the backend, or the request failed). "
                           f"Not saved: a model is only added once the provider confirms it. Try again shortly."}
    if real_model_id in ids:
        return {"status": "found", "message": f"{label} lists {real_model_id}."}
    return {"status": "not_found",
            "message": f"{label} does not list \"{real_model_id}\". Not saved: use the exact model ID from "
                       f"{label}'s model list."}


async def require_verified(provider: str, real_model_id: str) -> Dict[str, str]:
    """Strict: a model is saved only if its provider lists the ID. Raises (nothing saved) otherwise."""
    check = await check_model(provider, real_model_id)
    if check["status"] == "not_found":
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, check["message"])
    if check["status"] != "found":
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, check["message"])
    return check


async def _renumber(db: AsyncSession, moved: Optional[ModelCatalogEntry] = None,
                    position: Optional[int] = None) -> None:
    """Keep the order as 1, 2, 3, … with no gaps. ``moved`` goes to ``position`` (1-based; past the end = last)."""
    rows = list((await db.execute(
        select(ModelCatalogEntry).order_by(ModelCatalogEntry.sort_order, ModelCatalogEntry.display_name)
    )).scalars())
    if moved is not None:
        rows = [r for r in rows if r.id != moved.id]
        index = len(rows) if position is None else max(0, min(position - 1, len(rows)))
        rows.insert(index, moved)
    for i, r in enumerate(rows, start=1):
        if r.sort_order != i:
            r.sort_order = i


async def _resync(db: AsyncSession) -> None:
    from app.core.model_registry import model_registry
    try:
        await model_registry.sync_with_db(db)
    except Exception as exc:
        logger.warning("[ModelCatalog] registry resync after edit failed (%s)", type(exc).__name__)


# ── public ───────────────────────────────────────────────────────────────────────────────────────────────────

@router.get("/models", dependencies=[Depends(rate_limit(max_requests=120, window_seconds=60, key_prefix="models"))])
async def list_models(db: AsyncSession = Depends(get_db)):
    """Active models for the Manual picker, in display order. No provider model ids or keys."""
    rows = (await db.execute(
        select(ModelCatalogEntry).where(ModelCatalogEntry.is_active.is_(True))
        .order_by(ModelCatalogEntry.sort_order, ModelCatalogEntry.display_name)
    )).scalars().all()
    return {"models": [{"value": r.alias, "label": r.display_name, "caption": r.caption or "",
                        "provider": r.provider, "provider_label": PROVIDERS.get(r.provider, r.provider)}
                       for r in rows]}


class DefaultModelIn(BaseModel):
    model: str = Field(..., min_length=1, max_length=100)


async def _offered(db: AsyncSession, value: Optional[str]) -> bool:
    if not value:
        return False
    if value == "auto":
        return True
    row = (await db.execute(select(ModelCatalogEntry.id).where(
        ModelCatalogEntry.alias == value, ModelCatalogEntry.is_active.is_(True)))).first()
    return row is not None


@router.get("/models/default")
async def get_default_model(user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    """The account's default model, or null when none is set or it is no longer offered (clients then use Auto)."""
    value = user.default_model
    return {"model": value if await _offered(db, value) else None}


@router.put("/models/default")
async def set_default_model(body: DefaultModelIn, user: User = Depends(get_current_user),
                            db: AsyncSession = Depends(get_db)):
    value = body.model.strip()
    if not await _offered(db, value):
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                            detail="That model is not offered. Pick Auto or a model from the list.")
    user.default_model = value
    await db.commit()
    logger.info("[Models] default model set user_id=%s model=%s", user.id, value)
    return {"model": value}


# ── admin ────────────────────────────────────────────────────────────────────────────────────────────────────

@router.get("/admins/models")
async def admin_list_models(admin: User = Depends(require_admin_user), db: AsyncSession = Depends(get_db)):
    rows = (await db.execute(
        select(ModelCatalogEntry).order_by(ModelCatalogEntry.sort_order, ModelCatalogEntry.display_name)
    )).scalars().all()
    return {"models": [_row_out(r) for r in rows]}


@router.get("/admins/models/providers")
async def admin_providers(admin: User = Depends(require_admin_user)):
    return {"providers": [{"id": p, "label": label, "configured": _configured(p)} for p, label in PROVIDERS.items()]}


@router.get("/admins/models/provider-models")
async def admin_provider_models(provider: str = Query(...), admin: User = Depends(require_admin_user)):
    if provider not in PROVIDERS:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "Unknown provider.")
    ids = await provider_models(provider)
    return {"provider": provider, "available": ids is not None, "models": ids or []}


@router.post("/admins/models", status_code=status.HTTP_201_CREATED)
async def admin_create_model(body: CatalogIn, admin: User = Depends(require_admin_user),
                             db: AsyncSession = Depends(get_db)):
    data = _clean(body.model_dump())
    exists = (await db.execute(select(ModelCatalogEntry).where(ModelCatalogEntry.alias == data["alias"]))).scalar()
    if exists is not None:
        raise HTTPException(status.HTTP_409_CONFLICT, "A model with this name already exists.")
    check = await require_verified(data["provider"], data["real_model_id"])
    position = data.pop("sort_order", None)
    row = ModelCatalogEntry(**data, sort_order=10_000)
    db.add(row)
    await db.flush()
    await _renumber(db, row, position)
    await db.commit()
    await db.refresh(row)
    await _resync(db)
    logger.info("[Admin] model catalog add admin_id=%s alias=%s provider=%s check=%s",
                admin.id, row.alias, row.provider, check["status"])
    return {"model": _row_out(row), "provider_check": check}


async def _get_row(db: AsyncSession, model_id: str) -> ModelCatalogEntry:
    try:
        key = uuid.UUID(model_id)
    except ValueError:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Model not found.")
    row = await db.get(ModelCatalogEntry, key)
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Model not found.")
    return row


@router.patch("/admins/models/{model_id}")
async def admin_update_model(model_id: str, body: CatalogPatch, admin: User = Depends(require_admin_user),
                             db: AsyncSession = Depends(get_db)):
    row = await _get_row(db, model_id)
    data = _clean({k: v for k, v in body.model_dump(exclude_unset=True).items() if v is not None})
    if "alias" in data and data["alias"] != row.alias:
        clash = (await db.execute(select(ModelCatalogEntry).where(ModelCatalogEntry.alias == data["alias"]))).scalar()
        if clash is not None:
            raise HTTPException(status.HTTP_409_CONFLICT, "A model with this name already exists.")
    new_provider = data.get("provider", row.provider)
    new_real = data.get("real_model_id", row.real_model_id)
    check = None
    if (new_provider, new_real) != (row.provider, row.real_model_id):
        check = await require_verified(new_provider, new_real)
    position = data.pop("sort_order", None)
    for k, v in data.items():
        setattr(row, k, v)
    if position is not None:
        await _renumber(db, row, position)
    await db.commit()
    await db.refresh(row)
    await _resync(db)
    logger.info("[Admin] model catalog edit admin_id=%s alias=%s fields=%s", admin.id, row.alias,
                ",".join(sorted([*data, *(["sort_order"] if position is not None else [])])))
    return {"model": _row_out(row), "provider_check": check}


@router.delete("/admins/models/{model_id}", status_code=status.HTTP_204_NO_CONTENT)
async def admin_delete_model(model_id: str, admin: User = Depends(require_admin_user),
                             db: AsyncSession = Depends(get_db)):
    row = await _get_row(db, model_id)
    alias = row.alias
    await db.delete(row)
    await db.flush()
    await _renumber(db)
    await db.commit()
    await _resync(db)
    logger.info("[Admin] model catalog delete admin_id=%s alias=%s", admin.id, alias)
    return Response(status_code=status.HTTP_204_NO_CONTENT)
