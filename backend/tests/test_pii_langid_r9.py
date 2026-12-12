"""R9: Presidio person-name redaction for the shared pool, and fastText language detection (with fallbacks)."""
import asyncio
import importlib.util
import os

import pytest

from app.core import pii
from app.core.config import settings
from app.services import document_profile as dp
from app.services.shared_redaction import redact_shared

HAS_NER = importlib.util.find_spec("presidio_analyzer") is not None and importlib.util.find_spec("en_core_web_sm") is not None
LID_PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), ".models", "fasttext", "lid.176.ftz")
needs_ner = pytest.mark.skipif(not HAS_NER, reason="presidio-analyzer / en_core_web_sm not installed")


@needs_ner
def test_names_are_found_and_tech_words_are_not():
    text = "Priya Sharma interviewed me. She asked about Kafka, Redis and the Load Balancer for rate limiting."
    found = {text[s:e] for s, e in pii.find_names(text)}
    assert "Priya Sharma" in found
    assert not found & {"Kafka", "Redis", "Load Balancer"}


@needs_ner
def test_heading_word_used_in_lowercase_is_not_a_name_and_keep_list_wins():
    text = "Rate limiting\nA token bucket refills at a fixed rate. Ask Contoso about it."
    assert pii.find_names(text, keep=["Contoso"]) == []


@needs_ner
def test_redact_with_names_combines_checksums_and_names():
    clean, counts = pii.redact_with_names("David Chen (david@example.com) asked about sharding.")
    assert "David Chen" not in clean and "[REDACTED_PERSON]" in clean and "[REDACTED_EMAIL]" in clean
    assert counts["PERSON"] == 1 and counts["EMAIL"] == 1


def test_redact_shared_respects_the_flag_and_reports_when_names_are_unchecked(monkeypatch):
    monkeypatch.setattr(settings, "PII_NAME_DETECTION", False, raising=False)
    clean, counts = asyncio.run(redact_shared("Mail a@b.com"))
    assert clean == "Mail [REDACTED_EMAIL]" and "NER_UNAVAILABLE" not in counts

    monkeypatch.setattr(settings, "PII_NAME_DETECTION", True, raising=False)
    monkeypatch.setattr(pii, "_ANALYZER", False)           # model missing
    monkeypatch.setattr(settings, "DOCUMENT_PARSE_ISOLATION", "thread", raising=False)
    clean, counts = asyncio.run(redact_shared("Mail a@b.com"))
    assert clean == "Mail [REDACTED_EMAIL]" and counts.get("NER_UNAVAILABLE") == 1


def test_language_detection_falls_back_to_rules_without_the_model(monkeypatch):
    monkeypatch.setattr(dp, "_LID_MODEL", False)
    assert dp.detect_language("This is a short English sentence about the system and how it works for users.")[0] == "en"
    assert dp.detect_language("hi")[0] == "und"


@pytest.mark.skipif(not os.path.isfile(LID_PATH), reason="lid.176.ftz not downloaded")
def test_fasttext_detects_languages(monkeypatch):
    monkeypatch.setattr(dp, "_LID_MODEL", None)
    assert dp.detect_language("Tell me about a time you led a difficult project at work.")[0] == "en"
    assert dp.detect_language("Cuéntame sobre un proyecto difícil que hayas liderado en tu trabajo.")[0] == "es"
    assert dp.detect_language("मुझे उस परियोजना के बारे में बताइए जिसका आपने नेतृत्व किया।")[0] == "hi"
    assert dp.detect_language("我负责过一个支付系统的重构项目。")[0] == "zh"
    assert dp.detect_language("ok")[0] == "und"


# ---- memory guard (512 MB free plan)
MB = 1024 * 1024


def _cgroup(tmp_path, files):
    for name, body in files.items():
        (tmp_path / name).write_text(body)
    return str(tmp_path)


def test_container_memory_reads_cgroup_v2_v1_and_unlimited(tmp_path):
    from app.core.process_stats import container_memory
    (tmp_path / "v2").mkdir()
    v2 = _cgroup(tmp_path / "v2", {
        "memory.current": str(400 * MB), "memory.max": str(512 * MB), "memory.stat": f"anon 1\ninactive_file {100 * MB}\n"})
    m = container_memory(v2)
    assert round(m["used_mb"]) == 300 and round(m["limit_mb"]) == 512 and round(m["free_mb"]) == 212

    (tmp_path / "v1").mkdir()
    v1 = _cgroup(tmp_path / "v1", {"memory.usage_in_bytes": str(200 * MB), "memory.limit_in_bytes": str(512 * MB),
                                    "memory.stat": f"total_inactive_file {0}\n"})
    assert round(container_memory(v1)["free_mb"]) == 312

    (tmp_path / "unl").mkdir()
    unl = _cgroup(tmp_path / "unl", {"memory.current": str(200 * MB), "memory.max": "max"})
    assert container_memory(unl) is None


def test_name_check_is_skipped_when_memory_is_short(monkeypatch):
    from app.core import process_stats
    from app.services import shared_redaction as sr
    monkeypatch.setattr(settings, "PII_NAME_DETECTION", True, raising=False)
    monkeypatch.setattr(sr, "_warm_pool_id", None)
    monkeypatch.setattr(process_stats, "container_memory", lambda root=None: {"used_mb": 330.0, "limit_mb": 512.0, "free_mb": 182.0})
    calls = []

    async def fake_run(fn, *args, **kw):
        calls.append(fn)
        return fn(*args)
    monkeypatch.setattr("app.services.cpu_pool.run_cpu_bound", fake_run)

    clean, counts = asyncio.run(sr.redact_shared("Mail a@b.com"))          # cold child needs 250 MB free
    assert clean == "Mail [REDACTED_EMAIL]" and counts["NER_SKIPPED_MEMORY"] == 1 and not calls

    monkeypatch.setattr(sr, "_child_is_warm", lambda: True)               # warm child needs only 80 MB
    clean, counts = asyncio.run(sr.redact_shared("Mail a@b.com"))
    assert calls and "NER_SKIPPED_MEMORY" not in counts


def test_name_check_runs_when_no_limit_is_readable(monkeypatch):
    from app.core import process_stats
    from app.services import shared_redaction as sr
    monkeypatch.setattr(process_stats, "container_memory", lambda root=None: None)
    assert sr.memory_allows_names() == (True, None)
