"""This repository is public: no tracked file may hold a real credential (checklist 58/61).

Scans every git-tracked text file for provider key formats, and for long random values assigned to a
secret-looking name. A hit prints the file, line and kind, never the value. Move the value to the host's
environment settings, and rotate it: once pushed, it is exposed even after it is deleted.
"""
import math
import re
import subprocess
from collections import Counter
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
KEY_FORMATS = {
    "OpenAI-style key": r"\bsk-(?:proj-|or-|ant-)?[A-Za-z0-9_\-]{32,}",
    "Google API key": r"\bAIza[0-9A-Za-z_\-]{35}",
    "Google OAuth secret": r"\bGOCSPX-[A-Za-z0-9_\-]{20,}",
    "Groq key": r"\bgsk_[A-Za-z0-9]{40,}",
    "AWS key": r"\bAKIA[0-9A-Z]{16}\b",
    "GitHub token": r"\b(?:gh[pousr]_[A-Za-z0-9]{36}|github_pat_[A-Za-z0-9_]{40,})",
    "Private key": r"-----BEGIN [A-Z ]*PRIVATE KEY-----",
}
# Deepgram, Speechmatics, PayU and similar have no prefix, so look at what the value is assigned to.
NAMED = re.compile(r"(?i)(?:key|secret|salt|token|password)\w*[\"']?\s*(?::\s*str\s*)?(?:=|:|,|\|\|)\s*[\"']([A-Za-z0-9+/_\-]{28,})[\"']")
SKIP = re.compile(r"(^|/)(package-lock\.json|node_modules/|lib_ws/|.*\.(png|ico|exe|svg|woff2?|jsonl|onnx|ftz|pdf|docx)$)")


def _random_looking(value: str) -> bool:
    n = len(value)
    entropy = -sum(c / n * math.log2(c / n) for c in Counter(value).values())
    return entropy >= 3.3 and bool(re.search(r"\d", value)) and bool(re.search(r"[A-Za-z]", value))


def find_secrets(text: str, check_named: bool = True):
    hits = []
    for number, line in enumerate(text.splitlines(), 1):
        if len(line) > 20_000:
            continue
        hits += [(number, kind) for kind, rx in KEY_FORMATS.items() if re.search(rx, line)]
        if check_named:
            hits += [(number, "named secret") for value in NAMED.findall(line) if _random_looking(value)]
    return hits


def test_no_credentials_in_tracked_files():
    try:
        out = subprocess.run(["git", "ls-files"], cwd=ROOT, capture_output=True, text=True, check=True).stdout
    except (OSError, subprocess.CalledProcessError):
        pytest.skip("not a git checkout")
    found = []
    for name in out.splitlines():
        if SKIP.search(name):
            continue
        try:
            text = (ROOT / name).read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            continue
        # Tests use made-up tokens; provider key formats are still refused there.
        is_test = name.startswith(("backend/tests/", "tests/", "tools/"))
        found += [f"{name}:{line} ({kind})" for line, kind in find_secrets(text, check_named=not is_test)]
    assert not found, "possible credentials in a public repo:\n" + "\n".join(found)


def test_scanner_catches_the_kinds_that_leaked_before():
    hex40, mixed32 = "0a1b2c3d4e5f6789" * 2 + "9f8e7d6c", "Zk3Qw8Rt5Yp1Lm7Nb4Vc9Xs2Df6Gh0Ja"
    assert find_secrets(f'const DEEPGRAM_API_KEY = "{hex40}";')
    assert find_secrets(f'    SPEECHMATICS_API_KEY: str = "{mixed32}"')
    assert find_secrets(f"const salt = import.meta.env.X; const PAYU_SALT = '{mixed32}'")
    assert find_secrets("key = " + "AIza" + "B" * 35)
    assert not find_secrets('JWT_SECRET: str = ""')
