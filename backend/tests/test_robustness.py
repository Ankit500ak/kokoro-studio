"""Robustness regression tests (issue hunt, 2026-12-05).

Each test pins a defect reproduced by sweeping the API with
malformed/edge inputs before the fix.
"""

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


# ── PATCH /projects with explicit nulls on NOT NULL fields ──
# Reproduced: {"name": null} and {"status": null} passed schema
# validation (Optional[str]), were applied by the endpoint's blind
# setattr loop, and the commit died on the NOT NULL constraint → 500.


def _seed_project(TestingSession):
    db = TestingSession()
    db.add(models.Project(id="p1", name="Original", status="draft"))
    db.commit()
    db.close()


def test_patch_project_null_name_is_422_not_500(client):
    http, TestingSession = client
    _seed_project(TestingSession)

    res = http.patch("/api/projects/p1", json={"name": None})
    assert res.status_code == 422, res.text

    db = TestingSession()
    assert db.query(models.Project).filter_by(id="p1").first().name == "Original"
    db.close()


def test_patch_project_null_status_is_422_not_500(client):
    http, TestingSession = client
    _seed_project(TestingSession)

    res = http.patch("/api/projects/p1", json={"status": None})
    assert res.status_code == 422, res.text

    db = TestingSession()
    assert db.query(models.Project).filter_by(id="p1").first().status == "draft"
    db.close()


def test_patch_project_nullable_field_can_still_be_cleared(client):
    http, TestingSession = client
    db = TestingSession()
    db.add(models.Project(id="p1", name="P", title="Has title", status="draft"))
    db.commit()
    db.close()

    res = http.patch("/api/projects/p1", json={"title": None})
    assert res.status_code == 200, res.text
    assert res.json()["title"] is None


# ── media upload must verify the content is really a video ──
# Reproduced: a plain text file uploaded as "evil.mp4" with a
# video/mp4 Content-Type was accepted (200), listed as a ready asset
# and served back as video/mp4. The endpoint ffprobes every upload
# but ignored the probe result; validation rested entirely on the
# client-supplied Content-Type header.


def _tiny_mp4_bytes(tmp_path):
    """Generate a real (tiny) mp4 with ffmpeg; skip if unavailable."""
    import shutil
    import subprocess

    if not shutil.which("ffmpeg"):
        pytest.skip("ffmpeg not available")
    out = tmp_path / "tiny.mp4"
    proc = subprocess.run(
        [
            "ffmpeg", "-y", "-f", "lavfi",
            "-i", "color=c=black:s=64x64:d=0.2",
            "-pix_fmt", "yuv420p", str(out),
        ],
        capture_output=True, timeout=30,
    )
    assert proc.returncode == 0
    return out.read_bytes()


def test_media_upload_rejects_non_video_content(client, tmp_path):
    http, TestingSession = client
    res = http.post(
        "/api/media/upload",
        files={"file": ("evil.mp4", b"this is not a video at all", "video/mp4")},
    )
    assert res.status_code == 400, res.text

    listing = http.get("/api/media/")
    assert listing.json()["total"] == 0


def test_media_upload_accepts_real_video(client, tmp_path):
    http, TestingSession = client
    payload = _tiny_mp4_bytes(tmp_path)
    res = http.post(
        "/api/media/upload",
        files={"file": ("clip.mp4", payload, "video/mp4")},
    )
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["width"] == 64
    assert body["file_size"] == len(payload)


def test_patch_project_normal_update_still_works(client):
    http, TestingSession = client
    _seed_project(TestingSession)

    res = http.patch("/api/projects/p1", json={"name": "Renamed", "status": "active"})
    assert res.status_code == 200, res.text
    assert res.json()["name"] == "Renamed"
    assert res.json()["status"] == "active"
