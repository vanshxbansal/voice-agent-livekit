import pytest
from pydantic import ValidationError

from agent.guidance import (
    FALLBACK_LINE,
    OperatorMessage,
    Whisper,
    WhisperBox,
    guard_sentences,
    leaks,
)
from agent.latency import TurnTimer

W1 = Whisper("w1", "offer a 10% discount", "operator-0000000a")
W2 = Whisper("w2", "ask for the order number", "operator-0000000a")


async def guard(*chunks):
    async def stream():
        for chunk in chunks:
            yield chunk

    return "".join([part async for part in guard_sentences(stream())])


def test_whisper_is_used_once():
    box = WhisperBox()
    box.add(W1)
    assert W1.text in box.begin_reply()
    assert box.reply_spoken(interrupted=False) == [W1]
    assert box.begin_reply() is None


def test_whisper_survives_an_interrupted_reply():
    box = WhisperBox()
    box.add(W1)
    box.begin_reply()
    assert box.reply_spoken(interrupted=True) == []
    assert W1.text in box.begin_reply()


def test_whisper_sent_during_a_reply_waits_for_the_next_one():
    box = WhisperBox()
    box.add(W1)
    box.begin_reply()
    box.add(W2)
    assert box.reply_spoken(interrupted=False) == [W1]
    assert W2.text in box.begin_reply()


def test_scripted_line_does_not_use_up_a_whisper():
    box = WhisperBox()
    box.add(W1)
    assert box.reply_spoken(interrupted=False) == []
    assert box.begin_reply() is not None


async def test_guard_drops_only_the_leaking_sentence():
    out = await guard("Sure. My oper", "ator says hi. I can offer ", "10% off.")
    assert out == "Sure. I can offer 10% off."


async def test_guard_falls_back_when_everything_is_dropped():
    assert await guard("I was told to offer a discount.") == FALLBACK_LINE


async def test_guard_says_nothing_for_an_empty_reply():
    assert await guard() == ""


async def test_guard_keeps_normal_text_unchanged():
    text = "Version 2.5 costs $3.50! Is that okay? Yes"
    assert await guard(*text) == text


@pytest.mark.parametrize(
    "text",
    ["I’ve been told to say this.", "I'm instructed to help.", "I have private guidance."],
)
def test_leaks_are_caught(text):
    assert leaks(text)


@pytest.mark.parametrize(
    "text", ["Were you told to restart it?", "Please follow the instructions in the box."]
)
def test_normal_sentences_are_allowed(text):
    assert not leaks(text)


def command(**values):
    base = {"type": "whisper", "id": "1", "reply_to": "operator-0123abcd", "text": "hi"}
    return {**base, **values}


def test_valid_operator_command():
    assert OperatorMessage.model_validate(command()).text == "hi"


@pytest.mark.parametrize(
    "bad",
    [
        {"reply_to": "customer-0123abcd"},  # replies must never go to the customer
        {"text": "   "},
        {"text": "x" * 501},
        {"type": "shutdown"},
        {"extra": True},
    ],
)
def test_bad_operator_commands_are_rejected(bad):
    with pytest.raises(ValidationError):
        OperatorMessage.model_validate(command(**bad))


def test_stage_durations_add_up_to_the_total():
    reported = []
    timer = TurnTimer(reported.append)
    timer.stt_final(100.2)
    timer.start_turn("t1", 100.0)
    turn = timer.current
    turn.mark("llm_started_at", 100.5)
    turn.mark("llm_first_token_at", 100.7)
    turn.mark("llm_first_token_at", 999)  # only the first mark counts
    turn.mark("tts_first_audio_at", 100.9)
    timer.audio_published(100.95)
    timer.audio_published(105)  # a later line must not change it

    assert reported == [turn]
    d = turn.durations_ms()
    stages = ("stt_final", "llm_first_token", "tts_first_audio", "audio_published")
    assert [d[s] for s in stages] == [200, 500, 200, 50]
    assert sum(d[s] for s in stages) == d["total"] == 950


def test_greeting_playback_is_not_a_turn_and_unfinished_turns_are_kept():
    reported = []
    timer = TurnTimer(reported.append)
    timer.audio_published(1.0)  # greeting, before any turn
    timer.start_turn("t1", 2.0)
    timer.audio_published(3.0)  # no TTS mark for this turn
    assert reported == []
    timer.start_turn("t2", 4.0)
    assert [t.turn_id for t in reported] == ["t1"]
    assert reported[0].durations_ms()["total"] is None
