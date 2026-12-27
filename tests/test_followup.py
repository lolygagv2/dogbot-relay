"""Follow-up questions after a greeting, and greeting recaps without figures (2026-12-26)."""
import asyncio
import io
from types import SimpleNamespace

import pytest
from fastapi import UploadFile

from app.auth import Actor
from app.services import robot_control
from app.voice_agent import app as agent_app, events, followup
from app.voice_agent.brain import Brain, Memory

ROBOT = agent_app.Caller("user_t1", "robot", "robot_t")


@pytest.fixture(autouse=True)
def fresh():
    followup._open.clear()
    yield
    followup._open.clear()


@pytest.fixture()
def voice(temp_db, monkeypatch):
    v = SimpleNamespace(heard="how many times did she bark", answered=[], spoken=[])

    async def transcribe(*a):
        return v.heard

    async def synth(text, cache_key=None):
        v.spoken.append(text)
        return "c1", "https://x/c1.mp3"

    async def run_text(caller, dog_id, text, want_tts):
        v.answered.append(text)
        return {"text_out": "Twelve.", "audio_url": "https://x/a.mp3", "tools_used": [], "refused": []}, {}

    monkeypatch.setattr(agent_app.stt, "transcribe", transcribe)
    monkeypatch.setattr(agent_app.tts, "synthesize", synth)
    monkeypatch.setattr(agent_app, "_run_text", run_text)
    return v


def ask(cid, caller=ROBOT):
    import json
    f = UploadFile(io.BytesIO(b"RIFF"), filename="u.wav")
    r = asyncio.run(agent_app.utterance(file=f, dog_id="dog_t1", conversation_id=cid, caller=caller))
    return json.loads(r.body)


def test_listens_again_until_the_limit(voice):
    cid = followup.start("user_t1", "robot_t")["conversation_id"]
    got = [ask(cid) for _ in range(followup.MAX_TURNS)]
    assert [g["turns_left"] for g in got] == [4, 3, 2, 1, 0]
    assert [g["listen_again"] for g in got] == [True] * 4 + [False]
    assert ask(cid)["listen_again"] is False


def test_silence_ends_it_without_a_word(voice):
    cid = followup.start("user_t1", "robot_t")["conversation_id"]
    voice.heard = ""
    r = ask(cid)
    assert r["audio_url"] is None and r["listen_again"] is False and voice.spoken == [] and cid not in followup._open
    assert ask(None)["text_out"] == "Sorry, I didn't catch that."   # push-to-talk is unchanged
    voice.heard = "hello"
    assert "listen_again" not in ask(None)


@pytest.mark.parametrize("text,bye", [("No, thank you.", True), ("That\u2019s all, thanks!", True), ("Stop.", True),
                                      ("No thanks, WIM-Z", True), ("Did she stop barking?", False),
                                      ("Thanks, how many treats?", False), ("No barking at all?", False)])
def test_goodbye(voice, text, bye):
    cid = followup.start("user_t1", "robot_t")["conversation_id"]
    voice.heard = text
    r = ask(cid)
    assert r["listen_again"] is (not bye) and bool(voice.answered) is (not bye)


def test_another_robot_or_an_old_id_never_reopens_the_microphone(voice):
    cid = followup.start("user_t1", "robot_t")["conversation_id"]
    assert ask(cid, agent_app.Caller("user_t1", "robot", "other"))["listen_again"] is False
    followup._open[cid]["at"] -= followup.TTL_S + 1
    assert ask(cid)["listen_again"] is False
    assert ask("unknown")["listen_again"] is False


def test_only_the_agent_can_ask_the_robot_to_listen(temp_db):
    la = followup.start("user_t1", "robot_t")
    data = {"url": "https://x/a.mp3", "clip_id": "c", "listen_after": la}
    msg, _ = robot_control.build_robot_message("play_tts", data, Actor(kind="agent", id="agent", user_id="user_t1"), "dog_t1")
    assert msg["command"] == "play_sound" and msg["data"]["listen_after"] == la
    msg, _ = robot_control.build_robot_message("play_tts", data, Actor(kind="relay", id="r", user_id="user_t1"), "dog_t1")
    assert "listen_after" not in msg["data"]


def test_greeting_opens_a_conversation_and_is_remembered(robot, monkeypatch):
    from app.services import robot_state
    from tests.conftest import ELSA
    sent, brain = [], Brain.__new__(Brain)
    brain.memory = Memory()

    class Client:
        def __init__(self, **kw):
            pass

        async def get_status(self, dog_id):
            return {"timezone": "UTC"}

        async def command(self, dog_id, command, data, device_id=None):
            sent.append((dog_id, device_id, data))
            return {"delivered": True}

    async def text(*a):
        return "Good morning. Elsa had a calm day.", "2026-12-25"

    async def synth(t, cache_key=None):
        return "c", "https://x/c.mp3"

    monkeypatch.setattr(events, "RelayClient", Client)
    monkeypatch.setattr(events, "get_brain", lambda: brain)
    monkeypatch.setattr(events, "_greeting_text", text)
    monkeypatch.setattr(events.tts, "synthesize", synth)
    monkeypatch.setattr(events.get_settings(), "agent_boot_greeting_delay_seconds", 0)
    for d in (events._last_spoken, events._greeting_sent):
        d.clear()
    robot_state.update("robot_t", source="app", selected_dog_id=ELSA)

    async def go(event):
        return await events.handle({"event": event, "event_id": event, "device_id": "robot_t", "user_id": "user_t1",
                                    "payload": {"treats_remaining": 2}})
    monkeypatch.setattr(brain, "speak_event", lambda *a, **k: asyncio.sleep(0, "Two left."), raising=False)
    asyncio.run(go("robot_connected"))
    asyncio.run(go("low_hopper"))
    assert sent[0][:2] == (ELSA, "robot_t") and sent[0][2]["listen_after"]["conversation_id"] in followup._open
    assert "listen_after" not in sent[1][2]            # only greetings open the microphone
    mem = brain.memory.get(f"user_t1:{ELSA}")
    assert [m["role"] for m in mem] == ["user", "assistant"] and "2026-12-25" in mem[0]["content"]
    for d in (events._last_spoken, events._greeting_sent):
        d.clear()


def test_recap_with_figures_is_rewritten_or_dropped():
    def brain(*replies):
        b, left = Brain.__new__(Brain), list(replies)

        async def create(*a, **k):
            return SimpleNamespace(stop_reason="end_turn", content=[SimpleNamespace(type="text", text=left.pop(0))])
        b._create = create
        return b

    def say(b, allow):
        return asyncio.run(b.speak_event("data: 12 barks", [{"barks": 12}], allow_only=allow))
    assert say(brain("She barked 12 times.", "She barked a fair bit."), "") == "She barked a fair bit."
    assert say(brain("Twelve barks.", "12 barks."), "") == ""
    assert say(brain("Two days ago she had one long nap."), "two days ago") == "Two days ago she had one long nap."
    assert say(brain("She barked 12 times."), None) == "She barked 12 times."


def test_number_guard_retry_keeps_the_tools(monkeypatch):
    """Opus 5.6 answers 400 if `tools` changes while earlier thinking is sent back."""
    from app.voice_agent import tools as agent_tools
    from app.voice_agent.brain import Memory
    calls = []
    replies = [("tool_use", [SimpleNamespace(type="tool_use", id="t", name="get_dogs", input={})]),
               ("end_turn", [SimpleNamespace(type="text", text="She barked 777 times.")]),
               ("end_turn", [SimpleNamespace(type="text", text="She barked a few times.")])]

    async def create(**kw):
        calls.append(kw)
        stop, content = replies[len(calls) - 1]
        return SimpleNamespace(stop_reason=stop, content=content)

    async def dispatch(ctx, name, args):
        return {"ok": True}
    monkeypatch.setattr(agent_tools, "dispatch", dispatch)
    b = Brain.__new__(Brain)
    b.model, b.memory = "m", Memory()
    b.client = SimpleNamespace(beta=SimpleNamespace(messages=SimpleNamespace(create=create)))
    out = asyncio.run(b.respond(user_text="how was she?", ctx=None, memory_key="k"))
    assert out["text_out"] == "She barked a few times." and out["guard"] == ["regenerated"]
    assert calls[0]["tools"] == calls[1]["tools"] == calls[2]["tools"] and calls[0]["system"] == calls[2]["system"]
    assert calls[2]["tool_choice"] == {"type": "none"} and "tool_choice" not in calls[0]


@pytest.mark.parametrize("text,logprobs,heard", [
    ("いや。", [-3.1, -4.5], ""), ("Hallo,", [-3.2], ""), ("Bum!", [-1.31], ""), ("딱딱딱", [-0.5], ""),      # invented from noise
    ("Did she eat?", [-0.001, -0.0], "Did she eat?"), ("streets", [-0.88, -0.0], "streets"),
    ("Yes.", None, "Yes.")])                                                          # no confidence sent: keep it
def test_words_invented_from_noise_are_ignored(monkeypatch, text, logprobs, heard):
    import httpx
    from app.config import get_settings
    from app.voice_agent import stt
    monkeypatch.setattr(get_settings(), "openai_api_key", "k")
    body = {"text": text, "logprobs": [{"token": "x", "logprob": p} for p in logprobs] if logprobs else None}
    real = httpx.AsyncClient
    monkeypatch.setattr(stt.httpx, "AsyncClient",
                        lambda **kw: real(transport=httpx.MockTransport(lambda r: httpx.Response(200, json=body)), **kw))
    assert asyncio.run(stt.transcribe(b"wav")) == heard


def test_greeting_ends_with_the_question_and_a_joke(monkeypatch):
    from app.voice_agent.prompts import GREETING_QUESTION
    jokes, seen = ["I run on treats I never get.", "Why did the robot nap?", ""], []

    async def speak(intent, data, allow_only=None):
        seen.append((intent, allow_only))
        return jokes[len(seen) - 1]
    monkeypatch.setattr(events, "get_brain", lambda: SimpleNamespace(speak_event=speak))
    events._recent_jokes.clear()
    say = lambda: asyncio.run(events._with_question("Good morning!"))   # noqa: E731
    assert say() == f"Good morning! {GREETING_QUESTION} I run on treats I never get."
    assert say() == f"Good morning! {GREETING_QUESTION}"      # a joke that asks something is left out
    assert say() == f"Good morning! {GREETING_QUESTION}"      # no joke could be written
    assert "I run on treats I never get." in seen[1][0] and seen[0][1] == ""
    events._recent_jokes.clear()
