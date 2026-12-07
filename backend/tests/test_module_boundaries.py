"""LLD #3: every module has one owning domain, and imports only point downwards
(api -> services -> platform). Imports inside functions count too."""
import ast
from pathlib import Path

from app.domains import DOMAINS, LAYERS, MODULE_OWNERS

APP = Path(__file__).resolve().parent.parent / "app"


def _modules():
    out = {}
    for path in APP.rglob("*.py"):
        if path.name == "__init__.py" or "__pycache__" in path.parts:
            continue
        rel = path.relative_to(APP.parent).with_suffix("")
        out[".".join(rel.parts)] = path
    return out


def _imports(path):
    tree = ast.parse(path.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            yield node.module
        elif isinstance(node, ast.Import):
            for alias in node.names:
                yield alias.name


def test_every_module_has_exactly_one_known_owner():
    modules = set(_modules())
    assert sorted(modules - set(MODULE_OWNERS)) == [], "new module: add it to app/domains.py"
    assert sorted(set(MODULE_OWNERS) - modules) == [], "app/domains.py lists a module that no longer exists"
    assert set(MODULE_OWNERS.values()) <= set(DOMAINS) | set(LAYERS)
    assert len(DOMAINS) == 12


def test_nothing_below_the_http_layer_imports_it():
    bad = [(m, i) for m, p in _modules().items() if not m.startswith("app.api") and m != "app.main"
           for i in _imports(p) if i == "app.api" or i.startswith("app.api.")]
    assert bad == []


def test_platform_does_not_import_domain_code():
    platform = {m for m, o in MODULE_OWNERS.items() if o == "platform"} - {"app.main", "app.api.health"}
    mods = _modules()
    bad = [(m, i) for m in sorted(platform) for i in _imports(mods[m])
           if i.startswith("app.services") or i.startswith("app.api")]
    assert bad == []


def test_boundary_protocols_match_the_real_implementations():
    from app.cache.redis import redis_cache
    from app.core.interfaces import CacheBackendProtocol, JobQueueProtocol, RetrieverProtocol
    from app.core.job_queue import job_queue
    from app.services.rag_service import rag_service
    assert isinstance(redis_cache, CacheBackendProtocol)
    assert isinstance(job_queue, JobQueueProtocol)
    assert isinstance(rag_service, RetrieverProtocol)
