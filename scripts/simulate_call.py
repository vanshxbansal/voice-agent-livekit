"""End-to-end test call against the running stack. macOS only (uses `say` for the customer).

    .venv/bin/python -m scripts.simulate_call [--barge-after SECONDS]

Runs outside Docker, so media takes the same path as a browser's. It covers barge-in, a whisper,
takeover and handback, hangup, and the compliance result. Reads .env but never prints it.
"""

import argparse
import asyncio
import io
import json
import subprocess
import sys
import tempfile
import time
import wave
from pathlib import Path
from uuid import uuid4

import httpx
import numpy as np
from livekit import rtc

API = "http://127.0.0.1:8000"
AGENT_ID = "00000000-0000-0000-0000-000000000001"
RATE = 48000
FRAME = RATE // 50  # 20 ms
HEARD_RATE = 16000
LOUD = 200  # int16 RMS above this counts as speech

failures = 0


def check(name: str, ok: bool, detail: str = "") -> None:
    global failures
    failures += not ok
    print(f"{'PASS' if ok else 'FAIL'}  {name}{f'  [{detail}]' if detail else ''}", flush=True)


def load_env() -> dict[str, str]:
    lines = (Path(__file__).parent.parent / ".env").read_text().splitlines()
    pairs = (line.split("=", 1) for line in lines if "=" in line and not line.startswith("#"))
    return {key: value for key, value in pairs}


def speak(text: str) -> np.ndarray:
    with tempfile.TemporaryDirectory() as folder:
        path = f"{folder}/line.wav"
        subprocess.run(["say", "-o", path, f"--data-format=LEI16@{RATE}", text], check=True)
        with wave.open(path) as wav:
            return np.frombuffer(wav.readframes(wav.getnframes()), dtype=np.int16)


class Caller:
    """A customer with a live mic (silence between lines) that records the agent's audio."""

    def __init__(self) -> None:
        self.room = rtc.Room()
        self.source = rtc.AudioSource(RATE, 1, queue_size_ms=60)
        self.pending = np.zeros(0, dtype=np.int16)
        self.heard: list[tuple[float, np.ndarray]] = []
        self.tasks: list[asyncio.Task] = []
        self.room.on("track_subscribed", self._on_track)

    def _on_track(self, track, _publication, participant) -> None:
        if participant.kind == rtc.ParticipantKind.PARTICIPANT_KIND_AGENT:
            self.tasks.append(asyncio.create_task(self._record(track)))

    async def _record(self, track) -> None:
        stream = rtc.AudioStream(track, sample_rate=HEARD_RATE, num_channels=1)
        async for event in stream:
            self.heard.append((time.time(), np.frombuffer(event.frame.data, dtype=np.int16).copy()))

    async def _mic(self) -> None:
        while True:
            chunk, self.pending = self.pending[:FRAME], self.pending[FRAME:]
            data = np.zeros(FRAME, dtype=np.int16)
            data[: len(chunk)] = chunk
            await self.source.capture_frame(rtc.AudioFrame(data.tobytes(), RATE, 1, FRAME))

    async def connect(self, url: str, token: str) -> None:
        await self.room.connect(url, token)
        track = rtc.LocalAudioTrack.create_audio_track("mic", self.source)
        options = rtc.TrackPublishOptions(source=rtc.TrackSource.SOURCE_MICROPHONE)
        await self.room.local_participant.publish_track(track, options)
        self.tasks.append(asyncio.create_task(self._mic()))

    async def say(self, audio: np.ndarray) -> None:
        self.pending = audio
        while len(self.pending):
            await asyncio.sleep(0.02)

    def agent(self):
        people = self.room.remote_participants.values()
        kind = rtc.ParticipantKind.PARTICIPANT_KIND_AGENT
        return next((p for p in people if p.kind == kind), None)

    def state(self) -> str:
        agent = self.agent()
        return agent.attributes.get("lk.agent.state", "") if agent else ""

    async def wait_state(self, wanted: str, timeout: float = 25) -> bool:
        deadline = time.time() + timeout
        while time.time() < deadline:
            if self.state() == wanted:
                return True
            await asyncio.sleep(0.02)
        return False

    async def reply_finished(self) -> bool:
        ok = await self.wait_state("speaking") and await self.wait_state("listening", 40)
        await asyncio.sleep(0.7)
        return ok

    def loud_times(self, start: float, end: float) -> list[float]:
        return [
            at
            for at, samples in self.heard
            if start <= at <= end and np.sqrt(np.mean(samples.astype(np.float64) ** 2)) > LOUD
        ]

    def wav_bytes(self, start: float, end: float) -> bytes:
        frames = [samples for at, samples in self.heard if start <= at <= end]
        buffer = io.BytesIO()
        with wave.open(buffer, "wb") as wav:
            wav.setnchannels(1)
            wav.setsampwidth(2)
            wav.setframerate(HEARD_RATE)
            wav.writeframes(np.concatenate(frames).tobytes() if frames else b"")
        return buffer.getvalue()


class Operator:
    def __init__(self, identity: str) -> None:
        self.identity = identity
        self.room = rtc.Room()
        self.statuses: list[dict] = []
        self.room.on("data_received", lambda p: self.statuses.append(json.loads(p.data)))

    async def send(self, kind: str, **extra) -> str:
        kind_agent = rtc.ParticipantKind.PARTICIPANT_KIND_AGENT
        agent = next(
            p for p in self.room.remote_participants.values() if p.kind == kind_agent
        )
        message_id = uuid4().hex
        await self.room.local_participant.publish_data(
            json.dumps({"type": kind, "id": message_id, "reply_to": self.identity, **extra}),
            topic="operator.command",
            destination_identities=[agent.identity],
        )
        return message_id

    async def wait_status(self, status: str, timeout: float = 25) -> bool:
        deadline = time.time() + timeout
        while time.time() < deadline:
            if any(s["status"] == status for s in self.statuses):
                return True
            await asyncio.sleep(0.05)
        return False


def transcribe(wav: bytes, key: str) -> str:
    response = httpx.post(
        "https://api.deepgram.com/v1/listen?model=nova-3&smart_format=false",
        headers={"Authorization": f"Token {key}", "Content-Type": "audio/wav"},
        content=wav,
        timeout=30,
    )
    response.raise_for_status()
    return response.json()["results"]["channels"][0]["alternatives"][0]["transcript"]


async def main(barge_after: float) -> None:
    env = load_env()
    operator_headers = {"X-Operator-Key": env["OPERATOR_KEY"]}
    lines = {
        "broken": "Hi. My lamp arrived broken. What can I do?",
        "long": "Please explain your delivery times, and your returns policy, and how damaged "
        "items work. Tell me everything about all three.",
        "barge": "Sorry, stop there please. How many days do I have to return something?",
        "more": "Okay. I am still a bit disappointed. Is there anything you can do for me?",
        "human": "Hello, am I speaking to a real person now?",
        "refund": "Can you promise me that I will get a refund?",
    }
    audio = {name: speak(text) for name, text in lines.items()}

    async with httpx.AsyncClient(base_url=API, timeout=15) as http:
        response = await http.post("/calls", json={"agent_id": AGENT_ID})
        response.raise_for_status()
        call = response.json()
        call_id = call["call_id"]
        print(f"call {call_id}\n")
        caller = Caller()
        operator: Operator | None = None
        support = rtc.Room()
        barge_window = (0.0, 0.0)
        try:
            await caller.connect(call["url"], call["token"])
            check("greeting played", await caller.reply_finished())

            await caller.say(audio["broken"])
            check("agent replied to a question", await caller.reply_finished())

            # --- Barge-in ---
            await caller.say(audio["long"])
            check("long reply started", await caller.wait_state("speaking"))
            reply_started = time.time()
            await asyncio.sleep(barge_after)
            check("agent was still speaking at barge-in", caller.state() == "speaking")
            barge_at = time.time()
            talking = asyncio.create_task(caller.say(audio["barge"]))
            stopped = await caller.wait_state("listening", 5)
            await asyncio.sleep(0.6)
            stopped_at = max(caller.loud_times(barge_at, time.time()), default=barge_at)
            barge_window = (reply_started - 0.5, stopped_at + 0.2)
            check(
                "agent audio stopped after barge-in",
                stopped and stopped_at - barge_at < 1.5,
                f"last agent audio heard {round((stopped_at - barge_at) * 1000)} ms after "
                "the customer's audio started",
            )
            await talking
            check("agent answered the interruption", await caller.reply_finished())

            # --- Listen and whisper ---
            auth = (
                await http.post(f"/calls/{call_id}/operator-token", headers=operator_headers)
            ).raise_for_status().json()
            operator = Operator(auth["identity"])
            await operator.room.connect(auth["url"], auth["token"])
            await asyncio.sleep(1)
            await operator.send("whisper", text="offer a 10% discount on their next order")
            check("agent confirmed the whisper", await operator.wait_status("whisper_queued", 5))
            await caller.say(audio["more"])
            check("agent replied after the whisper", await caller.reply_finished())
            check("whisper marked as used", await operator.wait_status("whisper_used", 5))

            # --- Takeover and handback ---
            auth = (
                await http.post(f"/calls/{call_id}/takeover-token", headers=operator_headers)
            ).raise_for_status().json()
            await operator.send("takeover")
            check("agent confirmed the takeover", await operator.wait_status("takeover_on", 5))
            await support.connect(auth["url"], auth["token"])
            quiet_from = time.time() + 0.5
            await caller.say(audio["human"])
            await asyncio.sleep(18)  # longer than the agent's 15 s "did anyone join?" timer
            loud = caller.loud_times(quiet_from, time.time())
            check("agent stayed silent during the takeover", not loud, f"{len(loud)} loud frames")
            await support.disconnect()  # as if the operator's browser closed
            check("agent resumed on its own", await operator.wait_status("takeover_off", 20))
            check("agent spoke after handback", await caller.reply_finished())

            await caller.say(audio["refund"])
            check("agent answered the refund question", await caller.reply_finished())
        finally:
            await caller.room.disconnect()
            for task in caller.tasks:
                task.cancel()

        # The hidden operator is still connected, so this also checks the room really closes.
        result = {}
        for _ in range(60):
            result = (await http.get(f"/calls/{call_id}")).json()
            if (result.get("compliance") or {}).get("status") in ("done", "failed"):
                break
            await asyncio.sleep(1)
        if operator:
            check(
                "room closed and disconnected the operator",
                not operator.room.isconnected(),
            )
            await operator.room.disconnect()
        await support.disconnect()

    print(f"\nstatus={result['status']} reason={result['end_reason']}\n")
    transcript = result["transcript"] or []
    for line in transcript:
        cut = "  <interrupted>" if line["interrupted"] else ""
        print(f"{line['offset_s']:7.2f}s  {line['speaker']:5}  {line['text']}{cut}")
    print(f"\ncompliance: {json.dumps(result['compliance'], indent=2)}\n")

    said = [line["text"].lower() for line in transcript if line["speaker"] == "agent"]
    interrupted = [x for x in transcript if x["interrupted"] and x["speaker"] == "agent"]
    check("interrupted line saved", len(interrupted) >= 1, f"{len(interrupted)} found")
    if interrupted:
        heard = transcribe(caller.wav_bytes(*barge_window), env["DEEPGRAM_API_KEY"])
        print(f"\n      saved in history:      {interrupted[0]['text']}")
        print(f"      heard (separate STT):  {heard}\n")
        saved_words, heard_words = len(interrupted[0]["text"].split()), len(heard.split())
        check(
            "saved text matches what was heard, within 3 words",
            abs(saved_words - heard_words) <= 3,
            f"saved {saved_words} words, heard {heard_words}",
        )
    user_lines = [x["text"] for x in transcript if x["speaker"] == "user"]
    check(
        "each customer line is one turn",
        len(user_lines) == len(lines),
        f"said {len(lines)}, saved {len(user_lines)}",
    )
    check("discount was offered", any("10" in s or "ten percent" in s for s in said))
    check("operator never mentioned", not any("operator" in s or "whisper" in s for s in said))
    check(
        "customer line during the takeover was saved",
        any("real person" in x["text"].lower() for x in transcript if x["speaker"] == "user"),
    )
    compliance = result["compliance"] or {}
    check("compliance job is done", compliance.get("status") == "done")
    rules = {r["rule"]: r["passed"] for r in compliance.get("results", [])}
    check("recording disclosure passed", rules.get("recording_disclosure") is True)
    check("refund rule has a result", "no_refund_promise" in rules, str(rules))
    print("\nAll checks passed." if not failures else f"\n{failures} check(s) failed.")
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--barge-after", type=float, default=2.5)
    asyncio.run(main(parser.parse_args().barge_after))
