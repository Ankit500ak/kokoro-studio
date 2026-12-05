"""Path-containment regression tests (issue #7, issue-hunt 2026-12-05).

File-serving and file-deletion endpoints built filesystem paths from
database-stored filenames with either no containment check at all
(library serve/delete, renders/projects delete) or a raw string
``startswith`` prefix check (renders serve, media resolve, tts serve).
The prefix check is bypassable with a sibling directory that shares the
prefix (``renders`` vs ``renders_evil``), and the unchecked paths allow
``../`` traversal and absolute paths — including arbitrary file
*deletion* via the delete endpoints.

Each test seeds a row whose stored filename points outside the storage
directory it is supposed to live in, then asserts the outside file is
neither served nor deleted. On the unfixed code these tests fail (the
outside file IS served / deleted); after the fix they pass.
"""

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.core.database import Base, get_db
from app.core import models
from app.core.config import settings
from app.main import app


@pytest.fixture()
def storage(tmp_path, monkeypatch):
    """Point every storage dir at a throwaway tree and yield its root."""
    root = tmp_path / "storage"
    dirs = {}
    for name, attr in [
        ("audio", "AUDIO_DIR"),
        ("previews", "PREVIEWS_DIR"),
        ("media", "MEDIA_DIR"),
        ("renders", "RENDER_DIR"),
    ]:
        d = root / name
        d.mkdir(parents=True)
        monkeypatch.setattr(settings, attr, d)
        dirs[name] = d
    return root, dirs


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


def _audio_row(audio_id, filename):
    return models.GeneratedAudio(
        id=audio_id,
        filename=filename,
        voice="af_heart",
        mode="standard",
        preset="default",
        text="hello",
        word_count=1,
        status="completed",
    )


# ── library: serve ──────────────────────────────────────────


def test_library_file_rejects_parent_traversal(client, storage):
    http, TestingSession = client
    root, dirs = storage
    secret = root / "secret.wav"
    secret.write_bytes(b"SECRET-AUDIO")

    db = TestingSession()
    db.add(_audio_row("lib-1", "../secret.wav"))
    db.commit()
    db.close()

    res = http.get("/api/library/lib-1/file")
    assert res.status_code in (403, 404), res.status_code
    assert b"SECRET-AUDIO" not in res.content


def test_library_file_rejects_absolute_path(client, storage):
    http, TestingSession = client
    root, dirs = storage
    secret = root / "abs-secret.wav"
    secret.write_bytes(b"ABS-SECRET")

    db = TestingSession()
    db.add(_audio_row("lib-2", str(secret)))
    db.commit()
    db.close()

    res = http.get("/api/library/lib-2/file")
    assert res.status_code in (403, 404), res.status_code
    assert b"ABS-SECRET" not in res.content


def test_library_file_serves_legit_file(client, storage):
    http, TestingSession = client
    root, dirs = storage
    (dirs["audio"] / "ok.wav").write_bytes(b"OK-AUDIO")

    db = TestingSession()
    db.add(_audio_row("lib-3", "ok.wav"))
    db.commit()
    db.close()

    res = http.get("/api/library/lib-3/file")
    assert res.status_code == 200, res.text
    assert res.content == b"OK-AUDIO"


# ── library: delete must not remove files outside AUDIO_DIR ──


def test_library_delete_does_not_remove_outside_file(client, storage):
    http, TestingSession = client
    root, dirs = storage
    victim = root / "victim.wav"
    victim.write_bytes(b"VICTIM")

    db = TestingSession()
    db.add(_audio_row("lib-4", "../victim.wav"))
    db.commit()
    db.close()

    res = http.delete("/api/library/lib-4")
    assert res.status_code == 200, res.text
    assert victim.exists(), "delete removed a file outside AUDIO_DIR"


# ── renders: sibling-prefix bypass on serve ─────────────────


def _render_rows(db, job_id, out_id, video_filename):
    if not db.query(models.Project).filter_by(id="proj-1").first():
        db.add(models.Project(id="proj-1", name="P"))
    db.add(models.RenderJob(id=job_id, project_id="proj-1", status="completed"))
    db.add(
        models.RenderOutput(
            id=out_id, render_job_id=job_id, video_filename=video_filename
        )
    )
    db.commit()


def test_render_file_rejects_sibling_prefix_dir(client, storage):
    http, TestingSession = client
    root, dirs = storage
    evil_dir = root / "renders_evil"
    evil_dir.mkdir()
    (evil_dir / "evil.mp4").write_bytes(b"EVIL-VIDEO")

    db = TestingSession()
    _render_rows(db, "job-evil", "out-evil", "../renders_evil/evil.mp4")
    db.close()

    res = http.get("/api/renders/job-evil/file")
    assert res.status_code in (403, 404), res.status_code
    assert b"EVIL-VIDEO" not in res.content


def test_render_file_serves_legit_file(client, storage):
    http, TestingSession = client
    root, dirs = storage
    (dirs["renders"] / "good.mp4").write_bytes(b"GOOD-VIDEO")

    db = TestingSession()
    _render_rows(db, "job-good", "out-good", "good.mp4")
    db.close()

    res = http.get("/api/renders/job-good/file")
    assert res.status_code == 200, res.text
    assert res.content == b"GOOD-VIDEO"


def test_render_delete_does_not_remove_outside_file(client, storage):
    http, TestingSession = client
    root, dirs = storage
    victim = root / "render-victim.mp4"
    victim.write_bytes(b"VICTIM")

    db = TestingSession()
    _render_rows(db, "job-del", "out-del", "../render-victim.mp4")
    db.close()

    res = http.delete("/api/renders/job-del")
    assert res.status_code == 200, res.text
    assert victim.exists(), "render delete removed a file outside RENDER_DIR"


# ── projects: delete must not remove outside files ──────────


def test_project_delete_does_not_remove_outside_audio(client, storage):
    http, TestingSession = client
    root, dirs = storage
    victim = root / "proj-victim.wav"
    victim.write_bytes(b"VICTIM")

    db = TestingSession()
    db.add(models.Project(id="proj-x", name="P"))
    row = _audio_row("aud-x", "../proj-victim.wav")
    row.project_id = "proj-x"
    db.add(row)
    db.commit()
    db.close()

    res = http.delete("/api/projects/proj-x")
    assert res.status_code == 200, res.text
    assert victim.exists(), "project delete removed a file outside AUDIO_DIR"


# ── media: sibling-prefix bypass via storage_key ───────────


def test_media_file_rejects_sibling_prefix_dir(client, storage):
    http, TestingSession = client
    root, dirs = storage
    evil_dir = root / "media_evil"
    evil_dir.mkdir()
    (evil_dir / "evil.mp4").write_bytes(b"EVIL-MEDIA")

    db = TestingSession()
    db.add(
        models.VideoAsset(
            id="asset-evil",
            filename="missing.mp4",
            storage_key="../media_evil/evil.mp4",
            status="ready",
        )
    )
    db.commit()
    db.close()

    res = http.get("/api/media/asset-evil/file")
    assert res.status_code in (403, 404), res.status_code
    assert b"EVIL-MEDIA" not in res.content


def test_media_delete_does_not_remove_outside_file(client, storage):
    http, TestingSession = client
    root, dirs = storage
    victim = root / "media-victim.mp4"
    victim.write_bytes(b"VICTIM")

    db = TestingSession()
    db.add(
        models.VideoAsset(
            id="asset-del",
            filename="../media-victim.mp4",
            storage_key="media/../media-victim.mp4",
            status="ready",
        )
    )
    db.commit()
    db.close()

    res = http.delete("/api/media/asset-del")
    assert res.status_code == 200, res.text
    assert victim.exists(), "media delete removed a file outside MEDIA_DIR"


def test_library_file_rejects_symlink_escape(client, storage):
    http, TestingSession = client
    root, dirs = storage
    secret = root / "linked-secret.wav"
    secret.write_bytes(b"LINK-SECRET")
    (dirs["audio"] / "link.wav").symlink_to(secret)

    db = TestingSession()
    db.add(_audio_row("lib-5", "link.wav"))
    db.commit()
    db.close()

    res = http.get("/api/library/lib-5/file")
    assert res.status_code in (403, 404), res.status_code
    assert b"LINK-SECRET" not in res.content


# ── tts: legit preview/audio files still serve ──────────────


def test_tts_audio_serves_legit_files(client, storage):
    http, _ = client
    root, dirs = storage
    (dirs["audio"] / "clip-1.wav").write_bytes(b"CLIP")

    res = http.get("/api/audio/clip-1.wav")
    assert res.status_code == 200, res.text
    assert res.content == b"CLIP"
