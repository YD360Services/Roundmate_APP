"""Admin model catalog: Auto / Manual picker list, admin CRUD, the provider-list accuracy check, and routing
(alias -> provider model id, declared provider, Auto pool, cautious quality for unmeasured models).

API tests use an isolated in-memory SQLite (like test_admin_auth.py) and never touch a real provider."""
import asyncio
import uuid
from types import SimpleNamespace

import httpx
from fastapi import FastAPI
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.api import model_catalog as mc
from app.core.model_registry import ModelRegistry
from app.db.database import Base, get_db
from app.db.models import AdminEmail, ModelCatalogEntry, User

ADMIN_TOKEN = "55555555-aaaa-4bbb-8ccc-000000000005"
USER_TOKEN = "66666666-aaaa-4bbb-8ccc-000000000006"


async def _make_client():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    Session = async_sessionmaker(engine, expire_on_commit=False)
    async with Session() as s:
        s.add(User(id=uuid.uuid4(), email="admin@example.com", password_hash="x", active_session_token=ADMIN_TOKEN))
        s.add(User(id=uuid.uuid4(), email="user@example.com", password_hash="x", active_session_token=USER_TOKEN))
        s.add(AdminEmail(email="admin@example.com"))
        s.add(ModelCatalogEntry(alias="claude-fable-5.2", provider="anthropic", real_model_id="claude-sonnet-5-5",
                                display_name="Claude Fable 5.2", caption="Best for STAR answers", sort_order=20))
        s.add(ModelCatalogEntry(alias="gemini-4-carbon", provider="google", real_model_id="gemini-3.8-flash",
                                display_name="Gemini 4 Carbon", caption="Fast", sort_order=10))
        s.add(ModelCatalogEntry(alias="old-model", provider="openai", real_model_id="gpt-4o",
                                display_name="Old", is_active=False, sort_order=5))
        await s.commit()

    async def override_db():
        async with Session() as s:
            yield s

    app = FastAPI()
    app.include_router(mc.router, prefix="/api")
    app.dependency_overrides[get_db] = override_db
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test"), engine


def _run(fn, monkeypatch, listed=("claude-sonnet-5-5", "claude-opus-5-5")):
    async def fake_models(provider):
        return None if provider == "groq" else list(listed)
    resyncs = []

    async def fake_resync(db):
        resyncs.append(1)
    monkeypatch.setattr(mc, "provider_models", fake_models)
    monkeypatch.setattr(mc, "_resync", fake_resync)

    async def wrapper():
        client, engine = await _make_client()
        try:
            await fn(client, resyncs)
        finally:
            await client.aclose()
            await engine.dispose()
    asyncio.run(wrapper())


def _auth(token=ADMIN_TOKEN):
    return {"Authorization": f"Bearer {token}"}


def test_public_list_is_active_models_in_order_without_provider_ids(monkeypatch):
    async def t(c, _):
        r = await c.get("/api/models")
        assert r.status_code == 200, r.text
        models = r.json()["models"]
        assert [m["value"] for m in models] == ["gemini-4-carbon", "claude-fable-5.2"]     # inactive hidden
        assert models[1] == {"value": "claude-fable-5.2", "label": "Claude Fable 5.2",
                             "caption": "Best for STAR answers", "provider": "anthropic",
                             "provider_label": "Anthropic"}
    _run(t, monkeypatch)


def test_admin_endpoints_need_an_admin(monkeypatch):
    async def t(c, _):
        assert (await c.get("/api/admins/models")).status_code == 401
        assert (await c.get("/api/admins/models", headers=_auth(USER_TOKEN))).status_code == 403
        r = await c.post("/api/admins/models", headers=_auth(USER_TOKEN),
                         json={"alias": "x", "provider": "openai", "real_model_id": "gpt-4o", "display_name": "X"})
        assert r.status_code == 403
    _run(t, monkeypatch)


def test_create_checks_the_provider_list(monkeypatch):
    async def t(c, resyncs):
        r = await c.post("/api/admins/models", headers=_auth(), json={
            "alias": "Claude-Opus", "provider": "anthropic", "real_model_id": "claude-opus-5-5",
            "display_name": "  Claude   Opus ", "caption": "Deepest answers"})
        assert r.status_code == 201, r.text
        body = r.json()
        assert body["model"]["alias"] == "claude-opus" and body["model"]["display_name"] == "Claude Opus"
        assert body["provider_check"]["status"] == "found" and resyncs == [1]
        # Strict (owner decision): an ID the provider doesn't list is refused and nothing is saved.
        r = await c.post("/api/admins/models", headers=_auth(), json={
            "alias": "typo", "provider": "anthropic", "real_model_id": "claude-opus-55", "display_name": "Typo"})
        assert r.status_code == 422 and "Not saved" in r.json()["detail"]
        # Provider can't be asked: can't be verified, so it's refused too.
        r = await c.post("/api/admins/models", headers=_auth(), json={
            "alias": "llama-x", "provider": "groq", "real_model_id": "llama-x", "display_name": "Llama X"})
        assert r.status_code == 503 and "Not saved" in r.json()["detail"]
        names = [m["alias"] for m in (await c.get("/api/admins/models", headers=_auth())).json()["models"]]
        assert {"claude-opus", "old-model"} <= set(names)
        assert "typo" not in names and "llama-x" not in names and resyncs == [1]
    _run(t, monkeypatch)


def test_create_rejects_bad_input(monkeypatch):
    async def t(c, _):
        base = {"provider": "openai", "real_model_id": "gpt-4o", "display_name": "X"}
        for alias in ("auto", "has space", "-start"):
            r = await c.post("/api/admins/models", headers=_auth(), json={**base, "alias": alias})
            assert r.status_code == 422, alias
        r = await c.post("/api/admins/models", headers=_auth(), json={**base, "alias": "x", "provider": "mistral"})
        assert r.status_code == 422
        r = await c.post("/api/admins/models", headers=_auth(), json={**base, "alias": "x", "real_model_id": "a b"})
        assert r.status_code == 422
        r = await c.post("/api/admins/models", headers=_auth(), json={**base, "alias": "gemini-4-carbon"})
        assert r.status_code == 409
    _run(t, monkeypatch)


def test_update_and_delete(monkeypatch):
    async def t(c, resyncs):
        rows = (await c.get("/api/admins/models", headers=_auth())).json()["models"]
        fable = next(m for m in rows if m["alias"] == "claude-fable-5.2")
        r = await c.patch(f"/api/admins/models/{fable['id']}", headers=_auth(),
                          json={"caption": "New caption", "in_auto": False})
        assert r.status_code == 200 and r.json()["model"]["caption"] == "New caption"
        assert r.json()["model"]["in_auto"] is False and r.json()["provider_check"] is None   # id unchanged
        r = await c.patch(f"/api/admins/models/{fable['id']}", headers=_auth(),
                          json={"real_model_id": "nope", "caption": "should not stick"})
        assert r.status_code == 422                                   # refused: nothing changes
        rows = (await c.get("/api/admins/models", headers=_auth())).json()["models"]
        kept = next(m for m in rows if m["id"] == fable["id"])
        assert kept["real_model_id"] == fable["real_model_id"] and kept["caption"] == "New caption"
        r = await c.patch(f"/api/admins/models/{fable['id']}", headers=_auth(), json={"alias": "gemini-4-carbon"})
        assert r.status_code == 409
        assert (await c.delete(f"/api/admins/models/{fable['id']}", headers=_auth())).status_code == 204
        assert (await c.delete(f"/api/admins/models/{fable['id']}", headers=_auth())).status_code == 404
        assert (await c.patch("/api/admins/models/not-a-uuid", headers=_auth(), json={})).status_code == 404
        assert len(resyncs) == 2
    _run(t, monkeypatch)


def test_providers_and_provider_models(monkeypatch):
    async def t(c, _):
        r = await c.get("/api/admins/models/providers", headers=_auth())
        assert [p["id"] for p in r.json()["providers"]] == ["google", "openai", "anthropic", "groq"]
        r = await c.get("/api/admins/models/provider-models?provider=anthropic", headers=_auth())
        assert r.json() == {"provider": "anthropic", "available": True,
                            "models": ["claude-sonnet-5-5", "claude-opus-5-5"]}
        r = await c.get("/api/admins/models/provider-models?provider=groq", headers=_auth())
        assert r.json()["available"] is False
        # xAI (Grok) was removed: it is no longer a provider.
        assert (await c.get("/api/admins/models/provider-models?provider=xai", headers=_auth())).status_code == 422
        assert (await c.get("/api/admins/models/provider-models?provider=x", headers=_auth())).status_code == 422
    _run(t, monkeypatch)


# ── routing ──────────────────────────────────────────────────────────────────────────────────────────────────

def _row(alias, provider, real, in_auto=True, active=True):
    return SimpleNamespace(alias=alias, provider=provider, real_model_id=real, display_name=alias, caption="",
                           in_auto=in_auto, is_active=active, sort_order=10)


def test_catalog_maps_names_and_providers():
    reg = ModelRegistry()
    n = reg.apply_catalog([_row("my-o4", "openai", "o4-mini"), _row("off", "openai", "gpt-x", active=False),
                           _row("bad", "mistral", "m-1"), _row("quiet", "anthropic", "claude-opus-5-5", in_auto=False)])
    assert n == 2
    assert reg.get_model("my-o4").real_api_model == "o4-mini" and reg.catalog_provider("o4-mini") == "openai"
    assert reg.get_model("off") is None and reg.catalog_provider("m-1") is None
    assert reg.catalog_auto_models() == {"o4-mini"}


def test_new_catalog_model_resolves_routes_and_joins_auto(monkeypatch):
    from app.core import model_registry as mr
    from app.services import ai_service
    reg = ModelRegistry()
    reg.apply_catalog([_row("my-o4", "openai", "o4-mini")])
    monkeypatch.setattr(mr, "model_registry", reg)
    monkeypatch.setattr(ai_service.settings, "OPENAI_API_KEY", "test-key")
    assert ai_service.resolve_model_by_task("my-o4") == "o4-mini"
    assert ai_service.provider_of("o4-mini") == "openai"          # declared, not guessed from the name
    pool = ai_service.candidate_pool(None, "candidate interview", task="live_answer")
    assert "o4-mini" in pool
    picked = ai_service.candidate_pool("my-o4", "candidate interview", task="live_answer")
    assert "o4-mini" not in picked[1:] and picked[0] == "o4-mini"   # Manual pick: only Auto adds catalog models


def test_unmeasured_model_does_not_jump_ahead_of_measured_ones():
    from app.routing import RouteFeatures, route
    from app.routing.quality import QualityStore
    from app.routing.stats import MIN_SAMPLES, RouteStats
    st = RouteStats()
    for m in ("claude-sonnet-5-5", "brand-new-model"):
        for _ in range(MIN_SAMPLES):
            st.record_ttft(m, 500)
            st.record_outcome(m, True)
    qs = QualityStore()
    qs.set("live_answer", "claude-sonnet-5-5", 0.9, 30)
    f = RouteFeatures(task="live_answer", candidates=("brand-new-model", "claude-sonnet-5-5"))
    plan = route(f, lambda m: "openai" if m.startswith("brand") else "anthropic", lambda p, m: True, st, qs)
    assert plan.primary == "claude-sonnet-5-5"


def test_order_stays_one_two_three(monkeypatch):
    """Order is a position: 1, 2, 3, … with no gaps after adding, moving or deleting."""
    async def t(c, _):
        async def order():
            rows = (await c.get("/api/admins/models", headers=_auth())).json()["models"]
            return [(m["alias"], m["sort_order"]) for m in rows]

        # Seeded 10/20/5 come back as positions once anything changes; a new model goes last.
        r = await c.post("/api/admins/models", headers=_auth(), json={
            "alias": "new-one", "provider": "anthropic", "real_model_id": "claude-opus-5-5", "display_name": "New"})
        assert r.status_code == 201, r.text
        assert [n for _, n in await order()] == [1, 2, 3, 4]
        assert (await order())[-1] == ("new-one", 4)
        # Move it to position 1: the others shift down.
        new_id = r.json()["model"]["id"]
        r = await c.patch(f"/api/admins/models/{new_id}", headers=_auth(), json={"sort_order": 1})
        assert r.status_code == 200 and (await order())[0] == ("new-one", 1)
        assert [n for _, n in await order()] == [1, 2, 3, 4]
        # Delete the first: no gap left behind.
        assert (await c.delete(f"/api/admins/models/{new_id}", headers=_auth())).status_code == 204
        assert [n for _, n in await order()] == [1, 2, 3]
        # Order 0 is not a position.
        r = await c.patch(f"/api/admins/models/{new_id}", headers=_auth(), json={"sort_order": 0})
        assert r.status_code in (404, 422)
    _run(t, monkeypatch)


def test_default_model_is_saved_on_the_account(monkeypatch):
    """Web Settings saves it; the desktop app (same account, any device) reads the same value."""
    async def t(c, _):
        assert (await c.get("/api/models/default")).status_code == 401
        assert (await c.get("/api/models/default", headers=_auth(USER_TOKEN))).json() == {"model": None}

        r = await c.put("/api/models/default", headers=_auth(USER_TOKEN), json={"model": "claude-fable-5.2"})
        assert r.status_code == 200, r.text
        assert (await c.get("/api/models/default", headers=_auth(USER_TOKEN))).json() == {"model": "claude-fable-5.2"}
        # Per account: another user is unaffected.
        assert (await c.get("/api/models/default", headers=_auth(ADMIN_TOKEN))).json() == {"model": None}

        assert (await c.put("/api/models/default", headers=_auth(USER_TOKEN), json={"model": "auto"})).status_code == 200
        assert (await c.get("/api/models/default", headers=_auth(USER_TOKEN))).json() == {"model": "auto"}

        # Unknown or hidden models are refused and change nothing.
        for bad in ("gpt-typo", "old-model"):
            r = await c.put("/api/models/default", headers=_auth(USER_TOKEN), json={"model": bad})
            assert r.status_code == 422, bad
        assert (await c.get("/api/models/default", headers=_auth(USER_TOKEN))).json() == {"model": "auto"}
    _run(t, monkeypatch)


def test_default_model_no_longer_offered_reads_as_none(monkeypatch):
    async def t(c, _):
        await c.put("/api/models/default", headers=_auth(USER_TOKEN), json={"model": "gemini-4-carbon"})
        rows = (await c.get("/api/admins/models", headers=_auth())).json()["models"]
        row = next(m for m in rows if m["alias"] == "gemini-4-carbon")
        assert (await c.patch(f"/api/admins/models/{row['id']}", headers=_auth(),
                              json={"is_active": False})).status_code == 200
        assert (await c.get("/api/models/default", headers=_auth(USER_TOKEN))).json() == {"model": None}
    _run(t, monkeypatch)
