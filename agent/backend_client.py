"""The agent's only route to storage: the backend's internal API."""

import asyncio
import logging
import os
from typing import Any

import httpx
from pydantic import BaseModel

log = logging.getLogger("agent.backend")


class CallConfig(BaseModel):
    call_id: str
    room_name: str
    customer_identity: str
    agent_name: str
    system_prompt: str
    voice: str
    model: str


class BackendClient:
    """Sends events in order from a background task, so a slow API never delays audio.

    Retries are safe because every endpoint is idempotent.
    """

    def __init__(self, call_id: str) -> None:
        self._base = f"/internal/calls/{call_id}"
        self._http = httpx.AsyncClient(
            base_url=os.environ["BACKEND_URL"],
            headers={"X-Internal-Token": os.environ["INTERNAL_TOKEN"]},
            timeout=5.0,
        )
        self._queue: asyncio.Queue[tuple[str, dict[str, Any]] | None] = asyncio.Queue()
        self._failed = False
        self._task = asyncio.create_task(self._run())

    async def get_config(self) -> CallConfig:
        response = await self._request("GET", "/config")
        return CallConfig.model_validate(response.json())

    def send(self, path: str, payload: dict[str, Any]) -> None:
        self._queue.put_nowait((path, payload))

    async def close(self, reason: str) -> None:
        """Send everything queued, then end the call.

        If anything failed to send, do not claim the transcript is complete. The API's
        webhook fallback ends the call instead.
        """
        self._queue.put_nowait(None)
        try:
            await asyncio.wait_for(self._task, timeout=15)
            if not self._failed:
                await self._request("POST", "/complete", {"reason": reason})
        except Exception:
            log.exception("could not finish the call cleanly, leaving it to the webhook fallback")
        finally:
            self._task.cancel()
            await self._http.aclose()

    async def _run(self) -> None:
        while (item := await self._queue.get()) is not None:
            path, payload = item
            try:
                await self._request("POST", path, payload)
            except Exception:
                self._failed = True
                log.exception("could not send %s", path)

    async def _request(
        self, method: str, path: str, payload: dict[str, Any] | None = None
    ) -> httpx.Response:
        for attempt in range(4):
            try:
                response = await self._http.request(method, self._base + path, json=payload)
                if response.status_code < 500:
                    response.raise_for_status()  # a 4xx is our bug, so retrying cannot help
                    return response
                error: Exception = RuntimeError(f"API returned {response.status_code}")
            except httpx.TransportError as exc:
                error = exc
            if attempt < 3:
                await asyncio.sleep(0.25 * 2**attempt)
        raise error
