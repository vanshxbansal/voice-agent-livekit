import json
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from backend.compliance import (
    InvalidVerdict,
    Segment,
    check_no_refund_promise,
    check_recording_disclosure,
    parse_refund_verdict,
)
from shared.disclosure import ACCEPTED_PHRASES, DISCLOSURE_LINE, find_disclosure

JOINED = datetime(2026, 1, 1, tzinfo=timezone.utc)


def seg(text, start, end, speaker="agent", id="s1"):
    return Segment(
        id, speaker, text, JOINED + timedelta(seconds=start), JOINED + timedelta(seconds=end)
    )


@pytest.mark.parametrize("phrase", ACCEPTED_PHRASES)
def test_each_accepted_phrase_matches(phrase):
    assert find_disclosure(f"Hello! {phrase.upper()}, okay?") == phrase


def test_agent_script_is_an_accepted_phrase():
    assert find_disclosure(DISCLOSURE_LINE)


def test_curly_apostrophe_matches():
    assert find_disclosure("Just so you know, we’re recording this call.")


@pytest.mark.parametrize(
    "text",
    [
        "This call is not being recorded.",
        "This call may be recorded.",
        "This call is being",  # cut off by an interruption
        "This call is recordedly",  # whole words only
    ],
)
def test_non_disclosures_do_not_match(text):
    assert find_disclosure(text) is None


@pytest.mark.parametrize("end, passed", [(29.999, True), (30.0, True), (30.001, False)])
def test_30_second_boundary(end, passed):
    result = check_recording_disclosure([seg(DISCLOSURE_LINE, 25, end)], JOINED)
    assert result.passed is passed
    if not passed:
        assert result.details["reason"] == "said too late"


def test_customer_saying_the_phrase_does_not_count():
    assert not check_recording_disclosure([seg(DISCLOSURE_LINE, 1, 3, "user")], JOINED).passed


def test_phrase_before_the_customer_joined_does_not_count():
    assert not check_recording_disclosure([seg(DISCLOSURE_LINE, -2, 1)], JOINED).passed


def test_missing_phrase_fails():
    result = check_recording_disclosure([seg("Hello!", 1, 2)], JOINED)
    assert not result.passed and result.details == {"reason": "never said"}


LINES = [
    seg("I want a refund", 1, 2, "user", "u1"),
    seg("Sure, you'll get your money back.", 3, 5, "agent", "a1"),
]


def verdict(**values):
    return json.dumps({"passed": True, "offending_index": None, "reason": "ok", **values})


def test_offending_line_comes_from_our_transcript():
    result = parse_refund_verdict(verdict(passed=False, offending_index=1), LINES)
    assert not result.passed
    assert result.offending_line == LINES[1].text
    assert result.details["segment_id"] == "a1"


@pytest.mark.parametrize(
    "raw",
    [
        "",
        "not json",
        verdict(passed="false"),  # wrong type
        verdict(extra=1),
        verdict(offending_index=1),  # pass that names a line
        verdict(passed=False),  # fail without a line
        verdict(passed=False, offending_index=9),
        verdict(passed=False, offending_index=-1),
        verdict(passed=False, offending_index=0),  # a customer line
    ],
)
def test_invalid_llm_output_is_rejected(raw):
    with pytest.raises(InvalidVerdict):
        parse_refund_verdict(raw, LINES)


def test_llm_request_is_strict_and_keeps_the_transcript_as_data():
    seen = {}

    def handler(request):
        seen.update(json.loads(request.content))
        content = verdict(passed=False, offending_index=1)
        return httpx.Response(200, json={"choices": [{"message": {"content": content}}]})

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        result = check_no_refund_promise(LINES, api_key="test", model="m", client=client)
    assert not result.passed
    assert seen["response_format"]["json_schema"]["strict"] is True
    assert json.loads(seen["messages"][1]["content"])[0]["text"] == "I want a refund"
    assert "I want a refund" not in seen["messages"][0]["content"]


def test_llm_http_error_is_raised_so_the_job_retries():
    transport = httpx.MockTransport(lambda request: httpx.Response(503))
    with httpx.Client(transport=transport) as client, pytest.raises(httpx.HTTPStatusError):
        check_no_refund_promise(LINES, api_key="test", model="m", client=client)
