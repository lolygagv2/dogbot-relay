"""Dec 26 relay tasks L1-L7: legacy music rows, one play per playback, rejected-row counts,
robot error detail, set_volume, shared event samples, music on interventions."""
import asyncio
import json
from pathlib import Path

import pytest
from fastapi import HTTPException

from app.auth import Actor
from app.mcp_server import authz
from app.models import EVENT_TYPES
from app.services import command_results, event_store, robot_control
from app.voice_agent.tools import PHYSICAL_TOOLS, TOOLS

SAMPLES = Path(__file__).parent / "fixtures" / "event_samples.json"
CONN = Actor(kind="connector", id="claude", user_id="user_t1")
APP = Actor(kind="app", id="user_t1", user_id="user_t1")


def _ev(eid, etype, ts, duration=None, **data):
    return {"event_id": eid, "type": etype, "dog_id": "dog_t1", "ts": ts, "duration_s": duration, "data": data}


def _ingest(events, device="robot_t"):
    return asyncio.run(event_store.ingest_events(events, device_id=device, user_id="user_t1", source="robot",
                                                 notify=False, forward=False))


# ---- L1: the robot's old music row ----

def _legacy(eid="m_old", start="2026-12-24T21:25:13.456Z", end="2026-12-24T21:31:03.531Z"):
    return {"event_id": eid, "type": "music", "dog_id": "dog_t1", "ts": end, "duration_s": None,
            "data": {"start": start, "end": end, "track_class": "calming", "track": "default/mozart_piano.mp3",
                     "id_method": "session"}}


def test_legacy_music_row_is_stored_as_stop(temp_db, caplog):
    ev, reason = event_store.validate_event(_legacy())
    assert reason is None
    assert ev["data"]["action"] == "stop" and ev["data"]["trigger"] == "legacy"
    assert ev["duration_s"] == pytest.approx(350.075)
    with caplog.at_level("WARNING"):
        res = _ingest([_legacy("m1"), _legacy("m2")])
    assert res["rejected"] == [] and res["accepted"] == ["m1", "m2"]
    assert sum("[EVENTS-LEGACY]" in r.message for r in caplog.records) == 1   # once per device
    s = event_store.get_summary("dog_t1", "2026-12-24")
    assert s["totals"]["music_s"] == 700 and s["counts"]["music"] == 2
    assert s["totals"]["music_by_trigger"] == {"legacy": 700}


@pytest.mark.parametrize("data,why", [
    ({"start": "x", "end": "2026-12-24T21:31:03Z", "track": "t"}, "unparsable"),
    ({"start": "2026-12-24T21:31:03Z", "end": "2026-12-24T21:00:00Z", "track": "t"}, "out of range"),
    ({"track": "t"}, "action start|stop"),
])
def test_bad_music_rows_still_rejected(data, why):
    ev, reason = event_store.validate_event(_ev("m", "music", "2026-12-24T21:31:03Z", **data))
    assert ev is None and why in reason


# ---- L2 / L7: one count per play, seconds per trigger, music on interventions ----

def test_one_play_counts_once_and_music_by_trigger(temp_db):
    _ingest([
        _ev("a1", "music", "2026-12-24T10:00:00Z", action="start", track="t", trigger="on_mode_start"),
        _ev("a2", "music", "2026-12-24T10:10:00Z", 600, action="stop", track="t", trigger="on_mode_start"),
        _ev("b1", "music", "2026-12-24T11:00:00Z", action="start", track="t", trigger="silent_guardian"),
        _ev("b2", "music", "2026-12-24T11:05:00Z", 300, action="stop", track="t", trigger="silent_guardian"),
        _ev("c2", "music", "2026-12-24T12:01:00Z", 60, action="stop", track="t"),
    ])
    s = event_store.get_summary("dog_t1", "2026-12-24")
    assert s["counts"]["music"] == 3 and s["totals"]["music_s"] == 960
    assert s["totals"]["music_by_trigger"] == {"on_mode_start": 600, "silent_guardian": 300, "unknown": 60}


def test_duplicate_interventions_dropped_and_music_played_counted(temp_db):
    _ingest([
        _ev("ep", "bark_episode", "2026-12-24T21:23:00Z", 30, bark_count=5, severity="med"),
        # the Dec 24 pair: 23 ms apart, same episode -> only the later (treat) counts
        _ev("i1", "intervention", "2026-12-24T21:23:57.570Z", time="2026-12-24T21:23:57.540Z", kind="music",
            episode_id="ep", music_played=True),
        _ev("i2", "intervention", "2026-12-24T21:25:17.934Z", time="2026-12-24T21:23:57.563Z", kind="treat",
            episode_id="ep"),
        # 90 s later: a separate action, kept
        _ev("i3", "intervention", "2026-12-24T21:25:27.000Z", time="2026-12-24T21:25:27.000Z", kind="music",
            episode_id="ep", music_played=True),
        # no data.time: never dropped
        _ev("i4", "intervention", "2026-12-24T21:25:27.100Z", kind="sound", episode_id="ep"),
    ])
    s = event_store.get_summary("dog_t1", "2026-12-24")
    assert s["counts"]["intervention"] == 3
    assert s["totals"]["interventions_by_kind"] == {"treat": 1, "music": 1, "sound": 1}
    assert s["totals"]["interventions_music_played"] == 1
    assert s["top_episodes"][0]["interventions"] == ["treat", "music", "sound"]


def test_cached_summary_from_before_is_recomputed(temp_db):
    _ingest([_ev("a2", "music", "2026-12-24T10:10:00Z", 600, action="stop", track="t", trigger="at_time")])
    s = event_store.get_summary("dog_t1", "2026-12-24")
    old = {**s, "totals": {k: v for k, v in s["totals"].items() if k != "music_by_trigger"}}
    event_store.upsert_daily_summary("dog_t1", "2026-12-24", s["tz"], old, s["event_count"], s["last_event_ts"])
    assert event_store.get_summary("dog_t1", "2026-12-24")["totals"]["music_by_trigger"] == {"at_time": 600}


# ---- L3: rejected rows are counted and shown ----

def test_rejections_counted_and_returned(robot):
    from app.routers import robot_state as rs_router
    bad = _ev("x1", "music", "2026-12-24T10:00:00Z", track="t")
    _ingest([bad, {**bad, "event_id": "x2"}, _ev("x3", "treat", "2026-12-24T10:00:00Z")])
    rej = event_store.get_rejections("robot_t")
    assert rej["music"]["count"] == 2 and "action start|stop" in rej["music"]["last_reason"]
    assert rej["treat"]["count"] == 1 and rej["music"]["last_at"] >= rej["music"]["first_at"]
    state = asyncio.run(rs_router.get_state("robot_t", APP))
    assert state["event_rejections"]["music"]["count"] == 2
    assert event_store.get_rejections("other_robot") == {}


# ---- L4: the robot's error message reaches the assistant ----

def test_robot_error_message_passed_as_detail():
    from app.routers import dog_identity as di_router
    with pytest.raises(HTTPException) as e:
        di_router._robot_reply({"result": {"success": False, "error": {"code": "exception", "message": "x" * 300}}})
    assert e.value.detail["reason"] == "exception" and e.value.detail["detail"] == "x" * 200
    with pytest.raises(HTTPException) as e:
        di_router._robot_reply({"result": {"success": False, "error": "no_camera"}})
    assert e.value.detail["reason"] == "no_camera" and "detail" not in e.value.detail


# ---- L5: set_volume ----

def test_set_volume_builds_audio_volume(temp_db):
    msg, _ = robot_control.build_robot_message("set_volume", {"volume": 40}, CONN, "dog_t1")
    assert msg["command"] == "audio_volume" and msg["data"] == {"volume": 40, "source": "connector"}


@pytest.mark.parametrize("vol", [-1, 101, 50.5, True, None, "50"])
def test_set_volume_rejects_bad_values(temp_db, vol):
    with pytest.raises(HTTPException) as e:
        robot_control.build_robot_message("set_volume", {"volume": vol}, CONN, "dog_t1")
    assert e.value.status_code == 422 and e.value.detail["code"] == "invalid_value"


def test_set_volume_wiring():
    assert authz.TOOL_SCOPES["set_volume"] == "settings" and "set_volume" not in PHYSICAL_TOOLS
    assert any(t["name"] == "set_volume" for t in TOOLS)
    for kind in ("app", "admin", "agent", "connector"):
        assert "set_volume" in robot_control.ACTOR_ALLOWED[kind]
    assert "set_volume" not in robot_control.ACTOR_ALLOWED["relay"]


@pytest.mark.parametrize("with_id", [True, False])
def test_set_volume_waits_for_command_ack(robot, with_id):
    robot.connect()
    robot.respond = False   # the robot answers audio_volume with command_ack only

    async def main():
        async def ack():
            await asyncio.sleep(0.05)
            sent = robot.sent[-1]
            frame = {"type": "command_ack", "command": "audio_volume", "success": True, "volume": 70}
            if with_id:
                frame["command_id"] = sent["command_id"]
            assert command_results.resolve_ack("robot_t", frame) is not None
        task = asyncio.create_task(ack())
        res = await robot_control.dispatch("dog_t1", "set_volume", {"volume": 70}, CONN)
        await task
        return res
    res = asyncio.run(main())
    assert robot.commands() == ["audio_volume"]
    assert robot_control.volume_tool_result(70, res) == {"ok": True, "volume": 70, "command_id": res["command_id"]}


def test_set_volume_failure_ack_and_clamp():
    async def main():
        command_results.register("c_v1", device_id="robot_t", command="audio_volume")
        command_results.resolve_ack("robot_t", {"type": "command_ack", "command": "audio_volume", "success": False,
                                                "command_id": "c_v1", "error": "not_applied", "volume": 35})
        command_results.register("c_v2", device_id="robot_t", command="audio_volume")
        command_results.resolve_ack("robot_t", {"type": "command_ack", "command": "audio_volume", "success": True,
                                                "command_id": "c_v2", "volume": 100})   # asked 140, clamped
    asyncio.run(main())
    out = robot_control.volume_tool_result(80, {"command_id": "c_v1", "result": command_results.get("c_v1")})
    assert out == {"ok": False, "volume": 35, "command_id": "c_v1", "error": "not_applied",
                   "refused": True, "reason": "not_applied"}
    assert robot_control.volume_tool_result(100, {"result": command_results.get("c_v2")})["volume"] == 100


def test_set_volume_does_not_wake_a_sleeping_robot(robot):
    from app.services import robot_state
    robot.connect()
    robot.asleep = True
    robot_state.update("robot_t", source="robot", asleep=True)
    asyncio.run(robot_control.dispatch("dog_t1", "set_volume", {"volume": 30}, CONN))
    assert robot.commands() == ["audio_volume"] and robot.asleep is True   # no set_sleep false first


def test_ack_for_other_commands_is_left_alone():
    command_results.register("c_other", device_id="robot_t", command="play_sound")
    assert command_results.resolve_ack("robot_t", {"type": "command_ack", "command_id": "c_other"}) is None
    assert command_results.resolve_ack("robot_t", {"type": "command_ack", "command_id": "unknown"}) is None


def test_set_volume_no_answer_is_robot_timeout(robot, monkeypatch):
    from app.services import robot_state
    monkeypatch.setattr(robot_state, "COMMAND_TIMEOUT_S", 0.1)
    robot.connect()
    robot.respond = False
    with pytest.raises(HTTPException) as e:
        asyncio.run(robot_control.dispatch("dog_t1", "set_volume", {"volume": 70}, CONN))
    assert e.value.status_code == 504


# ---- L6: one set of sample events for both repos ----

def test_every_sample_event_is_accepted(temp_db):
    samples = json.loads(SAMPLES.read_text())["samples"]
    covered = {s["type"] for s in samples}
    assert covered == set(EVENT_TYPES) - {"departure", "arrival"}, "one sample per live event type"
    for s in samples:
        ev, reason = event_store.validate_event(s)
        assert reason is None, f"{s['event_id']}: {reason}"
    res = _ingest(samples)
    assert res["rejected"] == []
