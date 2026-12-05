"""API regression tests for the 2026-12-05 deep audit.

Each test pins a bug that was reproduced live against the running
server before the fix:

1. GET /api/templates/defaults returned 500 on a fresh database
   (the virtual default template omitted required response fields).
2. DELETE /api/projects/{id} returned 500 when the project had a
   completed render (RenderOutput rows were never cascade-deleted).
3. POST /api/renders/{id}/retry accepted jobs that were already
   queued/rendering, dispatching a second concurrent render.
4. POST /api/youtube/thumbnail/generate rejected the JSON body the
   shipped frontend client sends (422) - it only accepted query params.
5. POST /api/youtube/direct-upload returned 500 on a malformed
   `tags` form field instead of a 400 validation error.

Plus a coverage test for the chunked (>400 word) TTS path, which had
no test coverage at all; synthesis itself is stubbed, the chunking,
caption-offsetting and ffmpeg concat run for real.

The tests run against a throwaway SQLite database via a get_db
dependency override, so the developer's real database is untouched.
"""

import json
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.core.database import Base, get_db
from app.core import models
from app.main import app


@pytest.fixture()
def client(tmp_path):
    engine = create_engine(
        f"sqlite:///{tmp_path}/test.db",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    TestingSession = sessionmaker(bind=engine)

    def override_get_db():
        db = TestingSession()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = override_get_db
    try:
        yield TestClient(app), TestingSession
    finally:
        app.dependency_overrides.pop(get_db, None)
        engine.dispose()


def _seed_project_with_output(db):
    db.add(models.Project(id="proj-1", name="P"))
    db.add(models.RenderJob(id="job-1", project_id="proj-1", status="completed"))
    db.add(
        models.RenderOutput(
            id="out-1", render_job_id="job-1", video_filename="v.mp4"
        )
    )
    db.commit()


# ── 1. templates/defaults ───────────────────────────────────


def test_default_template_endpoint_returns_virtual_default(client):
    http, _ = client
    res = http.get("/api/templates/defaults")
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["id"] == "default"
    assert body["aspect_ratio"] == "9:16"
    assert body["resolution_width"] == 1080
    assert body["resolution_height"] == 1920
    assert body["fps"] == 30


# ── 2. project delete with render output ────────────────────


def test_delete_project_with_render_output_succeeds(client):
    http, TestingSession = client
    db = TestingSession()
    _seed_project_with_output(db)
    db.close()

    res = http.delete("/api/projects/proj-1")
    assert res.status_code == 200, res.text

    db = TestingSession()
    assert db.query(models.Project).count() == 0
    assert db.query(models.RenderJob).count() == 0
    assert db.query(models.RenderOutput).count() == 0
    db.close()


def test_delete_render_job_with_output_still_works(client):
    http, TestingSession = client
    db = TestingSession()
    _seed_project_with_output(db)
    db.close()

    res = http.delete("/api/renders/job-1")
    assert res.status_code == 200, res.text

    db = TestingSession()
    assert db.query(models.RenderJob).count() == 0
    assert db.query(models.RenderOutput).count() == 0
    db.close()


# ── 3. render retry state guard ─────────────────────────────


@pytest.mark.parametrize("status", ["rendering", "queued"])
def test_retry_rejects_in_flight_jobs(client, status):
    http, TestingSession = client
    db = TestingSession()
    db.add(models.Project(id="proj-1", name="P"))
    db.add(models.RenderJob(id="job-1", project_id="proj-1", status=status))
    db.commit()
    db.close()

    res = http.post("/api/renders/job-1/retry")
    assert res.status_code == 400, res.text

    db = TestingSession()
    job = db.query(models.RenderJob).filter_by(id="job-1").first()
    assert job.status == status  # untouched - no second render dispatched
    db.close()


def test_retry_failed_job_still_works(client):
    http, TestingSession = client
    db = TestingSession()
    db.add(models.Project(id="proj-1", name="P"))
    db.add(models.RenderJob(id="job-1", project_id="proj-1", status="failed"))
    db.commit()
    db.close()

    res = http.post("/api/renders/job-1/retry")
    assert res.status_code == 200, res.text
    assert res.json()["status"] == "queued"


# ── 4. youtube thumbnail/generate contract ──────────────────


def test_thumbnail_generate_accepts_json_body(client):
    http, _ = client
    # The shipped frontend client posts a JSON body; a missing render
    # output must surface as 404, not a 422 validation error.
    res = http.post(
        "/api/youtube/thumbnail/generate",
        json={
            "render_output_id": "no-such-output",
            "title": "A title",
            "niche": "psychology",
        },
    )
    assert res.status_code == 404, res.text


def test_thumbnail_generate_still_accepts_query_params(client):
    http, _ = client
    res = http.post(
        "/api/youtube/thumbnail/generate",
        params={
            "render_output_id": "no-such-output",
            "title": "A title",
            "niche": "psychology",
        },
    )
    assert res.status_code == 404, res.text


# ── 5. direct-upload malformed tags ─────────────────────────


def test_direct_upload_malformed_tags_returns_400(client):
    http, TestingSession = client
    db = TestingSession()
    db.add(
        models.YouTubeCredential(
            id="default",
            access_token="x",
            refresh_token="y",
            token_expiry=datetime.now(timezone.utc) + timedelta(hours=1),
            client_id="cid",
            client_secret="secret",
            scopes="scope",
            is_active=True,
        )
    )
    db.commit()
    db.close()

    res = http.post(
        "/api/youtube/direct-upload",
        files={"video": ("clip.mp4", b"\x00\x00\x00\x18ftypmp42", "video/mp4")},
        data={"title": "T", "auto_metadata": "false", "tags": "not-json"},
    )
    assert res.status_code == 400, res.text


# ── media upload size cap (streaming) ───────────────────────


def test_media_upload_enforces_size_cap_and_accepts_small_files(client, tmp_path, monkeypatch):
    from app.api import media as media_module

    monkeypatch.setattr(media_module, "MAX_UPLOAD_SIZE", 64 * 1024)
    http, _ = client

    big = http.post(
        "/api/media/upload",
        files={"file": ("big.mp4", b"\x00" * (128 * 1024), "video/mp4")},
    )
    assert big.status_code == 413, big.text

    # The accepted file must be a real video: uploads are now verified
    # against ffprobe (see test_robustness.py), so generate one.
    import shutil
    import subprocess

    if not shutil.which("ffmpeg"):
        pytest.skip("ffmpeg not available")
    tiny = tmp_path / "tiny.mp4"
    proc = subprocess.run(
        [
            "ffmpeg", "-y", "-f", "lavfi",
            "-i", "color=c=black:s=64x64:d=0.2",
            "-pix_fmt", "yuv420p", str(tiny),
        ],
        capture_output=True, timeout=30,
    )
    assert proc.returncode == 0
    payload = tiny.read_bytes()

    small = http.post(
        "/api/media/upload",
        files={"file": ("small.mp4", payload, "video/mp4")},
    )
    assert small.status_code == 200, small.text
    assert small.json()["file_size"] == len(payload)


# ── chunked TTS path coverage (synthesis stubbed) ───────────


def test_chunked_tts_merges_chunk_captions_with_offsets(client, monkeypatch):
    import numpy as np
    import soundfile as sf

    from app.core.config import settings
    from app.services import kokoro_service as ks_module

    calls = {"n": 0}

    def fake_generate_speech(text, *args, **kwargs):
        calls["n"] += 1
        filename = f"chunk_stub_{calls['n']}.wav"
        sf.write(
            str(settings.AUDIO_DIR / filename),
            np.zeros(2400, dtype=np.float32),  # 0.1s of silence
            settings.SAMPLE_RATE,
        )
        captions = [
            {
                "text": "sentence",
                "start_time_ms": 0,
                "duration_ms": 100,
                "emotion": "neutral",
            }
        ]
        return f"stub{calls['n']}", filename, 0.1, captions

    monkeypatch.setattr(
        ks_module.kokoro_service, "generate_speech", fake_generate_speech
    )

    http, _ = client
    # 500 words in 50 sentences > TTS_CHUNK_SIZE (400 words) forces the
    # chunked path; chunking splits on sentence boundaries.
    text = "One two three four five six seven eight nine ten. " * 50
    res = http.post("/api/tts/generate", json={"text": text, "voice": "am_adam"})
    assert res.status_code == 200, res.text
    body = res.json()
    assert calls["n"] >= 2  # actually chunked
    starts = [c["start_time_ms"] for c in body["captions"]]
    assert starts == sorted(starts)
    assert starts[-1] > 0  # later chunk captions were offset, not reset
    assert body["duration"] == pytest.approx(0.1 * calls["n"], abs=0.05)
