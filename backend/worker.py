"""Compliance worker: claims jobs from Postgres and runs both rules. Safe to run several."""

import logging
import os
import signal
import threading

import httpx
import psycopg

from backend import queue
from backend.compliance import Segment, check_no_refund_promise, check_recording_disclosure

log = logging.getLogger("compliance-worker")
POLL_SECONDS = 1.0
LLM_TIMEOUT = httpx.Timeout(30.0, connect=5.0)


def process(conn: psycopg.Connection, job: queue.Job, client: httpx.Client) -> None:
    joined_at = conn.execute(
        "SELECT customer_joined_at FROM calls WHERE id = %s", (job.call_id,)
    ).fetchone()[0]
    rows = conn.execute(
        """SELECT id, speaker, text, started_at, ended_at FROM transcript_segments
            WHERE call_id = %s ORDER BY started_at, id""",
        (job.call_id,),
    ).fetchall()
    segments = [Segment(*row) for row in rows]

    # Each result is saved on its own, so an LLM outage does not hide the timestamp result.
    queue.save_result(conn, job, check_recording_disclosure(segments, joined_at))
    refund = check_no_refund_promise(
        segments,
        api_key=os.environ.get("GROQ_API_KEY", ""),
        model=os.environ.get("COMPLIANCE_MODEL", "openai/gpt-oss-120b"),
        client=client,
    )
    queue.save_result(conn, job, refund)
    queue.mark_done(conn, job)


def run_once(conn: psycopg.Connection, client: httpx.Client) -> bool:
    """Process one job. Returns False if none was ready."""
    job = queue.claim(conn)
    if job is None:
        return False
    log.info("call=%s attempt=%d/%d started", job.call_id, job.attempts, job.max_attempts)
    try:
        process(conn, job, client)
        log.info("call=%s done", job.call_id)
    except queue.LeaseLost:
        log.warning("call=%s lease lost, another worker has it", job.call_id)
    except psycopg.OperationalError:
        raise  # database connection problem: reconnect, and the lease expiry retries the job
    except Exception as exc:
        log.exception("call=%s attempt failed", job.call_id)
        try:
            status = queue.mark_error(conn, job, f"{type(exc).__name__}: {exc}")
            log.info("call=%s now %s", job.call_id, status)
        except queue.LeaseLost:
            log.warning("call=%s lease lost while recording the error", job.call_id)
    return True


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    stop = threading.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.set())

    with httpx.Client(timeout=LLM_TIMEOUT) as client:
        while not stop.is_set():
            try:
                # autocommit: transactions are only the explicit, short ones in queue.py, so
                # none stays open during an LLM call.
                with psycopg.connect(os.environ["DATABASE_URL"], autocommit=True) as conn:
                    log.info("connected, waiting for jobs")
                    while not stop.is_set():
                        if not run_once(conn, client):
                            stop.wait(POLL_SECONDS)
            except psycopg.OperationalError as exc:
                log.error("database unavailable, retrying: %s", exc)
                stop.wait(2.0)


if __name__ == "__main__":
    main()
