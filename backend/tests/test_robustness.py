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


def test_patch_project_normal_update_still_works(client):
    http, TestingSession = client
    _seed_project(TestingSession)

    res = http.patch("/api/projects/p1", json={"name": "Renamed", "status": "active"})
    assert res.status_code == 200, res.text
    assert res.json()["name"] == "Renamed"
    assert res.json()["status"] == "active"
