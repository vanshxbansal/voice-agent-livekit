"""Queue tests against a real Postgres. Run them with ./scripts/test.sh."""

import os
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import psycopg
import pytest

from backend import queue, worker
from backend.compliance import RuleResult
from shared.disclosure import DISCLOSURE_LINE

URL = os.environ.get("TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(not URL, reason="TEST_DATABASE_URL is not set")
SCHEMA = (Path(__file__).parent.parent / "db" / "schema.sql").read_text()


@pytest.fixture
def connect():
    """Each test gets its own schema, so it never touches other data."""
    schema = f"test_{uuid.uuid4().hex}"
    connections = []

    def _connect():
        conn = psycopg.connect(URL, autocommit=True, options=f"-c search_path={schema},public")
        connections.append(conn)
        return conn

    admin = psycopg.connect(URL, autocommit=True)
    admin.execute(f'CREATE SCHEMA "{schema}"')
    _connect().execute(SCHEMA)
    yield _connect
    for conn in connections:
        conn.close()
    admin.execute(f'DROP SCHEMA "{schema}" CASCADE')
    admin.close()


def make_call(conn, delay=0):
    joined = datetime.now(timezone.utc) - timedelta(minutes=1)
    agent_id = conn.execute(
        "INSERT INTO agents (name, system_prompt, voice, model) VALUES ('a','p','v','m') RETURNING id"
    ).fetchone()[0]
    call_id = uuid.uuid4()
    conn.execute(
        """INSERT INTO calls (id, agent_id, room_name, customer_identity, status, customer_joined_at)
           VALUES (%s, %s, %s, 'customer-1', 'ended', %s)""",
        (call_id, agent_id, f"call-{call_id}", joined),
    )
    conn.execute(
        """INSERT INTO transcript_segments (call_id, id, speaker, text, started_at, ended_at)
           VALUES (%s, 'a1', 'agent', %s, %s, %s)""",
        (call_id, DISCLOSURE_LINE, joined + timedelta(seconds=1), joined + timedelta(seconds=3)),
    )
    enqueue(conn, call_id, delay)
    return call_id


def enqueue(conn, call_id, delay=0):
    conn.execute(queue.ENQUEUE_SQL, {"call_id": call_id, "delay": delay})


def job_row(conn, call_id):
    return conn.execute(
        "SELECT status, attempts FROM compliance_jobs WHERE call_id = %s", (call_id,)
    ).fetchone()


def expire_lease(conn):
    conn.execute("UPDATE compliance_jobs SET locked_until = now() - interval '1 second'")


def llm(*responses):
    """A fake LLM API that returns these responses in order."""
    remaining = list(responses)
    return httpx.Client(transport=httpx.MockTransport(lambda request: remaining.pop(0)))


def llm_ok():
    content = '{"passed": true, "offending_index": null, "reason": "ok"}'
    return httpx.Response(200, json={"choices": [{"message": {"content": content}}]})


def test_enqueue_is_idempotent_and_only_moves_a_job_earlier(connect):
    conn = connect()
    call_id = make_call(conn, delay=60)
    assert queue.claim(conn) is None  # not due yet
    enqueue(conn, call_id, delay=0)
    enqueue(conn, call_id, delay=60)
    assert conn.execute("SELECT count(*) FROM compliance_jobs").fetchone()[0] == 1
    assert queue.claim(conn).call_id == call_id


def test_two_workers_never_get_the_same_job(connect):
    a, b = connect(), connect()
    make_call(a)
    with a.transaction():
        assert queue.claim(a) is not None
        assert queue.claim(b) is None  # skipped while locked
    assert queue.claim(b) is None  # and while leased


def test_crashed_worker_job_is_reclaimed_and_the_old_worker_cannot_write(connect):
    a, b = connect(), connect()
    call_id = make_call(a)
    old = queue.claim(a)
    expire_lease(a)
    new = queue.claim(b)
    assert new.call_id == call_id and new.attempts == 2

    result = RuleResult("recording_disclosure", True)
    for write in (
        lambda: queue.save_result(a, old, result),
        lambda: queue.mark_done(a, old),
        lambda: queue.mark_error(a, old, "late"),
    ):
        with pytest.raises(queue.LeaseLost):
            write()
    assert a.execute("SELECT count(*) FROM compliance_results").fetchone()[0] == 0
    assert job_row(b, call_id) == ("processing", 2)


def test_crash_on_the_last_attempt_ends_as_failed(connect):
    conn = connect()
    call_id = make_call(conn)
    conn.execute("UPDATE compliance_jobs SET max_attempts = 1")
    queue.claim(conn)
    expire_lease(conn)
    assert queue.claim(conn) is None
    assert job_row(conn, call_id) == ("failed", 1)


def test_retry_after_an_llm_failure_does_not_duplicate_results(connect, monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", "test")
    conn = connect()
    call_id = make_call(conn)
    with llm(httpx.Response(503), llm_ok()) as client:
        assert worker.run_once(conn, client)
        assert job_row(conn, call_id) == ("pending", 1)
        # The timestamp result is saved even though the LLM failed.
        rules = conn.execute("SELECT rule, passed FROM compliance_results").fetchall()
        assert rules == [("recording_disclosure", True)]

        assert not worker.run_once(conn, client)  # backing off
        conn.execute("UPDATE compliance_jobs SET run_after = now()")
        assert worker.run_once(conn, client)
    assert job_row(conn, call_id) == ("done", 2)
    rules = conn.execute("SELECT rule FROM compliance_results ORDER BY rule").fetchall()
    assert rules == [("no_refund_promise",), ("recording_disclosure",)]


def test_job_fails_after_max_attempts(connect, monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", "test")
    conn = connect()
    call_id = make_call(conn)
    with llm(*[httpx.Response(500)] * 4) as client:
        for _ in range(4):
            conn.execute("UPDATE compliance_jobs SET run_after = now()")
            worker.run_once(conn, client)
        assert not worker.run_once(conn, client)
    assert job_row(conn, call_id) == ("failed", 4)
    enqueue(conn, call_id)  # a late webhook must not restart it
    assert job_row(conn, call_id) == ("failed", 4)
