"""Daily greeting recap (2026-12-01): the greeting recaps the dog's most recent active day (not just
yesterday), says truthfully when it was, falls back to a quiet-stretch line past 14 days, and does not
retell the day the previous greeting already covered."""
import asyncio
from datetime import datetime, timedelta, timezone

import pytest

import app.database as db
from app.voice_agent import events as agent_events

NOW = datetime(2026, 12, 1, 9, 30, tzinfo=timezone.utc)   # a Tuesday morning
DOG = {"id": "dog_t1", "name": "Rex"}
_n = 0


def run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


def ev(days_ago: int, type_: str = "bark_episode"):
    global _n
    _n += 1
    day = (NOW - timedelta(days=days_ago)).replace(hour=14)
    db.insert_event(f"e{_n}", "dog_t1", "robot_t", "user_t1", type_, day.isoformat(), 30.0, {}, "robot",
                    day.date().isoformat())


@pytest.fixture()
def agent(temp_db, monkeypatch):
    seen = {"summary": [], "intents": [], "allow": []}

    class Client:
        def __init__(self, actor, user_id):
            pass

        async def get_summary(self, dog_id, day):
            seen["summary"].append(day)
            return {"date": day, "counts": {"bark_episode": 1}, "totals": {"bark_s": 30}}

    class Brain:
        async def speak_event(self, intent, data, allow_only=None):
            seen["intents"].append(intent)
            seen["allow"].append(allow_only)
            return None   # the fallback line

    monkeypatch.setattr(agent_events, "RelayClient", Client)
    monkeypatch.setattr(agent_events, "get_brain", lambda: Brain())
    return seen


def greet(now=NOW):
    return run(agent_events._greeting_text("user_t1", DOG, now, "started up"))


def test_events_4_days_ago_recapped_as_4_days_ago(agent):
    ev(4)
    ev(4, "status")      # heartbeats are not activity
    ev(1, "status")
    ev(0, "mode_change")
    text, covered = greet()
    assert covered == "2026-11-27" and agent["summary"] == ["2026-11-27"]
    intent = agent["intents"][-1]
    assert "4 days ago" in intent and "Friday 2026-11-27" in intent and "four days ago, on Friday" in intent
    assert "Never say or imply it happened yesterday" in intent


def test_yesterday_unchanged(agent):
    ev(1, "treat")
    ev(5)
    text, covered = greet()
    assert covered == "2026-11-30" and agent["summary"] == ["yesterday", "2026-11-26"]   # + the earlier active day
    assert agent["intents"][-1].startswith(agent_events.BOOT_GREETING_INTENT.split("{")[0])
    assert "summarise yesterday" in agent["intents"][-1]
    assert "Do NOT give any numbers" in agent["intents"][-1] and agent["allow"][-1] == ""


def test_missing_data_is_never_told_as_a_quiet_day(agent, monkeypatch):
    async def nothing(*a):
        return {}
    monkeypatch.setattr(agent_events, "_rollup", nothing)
    for days_ago in (4, 1):
        ev(days_ago)
        text, covered = greet()
        assert text == "Good morning. I'm back on watch with Rex." and covered is None
    assert agent["intents"] == []


def test_recaps_may_only_say_when(agent):
    ev(4)
    greet()
    assert agent["allow"][-1] == "four days ago, on Friday"


def test_nothing_in_14_days_is_a_quiet_stretch(agent):
    ev(15)
    ev(0)   # today's activity is not a completed day to recap
    text, covered = greet()
    assert covered is None and agent["summary"] == []
    assert "quiet stretch" in agent["intents"][-1] and "last 14 days" in agent["intents"][-1]
    assert "quiet" in text.lower()


def test_two_consecutive_quiet_days_not_verbatim(agent):
    text1, covered = greet()
    db.log_greeting("dog_t1", NOW.date().isoformat(), covered, text1)
    text2, _ = greet(NOW + timedelta(days=1))
    assert text2 != text1
    assert f'previous greeting: "{text1}"' in agent["intents"][-1]


def test_same_activity_already_covered_gives_trend_not_retelling(agent):
    ev(3)
    ev(6, "treat")
    text1, covered = greet()
    assert covered == "2026-11-28"
    db.log_greeting("dog_t1", NOW.date().isoformat(), covered, text1)
    agent["summary"].clear()
    text2, covered2 = greet(NOW + timedelta(days=1))
    assert covered2 == "2026-11-28"
    intent = agent["intents"][-1]
    assert "Do NOT retell that day" in intent and text1 in intent
    assert agent["summary"] == ["2026-11-28", "2026-11-25"]   # trend over the recent active days
    assert text2 != text1


def test_greeting_logged_only_from_earlier_days(agent):
    ev(3)
    db.log_greeting("dog_t1", NOW.date().isoformat(), "2026-11-28", "said today already")
    greet()
    assert "Do NOT retell" not in agent["intents"][-1]   # today's own greeting is not "the previous day's"
