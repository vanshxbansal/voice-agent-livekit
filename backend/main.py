"""Backend API: agent configs, call lifecycle, operator tokens, LiveKit webhooks and the
internal API used by the agent worker."""

import json
import logging
import secrets
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Annotated
from uuid import UUID, uuid4

from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.staticfiles import StaticFiles
from livekit import api
from psycopg import AsyncConnection
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

from backend import models as m
from backend import tokens
from backend.config import Settings
from backend.queue import ENQUEUE_SQL

log = logging.getLogger("api")
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")

WEB_DIR = Path(__file__).resolve().parent.parent / "web"

# The agent normally ends the call itself, after sending its last lines. If only LiveKit reports
# the end (agent crashed, say), wait before checking in case the last lines are still on the way.
FALLBACK_DELAY_S = 20


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings = Settings.from_env()
    app.state.settings = settings
    app.state.webhooks = api.WebhookReceiver(
        api.TokenVerifier(settings.livekit_api_key, settings.livekit_api_secret)
    )
    pool = AsyncConnectionPool(
        settings.database_url, min_size=1, max_size=10, open=False, kwargs={"row_factory": dict_row}
    )
    async with (
        pool,
        api.LiveKitAPI(
            settings.livekit_url, settings.livekit_api_key, settings.livekit_api_secret
        ) as lk,
    ):
        app.state.pool = pool
        app.state.lk = lk
        yield


app = FastAPI(title="Operator-guided voice agent", lifespan=lifespan)


async def get_conn(request: Request):
    # The pool commits when the request succeeds and rolls back if it raises.
    async with request.app.state.pool.connection() as conn:
        yield conn


Conn = Annotated[AsyncConnection, Depends(get_conn)]


def get_settings(request: Request) -> Settings:
    return request.app.state.settings


Config = Annotated[Settings, Depends(get_settings)]


def _matches(given: str | None, expected: str) -> bool:
    return secrets.compare_digest((given or "").encode(), expected.encode())


def require_operator(settings: Config, x_operator_key: Annotated[str | None, Header()] = None):
    if not _matches(x_operator_key, settings.operator_key):
        raise HTTPException(401, "invalid operator key")


def require_internal(settings: Config, x_internal_token: Annotated[str | None, Header()] = None):
    if not _matches(x_internal_token, settings.internal_token):
        raise HTTPException(401, "invalid internal token")


async def fetch_one(conn: AsyncConnection, sql: str, params=()) -> dict | None:
    return await (await conn.execute(sql, params)).fetchone()


async def fetch_all(conn: AsyncConnection, sql: str, params=()) -> list[dict]:
    return await (await conn.execute(sql, params)).fetchall()


@app.get("/healthz")
async def healthz(conn: Conn):
    await conn.execute("SELECT 1")
    return {"ok": True}


# --- Agents ------------------------------------------------------------------


@app.post("/agents", response_model=m.AgentOut, status_code=201)
async def create_agent(body: m.AgentCreate, conn: Conn):
    return await fetch_one(
        conn,
        """INSERT INTO agents (name, system_prompt, voice, model)
           VALUES (%(name)s, %(system_prompt)s, %(voice)s, %(model)s) RETURNING *""",
        body.model_dump(),
    )


@app.get("/agents", response_model=list[m.AgentSummary])
async def list_agents(conn: Conn):
    return await fetch_all(conn, "SELECT id, name FROM agents ORDER BY created_at")


@app.get("/agents/{agent_id}", response_model=m.AgentOut)
async def get_agent(agent_id: UUID, conn: Conn):
    row = await fetch_one(conn, "SELECT * FROM agents WHERE id = %s", (agent_id,))
    if row is None:
        raise HTTPException(404, "agent not found")
    return row


# --- Calls -------------------------------------------------------------------


@app.post("/calls", response_model=m.CallCreated, status_code=201)
async def create_call(body: m.CallCreate, request: Request, settings: Config):
    call_id = uuid4()
    room = f"call-{call_id}"
    identity = f"{tokens.CUSTOMER_PREFIX}{uuid4().hex[:8]}"
    pool = request.app.state.pool

    # Commit the row before creating the room: the agent may ask for its config immediately.
    async with pool.connection() as conn:
        if await fetch_one(conn, "SELECT 1 FROM agents WHERE id = %s", (body.agent_id,)) is None:
            raise HTTPException(404, "agent not found")
        await conn.execute(
            """INSERT INTO calls (id, agent_id, room_name, customer_identity)
               VALUES (%s, %s, %s, %s)""",
            (call_id, body.agent_id, room, identity),
        )

    # One request creates the room and dispatches the named agent to it. The metadata carries
    # only the call id. The worker uses it to fetch the config from this API.
    try:
        await request.app.state.lk.room.create_room(
            api.CreateRoomRequest(
                name=room,
                empty_timeout=60,
                departure_timeout=10,
                agents=[
                    api.RoomAgentDispatch(
                        agent_name=tokens.AGENT_NAME,
                        metadata=json.dumps({"call_id": str(call_id)}),
                    )
                ],
            )
        )
    except Exception as exc:
        log.exception("call=%s could not create room", call_id)
        async with pool.connection() as conn:
            await conn.execute(
                """UPDATE calls SET status = 'failed', ended_at = now(),
                          end_reason = 'could not create room' WHERE id = %s""",
                (call_id,),
            )
        raise HTTPException(502, "could not create the LiveKit room") from exc

    return m.CallCreated(
        call_id=call_id,
        room=room,
        url=settings.livekit_public_url,
        token=tokens.customer_token(settings, room, identity),
    )


@app.get("/calls", response_model=list[m.CallSummary], dependencies=[Depends(require_operator)])
async def list_active_calls(conn: Conn):
    return await fetch_all(
        conn,
        """SELECT c.id, a.name AS agent_name, c.status, c.customer_joined_at
             FROM calls c JOIN agents a ON a.id = c.agent_id
            WHERE c.status = 'active' ORDER BY c.created_at DESC LIMIT 50""",
    )


@app.get("/calls/{call_id}", response_model=m.CallOut)
async def get_call(call_id: UUID, conn: Conn):
    call = await fetch_one(conn, "SELECT * FROM calls WHERE id = %s", (call_id,))
    if call is None:
        raise HTTPException(404, "call not found")

    transcript = None
    if call["status"] in ("ended", "failed"):
        joined = call["customer_joined_at"]
        rows = await fetch_all(
            conn,
            """SELECT speaker, text, started_at, ended_at, interrupted
                 FROM transcript_segments WHERE call_id = %s ORDER BY started_at, id""",
            (call_id,),
        )
        transcript = [
            m.SegmentOut(
                **row,
                offset_s=round((row["started_at"] - joined).total_seconds(), 3) if joined else None,
            )
            for row in rows
        ]

    compliance = None
    job = await fetch_one(
        conn,
        "SELECT status, attempts, last_error FROM compliance_jobs WHERE call_id = %s",
        (call_id,),
    )
    if job is not None:
        results = await fetch_all(
            conn,
            """SELECT rule, passed, offending_line, details
                 FROM compliance_results WHERE call_id = %s ORDER BY rule""",
            (call_id,),
        )
        compliance = m.ComplianceOut(**job, results=results)

    return m.CallOut(**call, transcript=transcript, compliance=compliance)


# --- Operator (needs the operator key) ----------------------------------------


async def _active_room(conn: AsyncConnection, call_id: UUID) -> str:
    call = await fetch_one(conn, "SELECT status, room_name FROM calls WHERE id = %s", (call_id,))
    if call is None:
        raise HTTPException(404, "call not found")
    if call["status"] != "active":
        raise HTTPException(409, f"call is {call['status']}, not active")
    return call["room_name"]


@app.post(
    "/calls/{call_id}/operator-token",
    response_model=m.RoomToken,
    dependencies=[Depends(require_operator)],
)
async def create_operator_token(call_id: UUID, conn: Conn, settings: Config):
    identity, token = tokens.operator_token(settings, await _active_room(conn, call_id))
    return m.RoomToken(url=settings.livekit_public_url, identity=identity, token=token)


@app.post(
    "/calls/{call_id}/takeover-token",
    response_model=m.RoomToken,
    dependencies=[Depends(require_operator)],
)
async def create_takeover_token(call_id: UUID, conn: Conn, settings: Config):
    identity, token = tokens.takeover_token(settings, await _active_room(conn, call_id))
    return m.RoomToken(url=settings.livekit_public_url, identity=identity, token=token)


# --- Call lifecycle ------------------------------------------------------------
# The agent and the LiveKit webhooks both report joins and ends. Either can be late, repeated or
# missing, so both use these idempotent functions.


async def mark_joined(conn: AsyncConnection, call_id: UUID, joined_at: datetime) -> None:
    # Both sources send LiveKit's own joined_at_ms, and the first one saved wins.
    await conn.execute(
        """UPDATE calls
              SET customer_joined_at = COALESCE(customer_joined_at, %s),
                  status = CASE WHEN status = 'created' THEN 'active' ELSE status END
            WHERE id = %s""",
        (joined_at, call_id),
    )


async def end_call(conn: AsyncConnection, call_id: UUID, reason: str, delay_s: int) -> None:
    """End the call and queue its compliance job in one transaction."""
    await conn.execute(
        """UPDATE calls SET status = 'ended', ended_at = now(), end_reason = %s
            WHERE id = %s AND status IN ('created', 'active')""",
        (reason, call_id),
    )
    call = await fetch_one(
        conn, "SELECT status, customer_joined_at FROM calls WHERE id = %s", (call_id,)
    )
    # If the customer never joined, there was no call to check.
    if call and call["status"] == "ended" and call["customer_joined_at"]:
        await conn.execute(ENQUEUE_SQL, {"call_id": call_id, "delay": delay_s})


@app.post("/webhooks/livekit", include_in_schema=False)
async def livekit_webhook(
    request: Request, conn: Conn, authorization: Annotated[str | None, Header()] = None
):
    body = (await request.body()).decode()
    try:
        # Checks the signature with our API secret and the body against the signed hash.
        event = request.app.state.webhooks.receive(body, authorization or "")
    except Exception as exc:
        raise HTTPException(401, "invalid webhook signature") from exc

    call = await fetch_one(
        conn,
        "SELECT id, customer_identity FROM calls WHERE room_name = %s",
        (event.room.name,),
    )
    if call is None:
        return {"ok": True}

    is_customer = event.participant.identity == call["customer_identity"]
    if event.event == "participant_joined" and is_customer:
        joined_ms = event.participant.joined_at_ms or event.participant.joined_at * 1000
        joined_at = datetime.fromtimestamp(joined_ms / 1000, timezone.utc)
        await mark_joined(conn, call["id"], joined_at)
    elif event.event == "participant_left" and is_customer:
        await end_call(conn, call["id"], "customer left", FALLBACK_DELAY_S)
        # LiveKit keeps a room open while a hidden operator is in it, so close it here.
        try:
            await request.app.state.lk.room.delete_room(
                api.DeleteRoomRequest(room=event.room.name)
            )
        except Exception as exc:  # usually already deleted by the agent
            log.info("call=%s room not deleted: %s", call["id"], exc)
    elif event.event == "room_finished":
        await end_call(conn, call["id"], "room finished", FALLBACK_DELAY_S)
    return {"ok": True}


# --- Internal API for the agent worker -----------------------------------------

INTERNAL = {"dependencies": [Depends(require_internal)], "include_in_schema": False}


@app.get("/internal/calls/{call_id}/config", response_model=m.CallConfig, **INTERNAL)
async def get_call_config(call_id: UUID, conn: Conn):
    row = await fetch_one(
        conn,
        """SELECT c.id AS call_id, c.room_name, c.customer_identity,
                  a.name AS agent_name, a.system_prompt, a.voice, a.model
             FROM calls c JOIN agents a ON a.id = c.agent_id WHERE c.id = %s""",
        (call_id,),
    )
    if row is None:
        raise HTTPException(404, "call not found")
    return row


@app.post("/internal/calls/{call_id}/joined", status_code=204, **INTERNAL)
async def customer_joined(call_id: UUID, body: m.CustomerJoined, conn: Conn):
    await mark_joined(conn, call_id, body.joined_at)


@app.post("/internal/calls/{call_id}/segments", status_code=204, **INTERNAL)
async def add_segment(call_id: UUID, body: m.SegmentIn, conn: Conn):
    # DO NOTHING: segments never change after they are committed, so a re-send is a no-op.
    await conn.execute(
        """INSERT INTO transcript_segments
               (call_id, id, speaker, text, started_at, ended_at, interrupted)
           VALUES (%(call_id)s, %(id)s, %(speaker)s, %(text)s, %(started_at)s, %(ended_at)s,
                   %(interrupted)s)
           ON CONFLICT (call_id, id) DO NOTHING""",
        {"call_id": call_id, **body.model_dump()},
    )


@app.post("/internal/calls/{call_id}/latency", status_code=204, **INTERNAL)
async def add_latency(call_id: UUID, body: m.TurnLatencyIn, conn: Conn):
    await conn.execute(
        """INSERT INTO turn_latencies
               (call_id, turn_id, user_stopped_at, stt_final_at, llm_started_at,
                llm_first_token_at, tts_first_audio_at, audio_published_at)
           VALUES (%(call_id)s, %(turn_id)s, %(user_stopped_at)s, %(stt_final_at)s,
                   %(llm_started_at)s, %(llm_first_token_at)s, %(tts_first_audio_at)s,
                   %(audio_published_at)s)
           ON CONFLICT (call_id, turn_id) DO NOTHING""",
        {"call_id": call_id, **body.model_dump()},
    )


@app.post("/internal/calls/{call_id}/complete", status_code=204, **INTERNAL)
async def complete_call(call_id: UUID, body: m.CallComplete, conn: Conn):
    # The agent calls this after sending every line, so the check can run right away.
    await end_call(conn, call_id, body.reason, 0)


class WebFiles(StaticFiles):
    """Serves the pages and makes browsers check for a newer copy on every load. The ETag
    keeps that check cheap: an unchanged file comes back as a small 304."""

    async def get_response(self, path, scope):
        response = await super().get_response(path, scope)
        response.headers["Cache-Control"] = "no-cache"
        return response


app.mount("/", WebFiles(directory=WEB_DIR, html=True), name="web")
