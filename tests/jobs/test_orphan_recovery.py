"""Startup orphan recovery: jobs left in PROGRESS by a dead process fail."""

import asyncio
import uuid
from datetime import datetime
from unittest.mock import patch

import pytest

from lumina.db.models import Job
from lumina.jobs import background_jobs

pytestmark = pytest.mark.integration  # needs Postgres


@pytest.fixture
def jobs(db_session):
    ids = {}
    rows = {
        "stuck": ("PROGRESS", {"current": 37536, "total": 73981, "percent": 50}),
        "fresh": ("PROGRESS", {"current": 1, "total": 10}),
        "done": ("SUCCESS", None),
        "queued": ("PENDING", None),
    }
    for name, (status, progress) in rows.items():
        job_id = f"test-orphan-{name}-{uuid.uuid4().hex[:8]}"
        db_session.add(
            Job(
                id=job_id,
                job_type="auto_tag",
                status=status,
                progress=progress,
                created_at=datetime.utcnow(),  # age does not matter at startup
                updated_at=datetime.utcnow(),
            )
        )
        ids[name] = job_id
    db_session.commit()
    yield ids
    db_session.query(Job).filter(Job.id.in_(ids.values())).delete(
        synchronize_session=False
    )
    db_session.commit()


def _job(db_session, job_id):
    db_session.expire_all()
    return db_session.query(Job).filter(Job.id == job_id).one()


def test_progress_jobs_fail_and_keep_their_progress(db_session, jobs):
    assert background_jobs.recover_orphaned_jobs() >= 2
    stuck = _job(db_session, jobs["stuck"])
    assert stuck.status == "FAILURE"
    assert stuck.error == "orphaned: process gone at restart"
    assert stuck.completed_at is not None
    assert stuck.progress == {"current": 37536, "total": 73981, "percent": 50}
    assert _job(db_session, jobs["fresh"]).status == "FAILURE"
    assert _job(db_session, jobs["done"]).status == "SUCCESS"
    assert _job(db_session, jobs["queued"]).status == "PENDING"


def test_orphaned_job_no_longer_blocks_a_new_one(db_session, jobs):
    stuck = _job(db_session, jobs["stuck"])
    stuck.catalog_id = uuid.uuid4()
    db_session.commit()
    cid = str(stuck.catalog_id)
    assert background_jobs.has_active_job(cid, "auto_tag")
    background_jobs.recover_orphaned_jobs()
    assert not background_jobs.has_active_job(cid, "auto_tag")


@pytest.mark.parametrize("module", ["lumina.api.app", "lumina.web.api"])
def test_api_startup_runs_recovery(module):
    import importlib

    mod = importlib.import_module(module)
    app = mod.create_app() if hasattr(mod, "create_app") else mod.app
    with (
        patch("lumina.db.init_db"),
        patch("lumina.db.connection.init_db"),
        patch.object(background_jobs, "recover_orphaned_jobs") as recover,
        patch(f"{module}.init_db", create=True),
        patch(f"{module}.ensure_default_catalog", create=True),
        patch("lumina.jobs.warehouse_scheduler.start_warehouse_scheduler"),
    ):
        for handler in app.router.on_startup:
            asyncio.run(handler())
    recover.assert_called_once()
