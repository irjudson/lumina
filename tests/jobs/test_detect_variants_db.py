"""Variant layer (L6) against Postgres: write, resume, skip and suppress.

Images are synthetic (tests/dupcore/synth.py) and written to tmp_path.
"""

import hashlib
import json
import uuid

import pytest
from sqlalchemy import text

from lumina.analysis.dedup.layers.l6_variant import run_variant_layer
from lumina.db.migrations.variant_layer import upgrade as upgrade_variant_layer
from lumina.dupcore import visual
from tests.dupcore import synth

pytestmark = pytest.mark.integration  # needs Postgres


@pytest.fixture
def catalog(db_session, engine):
    from lumina.db.models import Catalog

    upgrade_variant_layer(engine)  # the migration itself, on the test DB
    cat = Catalog(
        id=uuid.uuid4(),
        name="variant test",
        schema_name=f"test_var_{uuid.uuid4().hex[:8]}",
        source_directories=["/test"],
    )
    db_session.add(cat)
    db_session.commit()
    yield str(cat.id)
    db_session.rollback()
    db_session.execute(
        text(
            "DELETE FROM duplicate_decisions WHERE candidate_id IN (SELECT id FROM"
            " duplicate_candidates WHERE catalog_id = CAST(:c AS uuid))"
        ),
        {"c": str(cat.id)},
    )
    for t in ("duplicate_candidates", "image_fingerprints"):
        db_session.execute(
            text(f"DELETE FROM {t} WHERE catalog_id = CAST(:c AS uuid)"),
            {"c": str(cat.id)},
        )
    db_session.execute(
        text(
            "DELETE FROM suppression_pairs WHERE id_a IN"
            " (SELECT id FROM images WHERE catalog_id = CAST(:c AS uuid))"
        ),
        {"c": str(cat.id)},
    )
    db_session.execute(
        text("DELETE FROM images WHERE catalog_id = CAST(:c AS uuid)"),
        {"c": str(cat.id)},
    )
    db_session.commit()


def _add(session, catalog_id, tmp_path, key, img, checksum=None):
    path = tmp_path / f"{key}.png"
    img.save(path)
    ck = checksum or hashlib.sha256(path.read_bytes()).hexdigest()
    image_id = f"{catalog_id[:8]}-{key}"
    session.execute(
        text(
            "INSERT INTO images (id, catalog_id, source_path, file_type, checksum,"
            " size_bytes, width, height, dates, metadata, status_id, processing_flags,"
            " created_at, updated_at) VALUES (:id, CAST(:c AS uuid), :p, 'image', :ck,"
            " :sz, :w, :h, '{}', '{}', 'active', '{}', NOW(), NOW())"
        ),
        {
            "id": image_id,
            "c": catalog_id,
            "p": str(path),
            "ck": ck,
            "sz": path.stat().st_size,
            "w": img.width,
            "h": img.height,
        },
    )
    session.commit()
    return image_id


def _load(path):
    from PIL import Image

    return visual.working_image(Image.open(path))


def _items():
    by = {i.key: i for i in synth.build(n_bases=2, seed=11)}
    return by


def _rows(session, catalog_id):
    return session.execute(
        text(
            "SELECT image_id_a, image_id_b, detection_meta FROM duplicate_candidates"
            " WHERE catalog_id = CAST(:c AS uuid) AND layer = 'variant'"
        ),
        {"c": catalog_id},
    ).fetchall()


def test_finds_kinds_and_stores_no_paths(db_session, catalog, tmp_path):
    items = _items()
    keys = [k for k in items if k.startswith("b0")] + ["n0-burst"]
    ids = {k: _add(db_session, catalog, tmp_path, k, items[k].img) for k in keys}

    result = run_variant_layer(catalog, db_session, load=_load)

    assert result["outcome"] == "done"
    assert result["fingerprinted"] == len(keys) and result["fingerprint_errors"] == 0
    rows = _rows(db_session, catalog)
    assert rows, "no variant pairs written"
    base = ids["b0"]
    linked = {r[0] if r[1] == base else r[1] for r in rows if base in (r[0], r[1])}
    # recall is 1.0 for these kinds on the synthetic set; colour and crop are lower
    assert {ids["b0-scale"], ids["b0-jpeg"], ids["b0-rot"]} <= linked
    assert all(ids["n0-burst"] not in (r[0], r[1]) for r in rows)
    for _, _, meta in rows:
        meta = meta if isinstance(meta, dict) else json.loads(meta)
        assert set(meta["kinds"]) <= set(visual.KINDS)
        assert (
            meta["original"] is None or meta["original"] in ids.values()
        )  # None: same size
        assert str(tmp_path) not in json.dumps(meta)


def test_resume_does_not_refingerprint_or_reverify(db_session, catalog, tmp_path):
    items = _items()
    for k in ("b0", "b0-scale", "b0-jpeg"):
        _add(db_session, catalog, tmp_path, k, items[k].img)
    # pairs are stored in id order; here the larger image has the larger id
    _add(db_session, catalog, tmp_path, "z1", items["b1"].img)
    _add(db_session, catalog, tmp_path, "a1", items["b1-scale"].img)
    first = run_variant_layer(catalog, db_session, load=_load)
    assert first["fingerprinted"] == 5 and first["verified"] >= 3

    again = run_variant_layer(catalog, db_session, load=_load)
    assert again["fingerprinted"] == 0
    assert again["checked"] == first["checked"] - first["verified"]  # only rejects redo
    assert len(_rows(db_session, catalog)) == first["verified"]


def test_changed_checksum_is_refingerprinted(db_session, catalog, tmp_path):
    items = _items()
    a = _add(db_session, catalog, tmp_path, "b0", items["b0"].img)
    _add(db_session, catalog, tmp_path, "b0-scale", items["b0-scale"].img)
    run_variant_layer(catalog, db_session, load=_load)
    db_session.execute(
        text("UPDATE images SET checksum = 'changed' WHERE id = :i"), {"i": a}
    )
    db_session.commit()
    assert run_variant_layer(catalog, db_session, load=_load)["fingerprinted"] == 1


def test_stop_then_resume(db_session, catalog, tmp_path):
    items = _items()
    for k in ("b0", "b0-scale", "b1", "b1-scale"):
        _add(db_session, catalog, tmp_path, k, items[k].img)
    calls = {"n": 0}

    def stop_after_two():
        calls["n"] += 1
        return calls["n"] >= 2

    part = run_variant_layer(
        catalog, db_session, load=_load, should_stop=stop_after_two
    )
    assert part["outcome"] == "stopped" and part["fingerprinted"] == 2
    rest = run_variant_layer(catalog, db_session, load=_load)
    assert rest["outcome"] == "done" and rest["fingerprinted"] == 2
    assert rest["verified"] >= 2


def test_suppressed_pair_is_not_resurfaced(db_session, catalog, tmp_path):
    items = _items()
    a = _add(db_session, catalog, tmp_path, "b0", items["b0"].img)
    b = _add(db_session, catalog, tmp_path, "b0-scale", items["b0-scale"].img)
    lo, hi = sorted((a, b))
    db_session.execute(
        text(
            "INSERT INTO suppression_pairs (id_a, id_b, decision, created_at)"
            " VALUES (:a, :b, 'not_duplicate', NOW())"
        ),
        {"a": lo, "b": hi},
    )
    db_session.commit()
    result = run_variant_layer(catalog, db_session, load=_load)
    assert result["checked"] == 0 and not _rows(db_session, catalog)


def test_unreadable_file_is_counted_not_fatal(db_session, catalog, tmp_path):
    items = _items()
    _add(db_session, catalog, tmp_path, "b0", items["b0"].img)
    bad = _add(db_session, catalog, tmp_path, "gone", items["b1"].img)
    (tmp_path / "gone.png").unlink()
    result = run_variant_layer(catalog, db_session, load=_load)
    assert result["outcome"] == "done" and result["fingerprint_errors"] == 1
    err = db_session.execute(
        text("SELECT error FROM image_fingerprints WHERE image_id = :i"), {"i": bad}
    ).scalar()
    assert err and err.startswith("FileNotFoundError")


def test_review_api_lists_and_decides_variant_pairs(db_session, catalog, tmp_path):
    from fastapi.testclient import TestClient

    from lumina.api.app import app
    from lumina.db import get_db

    items = _items()
    _add(db_session, catalog, tmp_path, "b0", items["b0"].img)
    _add(db_session, catalog, tmp_path, "b0-scale", items["b0-scale"].img)
    assert run_variant_layer(catalog, db_session, load=_load)["verified"] == 1

    app.dependency_overrides[get_db] = lambda: db_session
    try:
        client = TestClient(app)
        base = f"/api/catalogs/{catalog}/duplicates/candidates"
        listed = client.get(base, params={"layer": "variant"}).json()
        assert listed["total"] == 1
        cand = listed["candidates"][0]
        assert cand["layer"] == "variant"
        r = client.post(
            f"{base}/{cand['id']}/decide", json={"decision": "not_duplicate"}
        )
        assert r.status_code == 200, r.text
    finally:
        app.dependency_overrides.clear()

    # the owner's "not a duplicate" holds on the next run, even with the
    # candidate row gone
    for sql in (
        "DELETE FROM duplicate_decisions WHERE candidate_id IN (SELECT id FROM"
        " duplicate_candidates WHERE catalog_id = CAST(:c AS uuid))",
        "DELETE FROM duplicate_candidates WHERE catalog_id = CAST(:c AS uuid)",
    ):
        db_session.execute(text(sql), {"c": catalog})
    db_session.commit()
    again = run_variant_layer(catalog, db_session, load=_load)
    assert again["checked"] == 0 and not _rows(db_session, catalog)
