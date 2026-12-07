"""Test-wide safety: never call real AI/ASR providers or storage from the test suite.

CI has no provider keys, but a developer machine loads them from backend/.env, so a test that reaches a
provider would make a real (billed) call. Clearing the keys here, before any test module imports the
services, makes local runs behave like CI. Tests that need a provider mock it explicitly.
"""
from app.core.config import settings

for _name in (
    "OPENAI_API_KEY", "GEMINI_API_KEY", "GROQ_API_KEY", "ANTHROPIC_API_KEY", "XAI_API_KEY",
    "DEEPGRAM_API_KEY", "SPEECHMATICS_API_KEY", "S3_ACCESS_KEY_ID", "S3_SECRET_ACCESS_KEY", "S3_BUCKET",
):
    if hasattr(settings, _name):
        setattr(settings, _name, "")
