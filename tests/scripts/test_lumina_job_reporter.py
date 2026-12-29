"""scripts/lumina_job_reporter.py: follow a lumina job, report to memento."""

import importlib.util
import io
import urllib.error
from pathlib import Path

import pytest


def _load():
    path = Path(__file__).parents[2] / "scripts" / "lumina_job_reporter.py"
    spec = importlib.util.spec_from_file_location("lumina_job_reporter", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


R = _load()


class Clock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t

    def sleep(self, s):
        self.t += s


def make(lumina_responses, stall_s=100.0, memento=True):
    clock = Clock()
    posts, logs = [], []

    def fetch(method, url, body=None, headers=None):
        if url.endswith("/api/work"):
            posts.append((body, headers))
            return None
        r = lumina_responses.pop(0)
        if isinstance(r, Exception):
            raise r
        return r

    rep = R.Reporter(
        "http://lumina",
        "http://memento:7474" if memento else None,
        "SECRET-KEY",
        "lumina:detect-variants",
        "Duplicate finder",
        stall_s=stall_s,
        poll_s=30,
        fetch=fetch,
        sleep=clock.sleep,
        clock=clock,
        log=logs.append,
    )
    return rep, posts, logs


def job(status, progress=None, **kw):
    return {
        "id": "j1",
        "job_type": "detect_variants",
        "status": status,
        "progress": progress or {},
        **kw,
    }


def test_done_reports_counts_and_key_in_header_only():
    rep, posts, logs = make(
        [
            job("running", {"phase": "fingerprint", "current": 0, "total": 10}),
            job(
                "running",
                {
                    "phase": "verify",
                    "current": 5,
                    "total": 10,
                    "message": "verify: 5 of 10",
                },
            ),
            job("success", result={"verified": 3, "rejected": 7, "outcome": "done"}),
        ]
    )
    assert rep.run("cat-1", "detect_variants", {}) == R.EXIT_OK
    states = [b["state"] for b, _ in posts]
    assert states[0] == "queued" and states[-1] == "done" and "running" in states
    last = posts[-1][0]
    assert last["id"] == "lumina:detect-variants" and last["project"] == "lumina"
    assert last["detail"] == "verified 3, rejected 7" and last["progress"] == 1.0
    assert all(h == {"Authorization": "Bearer SECRET-KEY"} for _, h in posts)
    assert all("SECRET" not in str(b) for b, _ in posts) and all(
        "SECRET" not in m for m in logs
    )
    running = [b for b, _ in posts if b["state"] == "running"]
    assert running[0]["every_s"] == 300 and 0 <= running[0]["progress"] <= 1


def test_failure_strips_paths():
    rep, posts, _ = make([job("failure", error="cannot open /host/x/IMG_1.jpg")])
    assert rep.run("c", "detect_variants", {}) == R.EXIT_FAILED
    assert posts[-1][0]["state"] == "failed"
    assert "/host" not in posts[-1][0]["detail"] and "<path>" in posts[-1][0]["detail"]


def test_cancel_is_stopped():
    rep, posts, _ = make([job("failure", error="Job cancelled by user")])
    assert rep.run("c", "detect_variants", {}) == R.EXIT_FAILED
    assert posts[-1][0]["state"] == "stopped"


def test_stall_posts_failed_and_exits_2():
    same = job("running", {"phase": "verify", "current": 1, "total": 9})
    rep, posts, _ = make([same] * 30, stall_s=100)
    assert rep.run("c", "detect_variants", {}) == R.EXIT_STALLED
    assert posts[-1][0] == {
        **posts[-1][0],
        "state": "failed",
        "detail": "no lumina progress for 1 min",
    }


def test_unreachable_posts_failed_and_exits_3():
    rep, posts, _ = make([urllib.error.URLError("refused")])
    assert rep.run("c", "detect_variants", {}) == R.EXIT_UNREACHABLE
    assert (
        posts[-1][0]["state"] == "failed"
        and posts[-1][0]["detail"] == "lumina API unreachable"
    )


def test_409_attaches_to_the_active_job():
    conflict = urllib.error.HTTPError("u", 409, "busy", {}, io.BytesIO(b""))
    rep, posts, _ = make(
        [
            conflict,
            [job("success", result={}), {**job("running"), "id": "j2"}],
            {**job("success", result={"verified": 1}), "id": "j2"},
        ]
    )
    assert rep.run("c", "detect_variants", {}) == R.EXIT_OK


def test_memento_down_does_not_stop_the_job():
    clock = Clock()
    seq = [
        job("running", {"current": 1, "total": 2}),
        job("success", result={"verified": 1}),
    ]

    def fetch(method, url, body=None, headers=None):
        if url.endswith("/api/work"):
            raise urllib.error.URLError("down")
        return seq.pop(0)

    logs = []
    rep = R.Reporter(
        "http://l",
        "http://m",
        None,
        "id",
        "t",
        fetch=fetch,
        sleep=clock.sleep,
        clock=clock,
        log=logs.append,
    )
    assert rep.run("c", "detect_variants", {}) == R.EXIT_OK
    assert logs and all("URLError" in m for m in logs)


def test_key_from_file(tmp_path, monkeypatch):
    monkeypatch.delenv("MEMENTO_DAEMON_API_KEY", raising=False)
    f = tmp_path / "k"
    f.write_text("from-file\n")
    monkeypatch.setenv("MEMENTO_DAEMON_API_KEY_FILE", str(f))
    assert R.read_key() == "from-file"


@pytest.mark.parametrize(
    "result,line", [({"a": 1, "b": "x", "c": True}, "a 1"), ({}, "done")]
)
def test_counts_line(result, line):
    assert R.counts_line(result) == line
