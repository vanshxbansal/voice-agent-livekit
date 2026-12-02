"""Checks operator privacy against the running LiveKit server, using the API's real token code.

    docker compose exec api python -m scripts.check_room_security

Uses its own room with a stand-in agent, so it needs no provider keys.
"""

import asyncio
import os
import sys
from uuid import uuid4

from livekit import api, rtc

from backend import tokens
from backend.config import Settings

TOPIC = "operator.command"
failures = 0


def check(name: str, ok: bool) -> None:
    global failures
    failures += not ok
    print(f"{'PASS' if ok else 'FAIL'}  {name}")


async def eventually(condition, timeout: float = 10) -> bool:
    """LiveKit batches participant updates, so wait for a change instead of guessing a delay."""
    for _ in range(int(timeout / 0.25)):
        if condition():
            return True
        await asyncio.sleep(0.25)
    return condition()


async def join(token: str) -> tuple[rtc.Room, list[rtc.DataPacket], list[str]]:
    room = rtc.Room()
    packets: list[rtc.DataPacket] = []
    joined: list[str] = []
    room.on("data_received", packets.append)
    room.on("participant_connected", lambda p: joined.append(p.identity))
    await room.connect(os.environ["LIVEKIT_URL"].replace("http", "ws", 1), token)
    return room, packets, joined


async def main() -> None:
    settings = Settings.from_env()
    name = f"security-check-{uuid4().hex[:8]}"
    agent_token = (
        api.AccessToken(settings.livekit_api_key, settings.livekit_api_secret)
        .with_identity("test-agent")
        .with_grants(api.VideoGrants(room_join=True, room=name))
        .to_jwt()
    )
    operator_id, operator_token = tokens.operator_token(settings, name)
    support_id, support_token = tokens.takeover_token(settings, name)

    rooms: list[rtc.Room] = []
    try:
        agent, agent_data, _ = await join(agent_token)
        rooms.append(agent)
        customer, customer_data, customer_joins = await join(
            tokens.customer_token(settings, name, "customer-test")
        )
        rooms.append(customer)
        # Let the count settle first, then watch long enough to see any later update.
        await asyncio.sleep(8)
        count_before = customer.num_participants
        operator, operator_data, _ = await join(operator_token)
        rooms.append(operator)
        await asyncio.sleep(8)

        check("operator can see the customer", "customer-test" in operator.remote_participants)
        check(
            "customer is never told about the operator",
            operator_id not in customer.remote_participants and operator_id not in customer_joins,
        )

        check(
            f"customer's participant count does not change ({count_before} -> "
            f"{customer.num_participants})",
            customer.num_participants == count_before,
        )
        check("customer does not see the room as recorded", not customer.is_recording)

        await operator.local_participant.publish_data(
            "whisper", topic=TOPIC, destination_identities=["test-agent"]
        )
        await asyncio.sleep(1)
        check("agent receives the whisper", [p.data for p in agent_data] == [b"whisper"])
        check("whisper has no sender identity", bool(agent_data) and agent_data[0].participant is None)
        check("customer does not receive the whisper", customer_data == [])

        await agent.local_participant.publish_data(
            "ack", topic="operator.status", destination_identities=[operator_id]
        )
        await asyncio.sleep(1)
        check("operator receives the agent's reply", [p.data for p in operator_data] == [b"ack"])
        check("customer does not receive that reply", customer_data == [])

        agent_data.clear()
        try:
            await asyncio.wait_for(
                customer.local_participant.publish_data(
                    "fake", topic=TOPIC, destination_identities=["test-agent"]
                ),
                timeout=3,
            )
        except Exception as exc:
            print(f"      (the SDK also refused the customer's send: {type(exc).__name__})")
        await asyncio.sleep(1)
        check("a customer cannot send a fake whisper", agent_data == [])

        support, _, _ = await join(support_token)
        rooms.append(support)
        check(
            "takeover connection is visible",
            await eventually(lambda: support_id in customer.remote_participants),
        )
        check("listening operator stays hidden", operator_id not in customer.remote_participants)
    finally:
        for room in rooms:
            await room.disconnect()

    print("\nAll checks passed." if not failures else f"\n{failures} check(s) failed.")
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    asyncio.run(main())
