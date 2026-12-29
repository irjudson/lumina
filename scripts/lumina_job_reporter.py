#!/usr/bin/env python3
"""Start or attach to a lumina job, follow it, and report it to memento.

A scheduler (memento) runs this on the host where lumina's API answers.  It
uses only the standard library and never imports lumina.

Reporting: each poll posts the job's state to memento's work endpoint
(POST $MEMENTO_URL/api/work, bearer key from $MEMENTO_DAEMON_API_KEY or the
file named by $MEMENTO_DAEMON_API_KEY_FILE).  The detail line carries counts
only: never a path, a file name or a hash.  The key is never printed.

Exit codes: 0 done, 1 failed, 2 stalled (no lumina progress), 3 lumina
unreachable.  A stall or an unreachable API is reported to memento as
"failed" with a one-line reason.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from typing import Any, Callable, Dict, Optional

EXIT_OK, EXIT_FAILED, EXIT_STALLED, EXIT_UNREACHABLE = 0, 1, 2, 3
NET_ERRORS = (urllib.error.URLError, OSError, ValueError)


def http_json(
    method: str,
    url: str,
    body: Optional[Dict[str, Any]] = None,
    headers: Optional[Dict[str, str]] = None,
    timeout: float = 30,
) -> Any:
    if not url.startswith(("http://", "https://")):
        raise ValueError("only http(s) URLs")
    data = json.dumps(body).encode() if body is not None else None
    h = {"Content-Type": "application/json", **(headers or {})}
    req = urllib.request.Request(url, data=data, method=method, headers=h)
    with urllib.request.urlopen(
        req, timeout=timeout
    ) as r:  # nosec B310 - scheme checked
        raw = r.read().decode()
        return json.loads(raw) if raw else None


def read_key() -> Optional[str]:
    key = os.getenv("MEMENTO_DAEMON_API_KEY")
    if key:
        return key.strip()
    path = os.getenv("MEMENTO_DAEMON_API_KEY_FILE")
    if path:
        with open(os.path.expanduser(path)) as f:
            return f.read().strip()
    return None


def no_paths(text: str) -> str:
    return re.sub(r"(/|[A-Za-z]:\\)\S+", "<path>", text)[:200]


def counts_line(result: Dict[str, Any]) -> str:
    """'verified 12, rejected 300' from the numeric top-level fields of a result."""
    parts = []
    for k, v in result.items():
        if isinstance(v, bool) or not isinstance(v, (int, float)):
            continue
        parts.append(f"{k.replace('_', ' ')} {v:,}")
    return ", ".join(parts)[:200] or "done"


class Reporter:
    """Follows one job.  Network, clock and sleep are injectable for tests."""

    def __init__(
        self,
        lumina_url: str,
        memento_url: Optional[str],
        key: Optional[str],
        work_id: str,
        title: str,
        stall_s: float = 1800,
        poll_s: float = 30,
        every_s: int = 300,
        fetch: Callable[..., Any] = http_json,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
        log: Callable[[str], None] = lambda m: print(m, file=sys.stderr),
    ) -> None:
        self.lumina = lumina_url.rstrip("/")
        self.memento = memento_url.rstrip("/") if memento_url else None
        self.key = key
        self.work_id = work_id
        self.title = title
        self.stall_s = stall_s
        self.poll_s = poll_s
        self.every_s = every_s
        self.fetch = fetch
        self.sleep = sleep
        self.clock = clock
        self.log = log
        self.last_post = -1e18
        self.last_state = ""

    # memento ---------------------------------------------------------------
    def post(
        self,
        state: str,
        detail: str,
        progress: Optional[float] = None,
        force: bool = False,
    ) -> None:
        if not self.memento:
            return
        now = self.clock()
        if not force and state == self.last_state and now - self.last_post < 60:
            return
        body: Dict[str, Any] = {
            "id": self.work_id,
            "title": self.title,
            "project": "lumina",
            "state": state,
            "detail": no_paths(detail),
            "every_s": self.every_s,
        }
        if progress is not None:
            body["progress"] = round(max(0.0, min(1.0, progress)), 4)
        headers = {"Authorization": f"Bearer {self.key}"} if self.key else {}
        try:
            self.fetch("POST", f"{self.memento}/api/work", body, headers)
            self.last_post, self.last_state = now, state
        except NET_ERRORS as e:  # memento down must not stop the job
            self.log(f"memento report failed: {type(e).__name__}")

    # lumina ----------------------------------------------------------------
    def start(self, catalog_id: str, job_type: str, params: Dict[str, Any]) -> Dict:
        body = {
            "catalog_id": catalog_id,
            "job_type": job_type,
            "parameters": params,
            "job_source": "schedule",
            "priority": 10,
        }
        try:
            return self.fetch("POST", f"{self.lumina}/api/jobs/submit", body)
        except urllib.error.HTTPError as e:
            if e.code != 409:
                raise
        jobs = self.fetch(
            "GET", f"{self.lumina}/api/jobs/?catalog_id={catalog_id}&limit=50"
        )
        for j in jobs:
            if j.get("job_type") == job_type and j.get("status") in (
                "pending",
                "running",
            ):
                return j
        raise ValueError("409 but no active job found")

    def run(self, catalog_id: str, job_type: str, params: Dict[str, Any]) -> int:
        self.post("queued", "starting", force=True)
        try:
            job = self.start(catalog_id, job_type, params)
        except NET_ERRORS:
            self.post("failed", "lumina API unreachable", force=True)
            return EXIT_UNREACHABLE
        return self.follow(job)

    def follow(self, job: Dict[str, Any]) -> int:
        job_id = job["id"]
        last_change = self.clock()
        last_seen = json.dumps(job.get("progress"), sort_keys=True)
        while True:
            status = job.get("status")
            if status == "success":
                self.post("done", counts_line(job.get("result") or {}), 1.0, force=True)
                return EXIT_OK
            if status in ("failure", "cancelled"):
                state = "stopped" if "cancel" in (job.get("error") or "") else "failed"
                self.post(state, job.get("error") or "failed", force=True)
                return EXIT_FAILED
            p = job.get("progress") or {}
            frac = (p.get("current") or 0) / p["total"] if p.get("total") else None
            detail = p.get("message") or p.get("phase") or "running"
            self.post("running", detail, frac)
            seen = json.dumps(p, sort_keys=True)
            if seen != last_seen:
                last_seen, last_change = seen, self.clock()
            elif self.clock() - last_change >= self.stall_s:
                mins = int(self.stall_s // 60)
                self.post("failed", f"no lumina progress for {mins} min", force=True)
                return EXIT_STALLED
            self.sleep(self.poll_s)
            try:
                job = self.fetch("GET", f"{self.lumina}/api/jobs/{job_id}")
            except NET_ERRORS:
                if self.clock() - last_change >= self.stall_s:
                    self.post("failed", "lumina API unreachable", force=True)
                    return EXIT_UNREACHABLE


def main(argv: Optional[list] = None) -> int:
    ap = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    ap.add_argument("command", choices=["run"])
    ap.add_argument("--catalog", required=True, help="catalog id")
    ap.add_argument("--job-type", default="detect_variants")
    ap.add_argument("--params", default="{}", help="job parameters as JSON")
    ap.add_argument(
        "--lumina-url", default=os.getenv("LUMINA_URL", "http://127.0.0.1:8765")
    )
    ap.add_argument("--work-id", default=None, help="default: lumina:<job type>")
    ap.add_argument("--title", default="Duplicate finder")
    ap.add_argument("--stall-min", type=float, default=30)
    ap.add_argument("--poll-s", type=float, default=30)
    a = ap.parse_args(argv)
    r = Reporter(
        a.lumina_url,
        os.getenv("MEMENTO_URL"),
        read_key(),
        a.work_id or f"lumina:{a.job_type.replace('_', '-')}",
        a.title,
        stall_s=a.stall_min * 60,
        poll_s=a.poll_s,
    )
    return r.run(a.catalog, a.job_type, json.loads(a.params))


if __name__ == "__main__":
    sys.exit(main())
