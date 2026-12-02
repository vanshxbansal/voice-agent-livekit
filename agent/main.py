"""Voice agent worker.

The worker registers with LiveKit as "support-agent". POST /calls creates a room with a dispatch
for that name, and LiveKit offers the job to a registered worker. Each job runs in its own
process, so one crashed call does not take down the others.
"""

import asyncio
import json
import logging
import time
from collections.abc import AsyncIterable

from livekit import api, rtc
from livekit.agents import (
    Agent,
    AgentServer,
    AgentSession,
    JobContext,
    ModelSettings,
    StopResponse,
    cli,
    inference,
    llm,
    room_io,
)
from livekit.plugins import cartesia, deepgram, groq

from agent.backend_client import BackendClient, CallConfig
from agent.guidance import VOICE_RULES, OperatorMessage, Whisper, WhisperBox, guard_sentences
from agent.latency import Turn, TurnTimer, iso
from shared.disclosure import DISCLOSURE_LINE, find_disclosure

log = logging.getLogger("agent")

OPERATOR_TOPIC = "operator.command"
STATUS_TOPIC = "operator.status"
SUPPORT_PREFIX = "support-"
TAKEOVER_JOIN_TIMEOUT = 15.0


class SupportAgent(Agent):
    def __init__(self, config: CallConfig, backend: BackendClient) -> None:
        super().__init__(instructions=config.system_prompt + VOICE_RULES)
        self.config = config
        self.backend = backend
        self.whispers = WhisperBox()
        self.timer = TurnTimer(self._report_turn)
        self.disclosed = False
        self.taken_over = False

    def _report_turn(self, turn: Turn) -> None:
        self.backend.send("/latency", turn.payload())

    async def on_enter(self) -> None:
        # Scripted, so the disclosure does not depend on the LLM. Still interruptible.
        self.session.say(
            f"{DISCLOSURE_LINE} Thanks for calling {self.config.agent_name}. How can I help?"
        )

    async def on_user_turn_completed(
        self, turn_ctx: llm.ChatContext, new_message: llm.ChatMessage
    ) -> None:
        if self.taken_over:
            # StopResponse prevents a reply, but it also drops the message. Keep it in the
            # agent's memory and the transcript ourselves.
            ctx = self.chat_ctx.copy()
            ctx.items.append(new_message)
            await self.update_chat_ctx(ctx)
            self.save_message(new_message)
            raise StopResponse()
        self.timer.start_turn(new_message.id, new_message.metrics.get("stopped_speaking_at"))

    async def llm_node(
        self, chat_ctx: llm.ChatContext, tools: list[llm.Tool], model_settings: ModelSettings
    ) -> AsyncIterable[str]:
        if self.taken_over:  # a reply that was already starting when the takeover began
            return
        turn = self.timer.current
        if turn:
            turn.mark("llm_started_at")

        # Guidance goes into a copy used for this request only, so it never enters the history.
        ctx = chat_ctx.copy()
        if guidance := self.whispers.begin_reply():
            ctx.add_message(role="system", content=guidance)

        async def tokens() -> AsyncIterable[str]:
            async for chunk in Agent.default.llm_node(self, ctx, tools, model_settings):
                if isinstance(chunk, str):
                    text = chunk
                elif isinstance(chunk, llm.ChatChunk) and chunk.delta:
                    text = chunk.delta.content
                else:
                    text = None
                if text:
                    if turn:
                        turn.mark("llm_first_token_at")
                    yield text

        # If the customer talked over the greeting before the disclosure, say it first now.
        if not self.disclosed:
            yield DISCLOSURE_LINE + " "
        async for sentence in guard_sentences(tokens()):
            yield sentence

    async def tts_node(
        self, text: AsyncIterable[str], model_settings: ModelSettings
    ) -> AsyncIterable[rtc.AudioFrame]:
        turn = self.timer.current
        async for frame in Agent.default.tts_node(self, text, model_settings):
            # Without an LLM token, this is scripted audio and not part of a timed turn.
            if turn and turn.llm_first_token_at is not None:
                turn.mark("tts_first_audio_at")
            yield frame

    def save_message(self, message: llm.ChatMessage) -> None:
        """Save one transcript line. For agent messages LiveKit has already cut the text to
        what was played, so this saves exactly what the customer heard."""
        text = (message.text_content or "").strip()
        if not text:
            return
        # created_at is when the reply began processing. The 30-second rule needs audio times.
        started = message.metrics.get("started_speaking_at") or message.created_at
        ended = message.metrics.get("stopped_speaking_at") or time.time()
        self.backend.send(
            "/segments",
            {
                "id": message.id,
                "speaker": "agent" if message.role == "assistant" else "user",
                "text": text,
                "started_at": iso(started),
                "ended_at": iso(max(started, ended)),
                "interrupted": message.interrupted,
            },
        )


class OperatorControl:
    """Handles whisper, takeover and handback messages for one call."""

    def __init__(self, room: rtc.Room, session: AgentSession, agent: SupportAgent) -> None:
        self._room = room
        self._session = session
        self._agent = agent
        self._lock = asyncio.Lock()  # takeover and handback must not overlap
        self._tasks: set[asyncio.Task] = set()
        self._takeover_reply_to: str | None = None
        self._takeover_count = 0
        room.on("data_received", self._on_data)
        room.on("participant_disconnected", self._on_participant_disconnected)

    def _spawn(self, coro) -> None:
        # asyncio keeps only weak references to tasks, so hold them until they finish.
        task = asyncio.create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._on_task_done)

    def _on_task_done(self, task: asyncio.Task) -> None:
        self._tasks.discard(task)
        if not task.cancelled() and (exc := task.exception()):
            log.error("operator task failed", exc_info=exc)

    def _on_data(self, packet: rtc.DataPacket) -> None:
        if packet.topic != OPERATOR_TOPIC:
            return
        # Customer tokens cannot send data at all, which is the real protection. As a second
        # check, operators are hidden and arrive with no sender, so reject any visible sender.
        if packet.participant is not None:
            log.warning("rejected operator command from %s", packet.participant.identity)
            return
        try:
            message = OperatorMessage.model_validate_json(packet.data)
        except ValueError:
            log.warning("rejected malformed operator command")
            return

        if message.type == "whisper":
            self._agent.whispers.add(Whisper(message.id, message.text.strip(), message.reply_to))
            self._spawn(self.notify(message.reply_to, "whisper_queued", message.id))
        elif message.type == "takeover":
            self._spawn(self._take_over(message))
        else:
            self._spawn(self._hand_back())

    def _on_participant_disconnected(self, participant: rtc.RemoteParticipant) -> None:
        # Covers the operator's browser closing or crashing, so the customer is not left alone.
        if participant.identity.startswith(SUPPORT_PREFIX) and not self._support_present():
            self._spawn(self._hand_back())

    def _support_present(self) -> bool:
        return any(i.startswith(SUPPORT_PREFIX) for i in self._room.remote_participants)

    async def _take_over(self, message: OperatorMessage) -> None:
        async with self._lock:
            self._takeover_count += 1
            self._takeover_reply_to = message.reply_to
            self._agent.taken_over = True  # set first, so no new reply can start
            await self._session.interrupt()
            log.info("takeover started")
            self._spawn(self._check_support_joined(self._takeover_count))
        await self.notify(message.reply_to, "takeover_on", message.id)

    async def _check_support_joined(self, takeover: int) -> None:
        await asyncio.sleep(TAKEOVER_JOIN_TIMEOUT)
        # Ignore this timer if that takeover is already over, or a newer one has started.
        current = self._agent.taken_over and takeover == self._takeover_count
        if current and not self._support_present():
            log.warning("nobody joined after the takeover, resuming the agent")
            await self._hand_back()

    async def _hand_back(self) -> None:
        async with self._lock:
            if not self._agent.taken_over:
                return
            ctx = self._agent.chat_ctx.copy()
            ctx.add_message(
                role="system",
                content="A human colleague just spoke with the customer. You did not hear the "
                "colleague. Do not guess what they said or agreed. Ask if you need to know.",
            )
            await self._agent.update_chat_ctx(ctx)
            self._agent.taken_over = False
            reply_to, self._takeover_reply_to = self._takeover_reply_to, None
            self._session.say("Thanks for waiting. I'm back with you. What else can I help with?")
            log.info("takeover ended")
        if reply_to:
            await self.notify(reply_to, "takeover_off", "")

    async def notify(self, identity: str, status: str, message_id: str) -> None:
        """Send a status to one operator. LiveKit delivers it to that identity only."""
        try:
            await self._room.local_participant.publish_data(
                json.dumps({"status": status, "id": message_id}),
                reliable=True,
                destination_identities=[identity],
                topic=STATUS_TOPIC,
            )
        except Exception:
            log.exception("could not send status to the operator")

    def on_agent_message(self, message: llm.ChatMessage) -> None:
        for whisper in self._agent.whispers.reply_spoken(interrupted=message.interrupted):
            self._spawn(self.notify(whisper.reply_to, "whisper_used", whisper.id))


def build_session(config: CallConfig) -> AgentSession:
    return AgentSession(
        vad=inference.VAD(model="silero"),  # runs locally
        stt=deepgram.STT(model="nova-3", language="en-US"),
        llm=groq.LLM(model=config.model, temperature=0.4),
        # Word timestamps let LiveKit cut an interrupted reply at the last word played.
        tts=cartesia.TTS(model="sonic-3", voice=config.voice, word_timestamps=True),
        use_tts_aligned_transcript=True,
        # The default ignores barge-in during the agent's first 3 seconds of speech. The browser
        # already cancels echo, so turn that off.
        aec_warmup_duration=None,
        turn_handling={
            # v1-mini runs locally. v1, the default in dev mode, uses LiveKit Cloud.
            "turn_detection": inference.TurnDetector(version="v1-mini"),
            # Must be longer than Deepgram takes to send its last final transcript (up to 716 ms
            # after speech ends in our tests). At 0.3, a turn could end with only the earlier
            # sentences, and the last one then became a second turn.
            "endpointing": {"mode": "fixed", "min_delay": 0.8, "max_delay": 2.5},
            "interruption": {
                "enabled": True,
                # "adaptive" uses LiveKit's hosted inference, so use local VAD.
                "mode": "vad",
                "min_duration": 0.25,
                "min_words": 0,
                # Stop for good. The default only pauses, and may resume the old sentence.
                "resume_false_interruption": False,
                "false_interruption_timeout": None,
            },
            # Off so each reply sees the latest whispers and the latency stages run in order.
            # Turning it on is the first latency improvement to try (see README).
            "preemptive_generation": {"enabled": False},
        },
    )


server = AgentServer(
    num_idle_processes=1,  # one warm process: this targets a laptop
    load_threshold=0.9,
    shutdown_process_timeout=30.0,  # time to send the last transcript lines
)


@server.rtc_session(agent_name="support-agent")
async def entrypoint(ctx: JobContext) -> None:
    call_id = json.loads(ctx.job.metadata)["call_id"]
    ctx.log_context_fields = {"call_id": call_id}
    backend = BackendClient(call_id)
    session: AgentSession | None = None
    agent: SupportAgent | None = None
    end_reason = "agent session closed"

    async def finish() -> None:
        if session is not None:
            await session.aclose()  # saves a reply that was cut off by the hangup
        if agent is not None:
            agent.timer.flush()
        await backend.close(end_reason)

    ctx.add_shutdown_callback(finish)

    try:
        config = await backend.get_config()
        if config.room_name != ctx.job.room.name:
            raise RuntimeError("the dispatch does not match this call's room")

        await ctx.connect()
        await ctx.wait_for_participant(identity=config.customer_identity)
        await report_joined(ctx, backend, config)

        agent = SupportAgent(config, backend)
        session = build_session(config)
        operator = OperatorControl(ctx.room, session, agent)

        @session.on("user_input_transcribed")
        def _on_transcribed(event) -> None:
            if event.is_final:
                agent.timer.stt_final(event.created_at)

        @session.on("conversation_item_added")
        def _on_item(event) -> None:
            message = event.item
            if not isinstance(message, llm.ChatMessage):
                return
            if message.role == "assistant":
                if find_disclosure(message.text_content or ""):
                    agent.disclosed = True
                operator.on_agent_message(message)
            elif message.role != "user":
                return
            agent.save_message(message)

        await session.start(
            agent,
            room=ctx.room,
            room_options=room_io.RoomOptions(
                # Only listen to the customer, never to the operator's takeover mic.
                participant_identity=config.customer_identity,
                text_input=False,
                # Also disconnects a hidden operator, who would otherwise keep the room open.
                delete_room_on_close=True,
            ),
            record=False,
        )
        # Fires when the first frame goes into the published track.
        session.output.audio.on(
            "playback_started", lambda event: agent.timer.audio_published(event.created_at)
        )
    except Exception:
        # For example, a missing provider key. End the call rather than leave the customer
        # in silence.
        log.exception("agent could not start")
        end_reason = "agent failed to start"
        await ctx.delete_room(ctx.job.room.name)
        ctx.shutdown(reason=end_reason)


async def report_joined(ctx: JobContext, backend: BackendClient, config: CallConfig) -> None:
    """Report LiveKit's own join time. The webhook reports the same value, so either can fail."""
    try:
        info = await ctx.api.room.get_participant(
            api.RoomParticipantIdentity(
                room=config.room_name, identity=config.customer_identity
            )
        )
        joined = info.joined_at_ms / 1000 if info.joined_at_ms else float(info.joined_at)
        backend.send("/joined", {"joined_at": iso(joined)})
    except Exception:
        log.exception("could not read the join time, relying on the webhook")


if __name__ == "__main__":
    cli.run_app(server)
