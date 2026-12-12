"""DB-backed model registry (LLD #42): table seeds from defaults, then drives prices and availability."""
import asyncio

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.model_registry import ModelRegistry
from app.db.database import Base
from app.db.models import LLMModelRegistryRecord


def test_seed_then_db_overrides_prices_and_disables_models():
    async def run():
        engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        Session = async_sessionmaker(engine, expire_on_commit=False)
        reg = ModelRegistry()
        async with Session() as db:
            first = await reg.sync_with_db(db)
            assert first["seeded"] > 0
            rows = (await db.execute(select(LLMModelRegistryRecord))).scalars().all()
            # Rows are real API model ids. A display id can equal another entry's real id ("gemini-3.8-flash"),
            # so price a row whose id names one model only, and switch off a different one.
            plain = [r for r in rows if r.model_id not in reg._registry]
            target = plain[0]
            other = next(r for r in rows if r.id != target.id)
            await db.execute(update(LLMModelRegistryRecord).where(LLMModelRegistryRecord.id == target.id)
                             .values(input_cost_per_1m=1.0, output_cost_per_1m=2.0))
            await db.execute(update(LLMModelRegistryRecord).where(LLMModelRegistryRecord.id == other.id).values(is_active=False))
            db.add(LLMModelRegistryRecord(provider="openai", model_id="new-model-x", input_cost_per_1m=0.5, output_cost_per_1m=1.5))
            db.add(LLMModelRegistryRecord(provider="madeup", model_id="bogus"))
            await db.commit()
            second = await reg.sync_with_db(db)
        assert second["seeded"] == 0 and second["disabled"] == 1 and second["ignored"] == 1
        assert reg.estimate_cost(target.model_id, 1_000_000, 1_000_000) == 3.0
        assert reg.estimate_cost("new-model-x", 2_000_000, 0) == 1.0
        assert reg.is_model_healthy(other.provider, other.model_id) is False
        assert reg.get_model("bogus") is None
        await engine.dispose()
    asyncio.run(run())


def test_unknown_model_has_no_registry_price():
    assert ModelRegistry().estimate_cost("not-a-model", 10, 10) is None
