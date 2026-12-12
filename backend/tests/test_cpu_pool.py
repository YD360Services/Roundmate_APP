"""Document parsing runs in an isolated, low-priority process with a hard timeout (app/services/cpu_pool.py)."""
import asyncio
import io
import time

import pytest

from app.services import cpu_pool
from app.services.document_text import extract_document, extract_text_from_bytes


def _docx_bytes(text: str) -> bytes:
    import docx
    d = docx.Document()
    d.add_paragraph(text)
    buf = io.BytesIO()
    d.save(buf)
    return buf.getvalue()


@pytest.fixture(autouse=True)
def _fresh_pool(monkeypatch):
    monkeypatch.setattr(cpu_pool.settings, "DOCUMENT_PARSE_ISOLATION", "process")
    yield
    cpu_pool.shutdown()


def test_parses_in_child_process_and_returns_plain_data():
    data = _docx_bytes("Built Kafka pipelines and Redis caches at Acme.")

    async def run():
        text = await cpu_pool.run_cpu_bound(extract_text_from_bytes, data)
        ex = await cpu_pool.run_cpu_bound(extract_document, data, "r.docx", False, False)
        return text, ex

    text, ex = asyncio.run(run())
    assert "Kafka pipelines" in text
    assert ex.report.kind == "docx" and "Redis caches" in ex.text


def test_runaway_parse_is_killed_at_timeout_and_pool_recovers():
    async def run():
        t = time.perf_counter()
        with pytest.raises(asyncio.TimeoutError):
            await cpu_pool.run_cpu_bound(time.sleep, 30, timeout_s=1.0)
        elapsed = time.perf_counter() - t
        assert cpu_pool._pool is None                      # child killed, not left running
        ok = await cpu_pool.run_cpu_bound(extract_text_from_bytes, _docx_bytes("fresh child works"))
        return elapsed, ok

    elapsed, ok = asyncio.run(run())
    assert elapsed < 10 and "fresh child works" in ok


def test_thread_mode_still_available(monkeypatch):
    monkeypatch.setattr(cpu_pool.settings, "DOCUMENT_PARSE_ISOLATION", "thread")
    text = asyncio.run(cpu_pool.run_cpu_bound(extract_text_from_bytes, _docx_bytes("thread mode")))
    assert "thread mode" in text and cpu_pool._pool is None


def test_web_process_does_not_import_parsers_at_startup():
    import subprocess
    import sys
    code = ("import sys, app.main; print('pypdf' in sys.modules, 'docx' in sys.modules)")
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=120,
                         cwd=str(__import__("pathlib").Path(__file__).resolve().parents[1]))
    assert out.stdout.strip().splitlines()[-1] == "False False", out.stderr[-2000:]
