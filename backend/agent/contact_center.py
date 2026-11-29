"""Contact center mode: the shared agent answering for a campaign in the Contact Center Pro app.

The LiveKit workspace allows one deployed agent, so this agent also serves dudezki/contact-center-pro
(docs/15-voice-agent.md there). That app keeps every workspace's data; this agent stores none of it:
  - Browser test calls arrive with {"voiceToken": "..."} in the dispatch metadata.
  - Phone calls arrive with no metadata from a SIP participant; the dialed number names the campaign.
Either way the agent asks the app (CC_API_URL) for the campaign's instructions, greeting and models, then
posts each finished turn and the end of the call back. Every request carries VOICE_AGENT_SECRET; events
also carry the session token the app signed for this one call. Secrets and tokens are never logged.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
from dataclasses import dataclass

import aiohttp

log = logging.getLogger("connect.agent.contact_center")

API_URL = os.getenv("CC_API_URL", "").rstrip("/")
SECRET = os.getenv("VOICE_AGENT_SECRET", "")
TIMEOUT = aiohttp.ClientTimeout(total=10)
FAREWELL = "We're at the time limit for this call. A team member will follow up with you. Goodbye!"


def configured() -> bool:
    return bool(re.match(r"^https?://", API_URL)) and len(SECRET) >= 32


def voice_token(metadata: str | None) -> str | None:
    """The app's start token from dispatch metadata, or None. Never raises."""
    try:
        token = json.loads(metadata or "{}").get("voiceToken")
    except (ValueError, AttributeError):
        return None
    return token if isinstance(token, str) and 0 < len(token) < 1024 else None


@dataclass(frozen=True)
class Models:
    stt: str
    llm: str
    tts: str
    voice: str
    language: str


@dataclass(frozen=True)
class CallConfig:
    session_id: str
    session_token: str
    name: str
    instructions: str
    greeting: str
    models: Models
    # From the app's standard voice profile; an older app leaves them out.
    speaks_first: bool = True
    max_call_seconds: int | None = None


class ApiError(Exception):
    pass


async def _post(http: aiohttp.ClientSession, path: str, body: dict, headers: dict | None = None) -> dict:
    async with http.post(
        API_URL + path,
        json=body,
        headers={"Authorization": f"Bearer {SECRET}", **(headers or {})},
        timeout=TIMEOUT,
    ) as response:
        data = await response.json(content_type=None) if response.content_length != 0 else {}
        if response.status != 200:
            raise ApiError((data or {}).get("code") or f"http_{response.status}")
        return data


def parse_config(data: dict) -> CallConfig:
    agent, models = data["agent"], data["agent"]["models"]
    return CallConfig(
        session_id=data["sessionId"], session_token=data["sessionToken"], name=agent["name"],
        instructions=agent["instructions"], greeting=agent["greeting"],
        models=Models(models["stt"], models["llm"], models["tts"], models["voice"], models["language"]),
        speaks_first=agent.get("speaksFirst") is not False,
        max_call_seconds=agent["maxCallSeconds"] if isinstance(agent.get("maxCallSeconds"), int) else None,
    )


async def start(http: aiohttp.ClientSession, body: dict) -> CallConfig:
    """body: {"voiceToken", "room"} for a browser test, {"dialedNumber", "callerNumber", "room"} for a phone call."""
    return parse_config(await _post(http, "/api/voice/worker/sessions", body))


class Transcript:
    """Sends lines in order, up to 20 at a time, then the end of the call exactly once."""

    def __init__(self, http: aiohttp.ClientSession, config: CallConfig):
        self._http, self._config = http, config
        self._queue: list[dict] = []
        self._lock = asyncio.Lock()
        self._ended = False

    def line(self, speaker: str, text: str) -> None:
        text = text.strip()
        if self._ended or not text or speaker not in ("caller", "agent"):
            return
        self._queue.append({"type": "line", "speaker": speaker, "text": text[:2000]})
        asyncio.ensure_future(self.flush())

    async def end(self, reason: str) -> None:
        if self._ended:
            return
        self._ended = True
        self._queue.append({"type": "end", "reason": reason})
        await self.flush()

    async def flush(self) -> None:
        async with self._lock:
            while self._queue:
                batch, self._queue = self._queue[:20], self._queue[20:]
                try:
                    await _post(self._http, f"/api/voice/worker/sessions/{self._config.session_id}/events",
                                {"events": batch}, {"X-Voice-Session": self._config.session_token})
                except (ApiError, aiohttp.ClientError, asyncio.TimeoutError) as error:
                    log.warning("voice events failed: %s", type(error).__name__ if not isinstance(error, ApiError) else error)
