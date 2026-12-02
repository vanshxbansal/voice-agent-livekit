from datetime import datetime
from typing import Any, Literal
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, Field, model_validator

# Both support strict JSON schema on Groq and have no announced shutdown (checked Dec 2026).
ModelName = Literal["openai/gpt-oss-20b", "openai/gpt-oss-120b"]
DEFAULT_VOICE = "f786b574-daa5-4673-aa0c-cbe3e8534c02"  # Cartesia "Katie"


class AgentCreate(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    system_prompt: str = Field(min_length=1, max_length=8000)
    voice: str = Field(default=DEFAULT_VOICE, min_length=1, max_length=100)
    model: ModelName = "openai/gpt-oss-20b"


class AgentOut(BaseModel):
    id: UUID
    name: str
    system_prompt: str
    voice: str
    model: str
    created_at: datetime


class AgentSummary(BaseModel):
    """What the customer page gets. The system prompt stays out of it."""

    id: UUID
    name: str


class CallCreate(BaseModel):
    agent_id: UUID


class CallCreated(BaseModel):
    call_id: UUID
    room: str
    url: str
    token: str


class RoomToken(BaseModel):
    url: str
    identity: str
    token: str


class SegmentOut(BaseModel):
    speaker: Literal["agent", "user"]
    text: str
    started_at: datetime
    ended_at: datetime
    offset_s: float | None  # seconds after the customer joined
    interrupted: bool


class ComplianceResultOut(BaseModel):
    rule: str
    passed: bool
    offending_line: str | None
    details: dict[str, Any]


class ComplianceOut(BaseModel):
    status: Literal["pending", "processing", "done", "failed"]
    attempts: int
    last_error: str | None
    results: list[ComplianceResultOut]


class CallOut(BaseModel):
    """Whispers and takeovers are never part of this: the customer page reads it too."""

    id: UUID
    agent_id: UUID
    status: Literal["created", "active", "ended", "failed"]
    created_at: datetime
    customer_joined_at: datetime | None
    ended_at: datetime | None
    end_reason: str | None
    transcript: list[SegmentOut] | None  # null until the call ends
    compliance: ComplianceOut | None  # null until the call ends, or if the customer never joined


class CallSummary(BaseModel):
    id: UUID
    agent_name: str
    status: str
    customer_joined_at: datetime | None


# --- Internal API (agent worker -> backend) ---


class CallConfig(BaseModel):
    call_id: UUID
    room_name: str
    customer_identity: str
    agent_name: str
    system_prompt: str
    voice: str
    model: str


class CustomerJoined(BaseModel):
    joined_at: AwareDatetime


class SegmentIn(BaseModel):
    id: str = Field(min_length=1, max_length=100)
    speaker: Literal["agent", "user"]
    text: str = Field(min_length=1, max_length=20000)
    started_at: AwareDatetime
    ended_at: AwareDatetime
    interrupted: bool = False

    @model_validator(mode="after")
    def _ordered(self) -> "SegmentIn":
        if self.ended_at < self.started_at:
            raise ValueError("ended_at is before started_at")
        return self


class TurnLatencyIn(BaseModel):
    turn_id: str = Field(min_length=1, max_length=100)
    user_stopped_at: AwareDatetime | None = None
    stt_final_at: AwareDatetime | None = None
    llm_started_at: AwareDatetime | None = None
    llm_first_token_at: AwareDatetime | None = None
    tts_first_audio_at: AwareDatetime | None = None
    audio_published_at: AwareDatetime | None = None


class CallComplete(BaseModel):
    reason: str = Field(default="agent session closed", max_length=200)
