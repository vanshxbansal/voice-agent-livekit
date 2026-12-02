"""Recording-disclosure phrases, shared by the agent (to say one) and the checker (to find one)."""

import re

DISCLOSURE_LINE = "This call is being recorded."

# "may be recorded" is deliberately absent: the rule needs a statement that it IS recorded.
# Matches must be contiguous, so "this call is not being recorded" does not match.
ACCEPTED_PHRASES = (
    "this call is being recorded",
    "this call is recorded",
    "this call will be recorded",
    "your call is being recorded",
    "your call is recorded",
    "your call will be recorded",
    "we are recording this call",
    "we're recording this call",
)


def normalize(text: str) -> str:
    """Lowercase, drop punctuation (so "we're" becomes "were") and collapse whitespace."""
    text = re.sub(r"['’]", "", text.lower())
    return " ".join(re.sub(r"[^a-z0-9]+", " ", text).split())


_NORMALIZED = tuple((phrase, normalize(phrase)) for phrase in ACCEPTED_PHRASES)


def find_disclosure(text: str) -> str | None:
    """Return the accepted phrase contained in `text`, matching whole words only."""
    padded = f" {normalize(text)} "
    for phrase, normalized in _NORMALIZED:
        if f" {normalized} " in padded:
            return phrase
    return None
