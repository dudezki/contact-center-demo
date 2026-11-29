"""LiveKit voice agent worker.

Run:  uv run python -m agent.worker dev      (local, auto-reload)
      uv run python -m agent.worker start    (production)

STT / LLM / TTS are LiveKit Inference model descriptors, configurable from the environment,
so providers can be swapped without code changes (see README for options and costs).
"""
import asyncio
import logging
import os

import aiohttp
from dotenv import load_dotenv
from livekit import agents, rtc
from livekit.agents import Agent, AgentSession, JobContext, JobProcess, TurnHandlingOptions, inference, room_io
from livekit.plugins import silero

from app.config import ROOT
from . import contact_center
from .personas import resolve

load_dotenv(ROOT / ".env")
log = logging.getLogger("connect.agent")

AGENT_NAME = os.getenv("AGENT_NAME", "connect-agent")
STT_MODEL = os.getenv("STT_MODEL", "deepgram/nova-3")
LLM_MODEL = os.getenv("LLM_MODEL", "openai/gpt-4.1-mini")
TTS_MODEL = os.getenv("TTS_MODEL", "cartesia/sonic-3")  # append ":<voice-id>" to pick a voice
MAX_CALL_SECONDS = int(os.getenv("MAX_CALL_SECONDS", "60"))  # hard cap protects free-tier usage
# Contact center calls (agent/contact_center.py) may get a longer cap than the public demos.
CC_MAX_CALL_SECONDS = int(os.getenv("CC_MAX_CALL_SECONDS", str(MAX_CALL_SECONDS)))
FAREWELL_SECONDS = 4  # reserved at the end of the call for the spoken goodbye

server = agents.AgentServer()


def prewarm(proc: JobProcess) -> None:
    proc.userdata["vad"] = silero.VAD.load()


server.setup_fnc = prewarm


def turn_handling() -> TurnHandlingOptions:
    # Barge-in: the caller can interrupt; short pauses are not mistaken for end of turn.
    return TurnHandlingOptions(endpointing={"min_delay": 0.5}, interruption={"enabled": True, "mode": "vad"})


ROOM_OPTIONS = room_io.RoomOptions(
    audio_input=room_io.AudioInputOptions(),
    text_output=room_io.TextOutputOptions(),  # streams lk.transcription to the UI
)


def enforce_limit(ctx: JobContext, session: AgentSession, seconds: int, farewell: str) -> None:
    """The whole call, goodbye included, ends after `seconds`."""
    async def limit() -> None:
        await asyncio.sleep(max(1, seconds - FAREWELL_SECONDS))
        await session.interrupt()
        handle = session.say(farewell, allow_interruptions=False)
        try:
            await asyncio.wait_for(handle.wait_for_playout(), timeout=FAREWELL_SECONDS)
        except asyncio.TimeoutError:
            pass
        ctx.shutdown(reason="max call duration")

    task = asyncio.create_task(limit())

    async def cancel_limit() -> None:  # shutdown callbacks must be async
        task.cancel()

    ctx.add_shutdown_callback(cancel_limit)


async def contact_center_call(ctx: JobContext, body: dict) -> None:
    """Answer for a Contact Center Pro campaign, with instructions fetched from that app."""
    http = aiohttp.ClientSession()
    try:
        config = await contact_center.start(http, body)
    except (contact_center.ApiError, aiohttp.ClientError, asyncio.TimeoutError, KeyError) as error:
        # Unknown number, used or expired token, or the app is unreachable: leave without speaking.
        log.warning("contact center session refused: %s", error if isinstance(error, contact_center.ApiError) else type(error).__name__)
        await http.close()
        ctx.shutdown(reason="session refused")
        return
    log.info("starting contact center session")
    transcript = contact_center.Transcript(http, config)
    models = config.models
    session = AgentSession(
        stt=inference.STT(model=models.stt, language=models.language),
        llm=models.llm,
        tts=inference.TTS(model=models.tts, voice=models.voice),
        vad=ctx.proc.userdata["vad"],
        turn_handling=turn_handling(),
    )

    @session.on("conversation_item_added")
    def _on_item(event) -> None:
        item = event.item
        role = getattr(item, "role", None)
        if getattr(item, "type", "message") == "message" and role in ("user", "assistant"):
            transcript.line("caller" if role == "user" else "agent", item.text_content or "")

    @session.on("close")
    def _on_close(_event) -> None:
        asyncio.ensure_future(transcript.end("hung_up"))

    async def finish() -> None:
        await transcript.end("ended")
        await http.close()

    ctx.add_shutdown_callback(finish)
    await session.start(room=ctx.room, agent=Agent(instructions=config.instructions), room_options=ROOM_OPTIONS)
    # The agent's own limit, never above this deployment's cap.
    limit = min(config.max_call_seconds or CC_MAX_CALL_SECONDS, CC_MAX_CALL_SECONDS)
    enforce_limit(ctx, session, limit, contact_center.FAREWELL)
    if config.speaks_first:
        session.say(config.greeting, allow_interruptions=True)


@server.rtc_session(agent_name=AGENT_NAME)
async def entrypoint(ctx: JobContext) -> None:
    token = contact_center.voice_token(ctx.job.metadata)
    if token:
        if not contact_center.configured():
            log.warning("contact center call but CC_API_URL / VOICE_AGENT_SECRET are not set")
            ctx.shutdown(reason="not configured")
            return
        await contact_center_call(ctx, {"voiceToken": token, "room": ctx.room.name})
        return
    if contact_center.configured() and not ctx.job.metadata:
        # No dispatch metadata: a phone call from a SIP dispatch rule, or a site with no persona set.
        await ctx.connect()
        caller = await ctx.wait_for_participant()
        if caller.kind == rtc.ParticipantKind.PARTICIPANT_KIND_SIP:
            await contact_center_call(ctx, {
                "dialedNumber": caller.attributes.get("sip.trunkPhoneNumber", ""),
                "callerNumber": caller.attributes.get("sip.phoneNumber", ""),
                "room": ctx.room.name,
            })
            return
    await demo_call(ctx)


async def demo_call(ctx: JobContext) -> None:
    persona_key, persona = resolve(ctx.job.metadata)
    log.info("starting session persona=%s", persona_key)
    session = AgentSession(
        stt=STT_MODEL,
        llm=LLM_MODEL,
        tts=TTS_MODEL,
        vad=ctx.proc.userdata["vad"],
        turn_handling=turn_handling(),
    )
    await session.start(room=ctx.room, agent=Agent(instructions=persona.instructions), room_options=ROOM_OPTIONS)
    enforce_limit(ctx, session, MAX_CALL_SECONDS, persona.farewell)
    # Fixed welcome line: spoken immediately, no LLM round trip. It is also added to the chat context.
    session.say(persona.greeting, allow_interruptions=True)


if __name__ == "__main__":
    agents.cli.run_app(server)
