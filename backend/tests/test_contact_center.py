"""Contact center mode (agent/contact_center.py) against a stand-in for the Contact Center Pro worker API."""
import asyncio
import importlib

import aiohttp
from aiohttp import web

SECRET = "x" * 40


def load(monkeypatch, url):
    monkeypatch.setenv("CC_API_URL", url)
    monkeypatch.setenv("VOICE_AGENT_SECRET", SECRET)
    from agent import contact_center
    return importlib.reload(contact_center)


def test_voice_token_from_metadata(monkeypatch):
    cc = load(monkeypatch, "https://example.test")
    assert cc.voice_token('{"voiceToken": "v1.abc.def"}') == "v1.abc.def"
    assert cc.voice_token('{"persona": "haven"}') is None
    assert cc.voice_token("not json") is None
    assert cc.voice_token(None) is None
    assert cc.voice_token('{"voiceToken": 5}') is None
    assert cc.configured()
    monkeypatch.setenv("VOICE_AGENT_SECRET", "short")
    assert not importlib.reload(cc).configured()


def test_start_and_transcript(monkeypatch):
    seen: list[tuple[str, dict, dict]] = []

    async def sessions(request: web.Request):
        seen.append((request.path, dict(request.headers), await request.json()))
        if request.headers.get("Authorization") != f"Bearer {SECRET}":
            return web.json_response({"code": "invalid_worker_credential"}, status=401)
        return web.json_response({"sessionId": "s1", "sessionToken": "v1.t.m", "agent": {
            "name": "Ava", "instructions": "Be helpful", "greeting": "Hi",
            "models": {"stt": "deepgram/nova-3", "llm": "openai/gpt-4.1-mini", "tts": "cartesia/sonic-3", "voice": "v", "language": "en"}}})

    async def events(request: web.Request):
        seen.append((request.path, dict(request.headers), await request.json()))
        return web.json_response({"accepted": 1, "ended": False})

    async def scenario():
        app = web.Application()
        app.router.add_post("/api/voice/worker/sessions", sessions)
        app.router.add_post("/api/voice/worker/sessions/{id}/events", events)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        cc = load(monkeypatch, f"http://127.0.0.1:{port}")
        async with aiohttp.ClientSession() as http:
            config = await cc.start(http, {"voiceToken": "v1.a.b", "room": "cc-test-1"})
            assert config.greeting == "Hi" and config.models.language == "en"
            assert config.speaks_first and config.max_call_seconds is None  # an older app sends neither
            transcript = cc.Transcript(http, config)
            transcript.line("agent", "Hi")
            transcript.line("caller", "  ")  # blank lines are dropped
            transcript.line("robot", "nope")
            await transcript.end("hung_up")
            await transcript.end("ended")  # only once
            transcript.line("caller", "late")  # nothing after the end
            await transcript.flush()
        await runner.cleanup()
        return seen

    calls = asyncio.run(scenario())
    assert calls[0][2] == {"voiceToken": "v1.a.b", "room": "cc-test-1"}
    posted = [event for path, headers, body in calls[1:] for event in body["events"]]
    assert all(headers["X-Voice-Session"] == "v1.t.m" for _, headers, _ in calls[1:])
    assert posted == [{"type": "line", "speaker": "agent", "text": "Hi"}, {"type": "end", "reason": "hung_up"}]


def test_refused_start_raises(monkeypatch):
    async def scenario():
        app = web.Application()
        async def refuse(_request):
            return web.json_response({"code": "number_not_assigned"}, status=404)

        app.router.add_post("/api/voice/worker/sessions", refuse)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        cc = load(monkeypatch, f"http://127.0.0.1:{site._server.sockets[0].getsockname()[1]}")
        try:
            async with aiohttp.ClientSession() as http:
                await cc.start(http, {"dialedNumber": "+15550000000", "callerNumber": "", "room": "r"})
        except cc.ApiError as error:
            return str(error)
        finally:
            await runner.cleanup()

    assert asyncio.run(scenario()) == "number_not_assigned"


def test_profile_fields(monkeypatch):
    cc = load(monkeypatch, "http://127.0.0.1:1")
    agent = {"name": "Gwen", "instructions": "x", "greeting": "Hi", "speaksFirst": False, "maxCallSeconds": 300,
             "models": {"stt": "a/b", "llm": "a/b", "tts": "a/b", "voice": "v", "language": "en"}}
    config = cc.parse_config({"sessionId": "s", "sessionToken": "t", "agent": agent})
    assert config.speaks_first is False and config.max_call_seconds == 300
    config = cc.parse_config({"sessionId": "s", "sessionToken": "t", "agent": {**agent, "maxCallSeconds": "300"}})
    assert config.max_call_seconds is None
