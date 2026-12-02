"""Postgres job queue for compliance checks.

Why retries cannot duplicate or corrupt results:
  * One job per call        -> compliance_jobs.call_id is the primary key.
  * One worker per job      -> FOR UPDATE SKIP LOCKED.
  * A dead worker's job     -> its lease (locked_until) expires and it can be claimed again.
  * A slow, stale worker    -> each claim sets a new lease_token; writes need the current one.
  * One result per rule     -> PRIMARY KEY (call_id, rule) with an upsert.
"""

from dataclasses import dataclass
from uuid import UUID

from psycopg import Connection
from psycopg.types.json import Jsonb

from backend.compliance import RuleResult

LEASE_SECONDS = 90  # must be longer than the LLM timeout in worker.py


class LeaseLost(Exception):
    """Another worker owns this job now, so this worker must stop without writing."""


@dataclass(frozen=True)
class Job:
    call_id: UUID
    lease_token: UUID
    attempts: int
    max_attempts: int


# Used by the API inside the transaction that ends the call, so a call cannot end without its job.
# If a job is already queued, it only moves earlier. A finished or running job is left alone.
ENQUEUE_SQL = """
INSERT INTO compliance_jobs (call_id, run_after)
VALUES (%(call_id)s, now() + make_interval(secs => %(delay)s))
ON CONFLICT (call_id) DO UPDATE
   SET run_after = LEAST(compliance_jobs.run_after, EXCLUDED.run_after), updated_at = now()
 WHERE compliance_jobs.status = 'pending' AND compliance_jobs.attempts = 0
"""


def claim(conn: Connection) -> Job | None:
    with conn.transaction():
        # A worker that died on its last attempt leaves a job no one may claim. Close it.
        conn.execute(
            """UPDATE compliance_jobs
                  SET status = 'failed', lease_token = NULL, locked_until = NULL, updated_at = now(),
                      last_error = 'worker stopped during the last attempt'
                WHERE status = 'processing' AND locked_until < now() AND attempts >= max_attempts"""
        )
        row = conn.execute(
            """UPDATE compliance_jobs
                  SET status = 'processing', attempts = attempts + 1, updated_at = now(),
                      lease_token = gen_random_uuid(),
                      locked_until = now() + make_interval(secs => %s)
                WHERE call_id = (
                    SELECT call_id FROM compliance_jobs
                     WHERE (status = 'pending' AND run_after <= now())
                        OR (status = 'processing' AND locked_until < now())
                     ORDER BY run_after
                     LIMIT 1
                       FOR UPDATE SKIP LOCKED)
            RETURNING call_id, lease_token, attempts, max_attempts""",
            (LEASE_SECONDS,),
        ).fetchone()
    return Job(*row) if row else None


def _require_lease(conn: Connection, job: Job) -> None:
    """Lock the job row and confirm we still own it. Call inside a transaction."""
    row = conn.execute(
        """SELECT 1 FROM compliance_jobs
            WHERE call_id = %s AND lease_token = %s AND status = 'processing'
              FOR UPDATE""",
        (job.call_id, job.lease_token),
    ).fetchone()
    if row is None:
        raise LeaseLost(str(job.call_id))


def save_result(conn: Connection, job: Job, result: RuleResult) -> None:
    with conn.transaction():
        _require_lease(conn, job)
        conn.execute(
            """INSERT INTO compliance_results (call_id, rule, passed, offending_line, details)
               VALUES (%s, %s, %s, %s, %s)
               ON CONFLICT (call_id, rule) DO UPDATE
                  SET passed = EXCLUDED.passed, offending_line = EXCLUDED.offending_line,
                      details = EXCLUDED.details, checked_at = now()""",
            (
                job.call_id,
                result.rule,
                result.passed,
                result.offending_line,
                Jsonb(result.details),
            ),
        )


def mark_done(conn: Connection, job: Job) -> None:
    with conn.transaction():
        _require_lease(conn, job)
        conn.execute(
            """UPDATE compliance_jobs
                  SET status = 'done', lease_token = NULL, locked_until = NULL,
                      last_error = NULL, updated_at = now()
                WHERE call_id = %s""",
            (job.call_id,),
        )


def mark_error(conn: Connection, job: Job, error: str) -> str:
    """Retry with exponential backoff (5s, 10s, 20s), or fail once attempts run out."""
    status = "failed" if job.attempts >= job.max_attempts else "pending"
    with conn.transaction():
        _require_lease(conn, job)
        conn.execute(
            """UPDATE compliance_jobs
                  SET status = %s, run_after = now() + make_interval(secs => %s),
                      lease_token = NULL, locked_until = NULL, last_error = %s, updated_at = now()
                WHERE call_id = %s""",
            (status, 5 * 2 ** (job.attempts - 1), error[:500], job.call_id),
        )
    return status
