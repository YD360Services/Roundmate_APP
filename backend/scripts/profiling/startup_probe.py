"""What the backend allocates to start: import the app and run its startup (lifespan), then exit.

    python -m memray run -o startup.bin scripts/profiling/startup_probe.py     # Linux/macOS
    memray flamegraph startup.bin                                                # -> memray-flamegraph-startup.html

Uses its own SQLite file and clears provider keys, like the load-test server.
"""
import os
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.abspath(os.path.join(HERE, "..", "..")))
os.environ["DATABASE_URL"] = "sqlite+aiosqlite:///" + os.path.join(tempfile.mkdtemp(), "startup.db").replace("\\", "/")
os.environ["ENVIRONMENT"] = "local"

from app.core.config import settings  # noqa: E402

for key in ("OPENAI_API_KEY", "GEMINI_API_KEY", "ANTHROPIC_API_KEY", "GROQ_API_KEY", "XAI_API_KEY", "DEEPGRAM_API_KEY"):
    setattr(settings, key, "")

from fastapi.testclient import TestClient  # noqa: E402

import app.main  # noqa: E402
from app.core import process_stats  # noqa: E402

with TestClient(app.main.app) as client:
    assert client.get("/health").status_code in (200, 503)
    m = process_stats.memory()
    print(f"started: RSS {m['rss_mb']:.0f} MB, private {m['private_mb']:.0f} MB, threads {int(m['threads'])}")
