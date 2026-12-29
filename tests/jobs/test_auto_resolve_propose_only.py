"""auto_resolve_duplicates only recommends: no catalog record changes.

The owner chooses per pair through /decide; the job stores its
recommendation on the candidate and nothing else.
"""

import json
import uuid

import pytest
from sqlalchemy import text

from lumina.jobs.job_implementations import auto_resolve_duplicates_job
from lumina.jobs.types import JobContext

pytestmark = pytest.mark.integration  # needs Postgres


@pytest.fixture
def catalog(db_session):
    from lumina.db.models import Catalog

    cat = Catalog(
        id=uuid.uuid4(),
        name="auto resolve test",
        schema_name=f"test_ar_{uuid.uuid4().hex[:8]}",
        source_directories=["/test"],
    )
    db_session.add(cat)
    db_session.commit()
    cid = str(cat.id)
    yield cid
    db_session.rollback()
    for sql in (
        "DELETE FROM archived_images WHERE catalog_id = CAST(:c AS uuid)",
        "DELETE FROM duplicate_decisions WHERE candidate_id IN (SELECT id FROM"
        " duplicate_candidates WHERE catalog_id = CAST(:c AS uuid))",
        "DELETE FROM suppression_pairs WHERE id_a IN"
        " (SELECT id FROM images WHERE catalog_id = CAST(:c AS uuid))",
        "DELETE FROM duplicate_candidates WHERE catalog_id = CAST(:c AS uuid)",
        "DELETE FROM images WHERE catalog_id = CAST(:c AS uuid)",
    ):
        db_session.execute(text(sql), {"c": cid})
    db_session.commit()


def _image(session, cid, key, width, size):
    image_id = f"{cid[:8]}-{key}"
    session.execute(
        text(
            "INSERT INTO images (id, catalog_id, source_path, file_type, checksum,"
            " size_bytes, width, height, dates, metadata, status_id,"
            " processing_flags, created_at, updated_at) VALUES (:id, CAST(:c AS uuid),"
            " :p, 'image', :ck, :sz, :w, :w, '{}', '{}', 'active', '{}', NOW(), NOW())"
        ),
        {
            "id": image_id,
            "c": cid,
            "p": f"/test/{key}.jpg",
            "ck": key,
            "sz": size,
            "w": width,
        },
    )
    return image_id


def _snapshot(session, cid):
    rows = session.execute(
        text(
            "SELECT to_jsonb(i) FROM images i WHERE catalog_id = CAST(:c AS uuid)"
            " ORDER BY id"
        ),
        {"c": cid},
    ).fetchall()
    return [r[0] for r in rows]


def _count(session, sql, cid):
    return session.execute(text(sql), {"c": cid}).scalar()


def test_auto_resolve_changes_no_catalog_record(db_session, catalog):
    big = _image(db_session, catalog, "big", 2000, 900_000)
    small = _image(db_session, catalog, "small", 1000, 300_000)
    lo, hi = sorted((big, small))
    cand = str(uuid.uuid4())
    db_session.execute(
        text(
            "INSERT INTO duplicate_candidates (id, catalog_id, image_id_a, image_id_b,"
            " layer, confidence, verify_carefully, verify_reason, detection_meta,"
            " created_at) VALUES (CAST(:id AS uuid), CAST(:c AS uuid), :a, :b,"
            " 'near_duplicate', 1.0, false, '', CAST(:m AS jsonb), NOW())"
        ),
        {"id": cand, "c": catalog, "a": lo, "b": hi, "m": json.dumps({"hamming": 0})},
    )
    db_session.commit()
    before = _snapshot(db_session, catalog)

    ctx = JobContext(job_id=str(uuid.uuid4()), catalog_id=catalog, parameters={})
    result = auto_resolve_duplicates_job(ctx)

    db_session.expire_all()
    assert result["recommended"] == 1 and result["reasons"] == {"resolution": 1}
    assert _snapshot(db_session, catalog) == before  # every image row unchanged
    assert (
        _count(
            db_session,
            "SELECT count(*) FROM archived_images"
            " WHERE catalog_id = CAST(:c AS uuid)",
            catalog,
        )
        == 0
    )
    assert (
        _count(
            db_session,
            "SELECT count(*) FROM duplicate_decisions d"
            " JOIN duplicate_candidates c ON c.id = d.candidate_id"
            " WHERE c.catalog_id = CAST(:c AS uuid)",
            catalog,
        )
        == 0
    )
    assert (
        _count(
            db_session,
            "SELECT count(*) FROM suppression_pairs WHERE id_a IN"
            " (SELECT id FROM images WHERE catalog_id = CAST(:c AS uuid))",
            catalog,
        )
        == 0
    )
    reviewed, meta = db_session.execute(
        text(
            "SELECT reviewed_at, detection_meta FROM duplicate_candidates"
            " WHERE id = CAST(:i AS uuid)"
        ),
        {"i": cand},
    ).one()
    assert reviewed is None
    assert meta["hamming"] == 0
    assert meta["recommendation"] == {"keeper": big, "reason": "resolution"}
