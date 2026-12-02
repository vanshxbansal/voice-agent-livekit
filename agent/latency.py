"""Timestamps for each stage of one agent turn.

Absolute times are stored and durations derived from them, so stages always add up to the total.
"""

import logging
import time
from collections.abc import Callable
from dataclasses import dataclass, fields
from datetime import datetime, timezone

log = logging.getLogger("agent.latency")


def iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).isoformat()


@dataclass
class Turn:
    turn_id: str
    user_stopped_at: float | None = None
    stt_final_at: float | None = None
    llm_started_at: float | None = None
    llm_first_token_at: float | None = None
    tts_first_audio_at: float | None = None
    audio_published_at: float | None = None
    reported: bool = False

    def mark(self, stage: str, at: float | None = None) -> None:
        """Record the first time a stage happens. Later calls are ignored."""
        if getattr(self, stage) is None:
            setattr(self, stage, time.time() if at is None else at)

    def payload(self) -> dict[str, str | None]:
        out: dict[str, str | None] = {"turn_id": self.turn_id}
        for f in fields(self):
            if f.name.endswith("_at"):
                value = getattr(self, f.name)
                out[f.name] = iso(value) if value is not None else None
        return out

    def durations_ms(self) -> dict[str, int | None]:
        def ms(start: float | None, end: float | None) -> int | None:
            return None if start is None or end is None else round((end - start) * 1000)

        return {
            "stt_final": ms(self.user_stopped_at, self.stt_final_at),
            "llm_first_token": ms(self.stt_final_at, self.llm_first_token_at),
            "of_which_turn_wait": ms(self.stt_final_at, self.llm_started_at),
            "tts_first_audio": ms(self.llm_first_token_at, self.tts_first_audio_at),
            "audio_published": ms(self.tts_first_audio_at, self.audio_published_at),
            "total": ms(self.user_stopped_at, self.audio_published_at),
        }


class TurnTimer:
    def __init__(self, report: Callable[[Turn], None]) -> None:
        self._report = report
        self._last_stt_final: float | None = None
        self.current: Turn | None = None

    def stt_final(self, at: float) -> None:
        self._last_stt_final = at

    def start_turn(self, turn_id: str, user_stopped_at: float | None) -> None:
        self.flush()  # an interrupted turn may never have produced audio: log what it has
        self.current = Turn(
            turn_id, user_stopped_at=user_stopped_at, stt_final_at=self._last_stt_final
        )
        self._last_stt_final = None

    def audio_published(self, at: float) -> None:
        # Scripted lines (greeting, handback) also start playback, but have no TTS mark here.
        turn = self.current
        if turn and not turn.reported and turn.tts_first_audio_at is not None:
            turn.mark("audio_published_at", at)
            self.flush()

    def flush(self) -> None:
        turn = self.current
        if turn is None or turn.reported:
            return
        turn.reported = True
        log.info("turn=%s latency_ms=%s", turn.turn_id, turn.durations_ms())
        self._report(turn)
