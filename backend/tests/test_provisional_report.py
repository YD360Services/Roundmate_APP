"""LLD #26/#27/#45: provisional answer report (read-only aggregate, no content)."""
import asyncio
import os
import sys
import uuid
from datetime import datetime, timedelta

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scripts"))

import provisional_report as pr  # noqa: E402


def test_summarize_counts_outcomes_and_survival():
    rows = [
        (True, "promoted", "gpt-4o-mini", 6),
        (True, "superseded", "gpt-4o-mini", 3),
        (True, "discarded", "gpt-4o-mini", 1),
        (True, "started", "gpt-4o-mini", 2),
        (1, "promoted", "", 1),
        (False, "completed", "gpt-4o", 9),
    ]
    rep = pr.summarize(rows)
    assert rep["provisional"] == {"promoted": 7, "superseded": 3, "discarded": 1, "other": 2}
    assert rep["provisional_total"] == 13
    assert rep["survival_rate"] == round(7 / 11, 3)
    assert rep["final_generations"] == 9
    assert rep["by_model"]["gpt-4o-mini"]["survival_rate"] == 0.6
    assert rep["by_model"]["unknown"]["promoted"] == 1
    assert "n/a" not in pr.render(rep, 7)


def test_empty_report():
    rep = pr.summarize([])
    assert rep["survival_rate"] is None
    assert "n/a" in pr.render(rep, 7)


def test_fetch_reads_answer_generations(tmp_path):
    from sqlalchemy import text
    from sqlalchemy.ext.asyncio import create_async_engine

    url = f"sqlite+aiosqlite:///{tmp_path / 'r.db'}"

    async def seed():
        eng = create_async_engine(url)
        async with eng.begin() as c:
            await c.execute(text("CREATE TABLE answer_generations (id TEXT, is_provisional BOOLEAN, status TEXT, "
                                 "model_id TEXT, answer_text TEXT, created_at TIMESTAMP)"))
            now = datetime.utcnow()
            for prov, status, age in [(1, "promoted", 1), (1, "discarded", 2), (0, "completed", 1),
                                      (1, "promoted", 40)]:
                await c.execute(text("INSERT INTO answer_generations VALUES (:i, :p, :s, 'm', 'secret', :t)"),
                                {"i": str(uuid.uuid4()), "p": prov, "s": status, "t": now - timedelta(days=age)})
        await eng.dispose()

    asyncio.run(seed())
    rep = pr.summarize(asyncio.run(pr.fetch(url, 7)))
    assert rep["provisional"]["promoted"] == 1 and rep["provisional"]["discarded"] == 1
    assert rep["final_generations"] == 1
    assert "secret" not in str(rep)
