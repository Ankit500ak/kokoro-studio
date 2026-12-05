"""Regression tests for the 2026-12-05 production-grade pass.

Each test pins a problem found in the deep audit's follow-up list:

1. POST /api/think demanded a 400-600 word story in its system prompt
   but capped the completion at 1024 tokens, so Gemini could truncate
   exactly the output the prompt requires.
2. GET /api/health called KokoroService.is_healthy(), which loaded
   both TTS pipelines on first call (measured 14.5 s with weights
   cached, ~3.5 min on a cold machine) - a liveness probe must never
   download/load model weights. A separate /api/readiness endpoint now
   reports pipeline state without loading anything.
3. Generic exception handlers across the routers appended the raw
   exception text (str(e)) to the client-facing error detail, leaking
   internals; the global handlers in main.py already standardised on
   generic messages, the routers now match.
4. Settings accepted a production deployment with no ENCRYPTION_KEY
   (YouTube tokens silently undecryptable after restart) or wildcard
   CORS. APP_ENV=production now fails fast with a readable message,
   and the CORS default is the local Vite dev origin instead of "*".
"""

import pytest
from fastapi.testclient import TestClient

from app.main import app


@pytest.fixture()
def client():
    return TestClient(app)


# ---------------------------------------------------------------------------
# 1. /api/think token budget
# ---------------------------------------------------------------------------


class _FakeGemini:
    """Stand-in for the module-level gemini_client used by /api/think."""

    def __init__(self, reply):
        self.api_key = "test-key"
        self._reply = reply
        self.calls = []

    async def generate(self, **kwargs):
        self.calls.append(kwargs)
        return self._reply


def test_think_token_budget_fits_the_demanded_story_length(client, monkeypatch):
    from app.api.tts import THINK_MAX_TOKENS

    story = " ".join(["word"] * 600)  # the prompt's maximum demanded length
    fake = _FakeGemini(story)
    monkeypatch.setattr("app.services.gemini_client.gemini_client", fake)

    resp = client.post("/api/think", json={"text": "a short draft to refine ok"})
    assert resp.status_code == 200
    assert resp.json()["word_count"] == 600

    assert len(fake.calls) == 1
    sent = fake.calls[0]["max_tokens"]
    assert sent == THINK_MAX_TOKENS
    # The codebase plans story tokens at 1.5 tokens/word (Story Forge
    # polish stage); the cap must cover 600 words at that rate and must
    # exceed the old truncating cap of 1024.
    assert sent >= int(600 * 1.5)
    assert sent > 1024


# ---------------------------------------------------------------------------
# 2. Health is liveness-only; readiness reports pipeline state
# ---------------------------------------------------------------------------


def test_is_healthy_never_loads_pipelines(monkeypatch):
    from app.services.kokoro_service import KokoroService

    svc = KokoroService()

    def _boom():
        raise AssertionError("is_healthy must not load pipelines")

    monkeypatch.setattr(svc, "_load_pipelines", _boom)
    status = svc.is_healthy()
    assert status["kokoro"] is False
    assert status["pipelines_loaded"] == []
    assert svc._pipelines_loaded is False


class _StubKokoroService:
    def __init__(self, status):
        self._status = status

    def is_healthy(self):
        return self._status


def test_health_and_readiness_endpoints(client, monkeypatch):
    not_loaded = {"kokoro": False, "pipelines_loaded": [], "errors": {}}
    monkeypatch.setattr(
        "app.api.tts.kokoro_service", _StubKokoroService(not_loaded)
    )

    resp = client.get("/api/health")
    assert resp.status_code == 200
    assert resp.json()["status"] == "ok"
    assert resp.json()["kokoro"] is False

    resp = client.get("/api/readiness")
    assert resp.status_code == 503
    assert resp.json()["ready"] is False

    loaded = {"kokoro": True, "pipelines_loaded": ["a", "b"], "errors": {}}
    monkeypatch.setattr("app.api.tts.kokoro_service", _StubKokoroService(loaded))

    resp = client.get("/api/readiness")
    assert resp.status_code == 200
    assert resp.json()["ready"] is True
    assert resp.json()["pipelines_loaded"] == ["a", "b"]


# ---------------------------------------------------------------------------
# 3. Generic handlers must not leak exception text to clients
# ---------------------------------------------------------------------------


def test_analyze_500_hides_exception_text(client, monkeypatch):
    def _boom(text, preset):
        raise RuntimeError("internal-secret-xyz")

    monkeypatch.setattr("app.api.tts.get_sentence_emotions", _boom)
    resp = client.post("/api/tts/analyze", json={"text": "hello world"})
    assert resp.status_code == 500
    assert "internal-secret-xyz" not in resp.text
    assert resp.json()["error"] == "Emotion analysis failed"


def test_story_forge_500_hides_exception_text(client, monkeypatch):
    from app.services.auto_gen.story_forge import story_forge

    def _boom(*args, **kwargs):
        raise RuntimeError("forge-internal-xyz")

    monkeypatch.setattr(story_forge, "create_session", _boom)
    resp = client.post(
        "/api/forge/start",
        json={"theme": "a haunted lighthouse", "target_duration": 120},
    )
    assert resp.status_code == 500
    assert "forge-internal-xyz" not in resp.text
    assert resp.json()["error"] == "Pipeline start failed"


def test_story_forge_value_error_messages_still_surface(client, monkeypatch):
    """Deliberate service-layer ValueErrors are user-actionable and are
    part of the API contract (the router even branches on their text),
    so they must keep flowing with their 409 status."""
    from app.services.auto_gen.story_forge import story_forge

    def _used(*args, **kwargs):
        raise ValueError("This theme has already been used: 'a haunted lighthouse'.")

    monkeypatch.setattr(story_forge, "create_session", _used)
    resp = client.post(
        "/api/forge/start",
        json={"theme": "a haunted lighthouse", "target_duration": 120},
    )
    assert resp.status_code == 409
    assert "already been used" in resp.json()["error"]


# ---------------------------------------------------------------------------
# 4. Config: CORS parsing, production fail-fast
# ---------------------------------------------------------------------------


def test_cors_origins_env_comma_separated(monkeypatch):
    """.env.example documents CORS_ORIGINS as comma-separated; the old
    List[str] field made pydantic-settings demand a JSON array and the
    app crashed at startup (SettingsError) when following the docs."""
    from app.core.config import Settings

    monkeypatch.setenv("CORS_ORIGINS", "http://a.com, http://b.com")
    assert Settings().cors_origins_list == ["http://a.com", "http://b.com"]

    monkeypatch.setenv("CORS_ORIGINS", "*")
    assert Settings().cors_origins_list == ["*"]

    monkeypatch.setenv("CORS_ORIGINS", '["http://a.com"]')
    assert Settings().cors_origins_list == ["http://a.com"]


def test_cors_default_is_local_dev_origin(client):
    resp = client.get("/", headers={"Origin": "http://localhost:5174"})
    assert resp.headers.get("access-control-allow-origin") == "http://localhost:5174"
    resp = client.get("/", headers={"Origin": "https://evil.example"})
    assert resp.headers.get("access-control-allow-origin") is None


def test_production_requires_encryption_key():
    from app.core.config import Settings

    with pytest.raises(ValueError, match="ENCRYPTION_KEY"):
        Settings(
            APP_ENV="production",
            ENCRYPTION_KEY="",
            CORS_ORIGINS="https://app.example.com",
        )


def test_production_rejects_wildcard_cors():
    from app.core.config import Settings

    with pytest.raises(ValueError, match="CORS_ORIGINS"):
        Settings(APP_ENV="production", ENCRYPTION_KEY="some-key", CORS_ORIGINS="*")


def test_production_config_valid_combination_constructs():
    from app.core.config import Settings

    s = Settings(
        APP_ENV="production",
        ENCRYPTION_KEY="some-key",
        CORS_ORIGINS="https://app.example.com",
    )
    assert s.APP_ENV == "production"
    assert s.cors_origins_list == ["https://app.example.com"]


def test_unknown_app_env_rejected():
    from app.core.config import Settings

    with pytest.raises(ValueError, match="APP_ENV"):
        Settings(APP_ENV="prod")


def test_shared_env_file_with_bot_only_vars_constructs(tmp_path):
    """backend/.env is shared with telegram_bot.py; its bot-only keys
    must not crash Settings (extra_forbidden did exactly that on the
    documented copy-.env.example setup)."""
    from app.core.config import Settings

    env = tmp_path / ".env"
    env.write_text(
        "APP_ENV=development\n"
        "BACKEND_URL=http://localhost:8000\n"
        "HORROR_VOICE_MALE=am_fenrir\n"
        "DEFAULT_VIDEO_FOLDERS=odlysatisfy\n"
        "PORT=8123\n"
    )
    s = Settings(_env_file=str(env))
    assert s.PORT == 8123


def test_shipped_env_example_parses():
    """The file operators copy to .env must construct cleanly."""
    from pathlib import Path

    from app.core.config import Settings

    example = Path(__file__).resolve().parents[1] / ".env.example"
    s = Settings(_env_file=str(example))
    assert s.APP_ENV == "development"
    assert s.cors_origins_list == [
        "http://localhost:5174",
        "http://127.0.0.1:5174",
    ]
