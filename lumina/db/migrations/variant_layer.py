"""Migration: 'variant' duplicate layer and per-image visual fingerprints."""

from sqlalchemy import text

CREATE_FINGERPRINTS = """
CREATE TABLE IF NOT EXISTS image_fingerprints (
    image_id TEXT PRIMARY KEY,
    catalog_id UUID NOT NULL,
    checksum TEXT,
    fingerprint JSONB,
    error TEXT,
    computed_at TIMESTAMP NOT NULL DEFAULT NOW()
)
"""

LAYERS = ("exact", "reimport", "format_variant", "preview", "near_duplicate", "variant")


def upgrade(engine):
    """Idempotent: widen the layer check and add image_fingerprints."""
    allowed = ",".join(f"'{x}'" for x in LAYERS)
    with engine.begin() as conn:
        conn.execute(
            text(
                "ALTER TABLE duplicate_candidates"
                " DROP CONSTRAINT IF EXISTS ck_candidate_layer"
            )
        )
        conn.execute(
            text(
                "ALTER TABLE duplicate_candidates ADD CONSTRAINT ck_candidate_layer"
                f" CHECK (layer IN ({allowed}))"
            )
        )
        conn.execute(text(CREATE_FINGERPRINTS))
        conn.execute(
            text(
                "CREATE INDEX IF NOT EXISTS idx_image_fingerprints_catalog"
                " ON image_fingerprints(catalog_id)"
            )
        )
