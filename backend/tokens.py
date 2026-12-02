"""LiveKit access tokens. LiveKit enforces these grants, so they are the security boundary."""

from datetime import timedelta
from uuid import uuid4

from livekit import api

from backend.config import Settings

AGENT_NAME = "support-agent"
CUSTOMER_PREFIX = "customer-"
OPERATOR_PREFIX = "operator-"
SUPPORT_PREFIX = "support-"


def _token(
    settings: Settings,
    identity: str,
    name: str,
    ttl: timedelta,
    grants: api.VideoGrants,
    kind: api.AccessToken.ParticipantKind = "standard",
) -> str:
    return (
        api.AccessToken(settings.livekit_api_key, settings.livekit_api_secret)
        .with_identity(identity)
        .with_name(name)
        .with_ttl(ttl)
        .with_grants(grants)
        .with_kind(kind)
        .to_jwt()
    )


def customer_token(settings: Settings, room: str, identity: str) -> str:
    """Mic only. can_publish_data=False stops a customer sending a fake whisper:
    LiveKit removes a hidden sender's identity, so the agent cannot check who sent one."""
    return _token(
        settings,
        identity,
        "Customer",
        timedelta(minutes=5),
        api.VideoGrants(
            room_join=True,
            room=room,
            can_subscribe=True,
            can_publish=True,
            can_publish_sources=["microphone"],
            can_publish_data=False,
            can_update_own_metadata=False,
        ),
    )


def operator_token(settings: Settings, room: str) -> tuple[str, str]:
    """Hidden: can listen and send data, but can never publish media.

    hidden=True is not enough. It removes the operator from the participant list, but LiveKit
    1.13 still counts them in room.numParticipants, which the customer's browser receives
    (Room.updateProto skips "dependent" participants, not hidden ones). kind="agent" makes the
    operator dependent. "egress" or recorder would too, but they mark the room as being recorded.
    A dependent participant also does not keep an empty room open.
    """
    identity = f"{OPERATOR_PREFIX}{uuid4().hex[:8]}"
    token = _token(
        settings,
        identity,
        "Operator",
        timedelta(minutes=5),
        api.VideoGrants(
            room_join=True,
            room=room,
            hidden=True,
            can_subscribe=True,
            can_publish=False,
            can_publish_data=True,
            can_update_own_metadata=False,
        ),
        kind="agent",
    )
    return identity, token


def takeover_token(settings: Settings, room: str) -> tuple[str, str]:
    """Second, visible connection used only to speak during a takeover.

    Other participants are never told about a hidden participant, so they cannot subscribe
    to its audio. This connection only publishes a mic. Listening stays on the hidden one.
    """
    identity = f"{SUPPORT_PREFIX}{uuid4().hex[:8]}"
    token = _token(
        settings,
        identity,
        "Support",
        timedelta(minutes=5),
        api.VideoGrants(
            room_join=True,
            room=room,
            can_subscribe=False,
            can_publish=True,
            can_publish_sources=["microphone"],
            can_publish_data=False,
            can_update_own_metadata=False,
        ),
    )
    return identity, token
