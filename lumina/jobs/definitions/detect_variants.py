"""Job: detect_variants — the same image changed (layer 'variant').

Resumable: fingerprints persist per image and checksum, and pairs already
written are skipped.  Progress is written at most every few seconds so a
watcher can tell a live job from a dead one.
"""

import time
from typing import Any, Dict, Optional

from ...analysis.dedup.layers.l6_variant import run_variant_layer
from ...db.connection import get_db_context
from ..background_jobs import should_stop_job, update_job_status

REPORT_EVERY_S = 5.0


def detect_variants_job(ctx: Any) -> Dict[str, Any]:
    last = {"t": 0.0, "phase": ""}

    def report(phase: str, current: int, total: Optional[int]) -> None:
        now = time.monotonic()
        if phase == last["phase"] and now - last["t"] < REPORT_EVERY_S:
            return
        last.update(t=now, phase=phase)
        update_job_status(
            ctx.job_id,
            "PROGRESS",
            progress={
                "phase": phase,
                "current": current,
                "total": total,
                "percent": int(current * 100 / total) if total else 0,
                "message": f"{phase}: {current:,}"
                + (f" of {total:,}" if total else ""),
            },
        )

    with get_db_context() as session:
        return run_variant_layer(
            str(ctx.catalog_id),
            session,
            report=report,
            should_stop=lambda: should_stop_job(ctx.job_id),
        )
