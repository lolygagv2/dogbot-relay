"""Autonomous checks (2026-12-26): Silent Guardian photo and sound alerts -> photo, Claude, push."""
import asyncio
from datetime import datetime, timedelta, timezone

import pytest
from fastapi import HTTPException

import app.database as db
from app.auth import Actor
from app.services import auto_checks as ac, event_store, push_service, robot_control, robot_state, settings_service
from tests.conftest import BEZIK, ELSA

APP = Actor(kind="app", id="user_t1", user_id="user_t1")
CONN = Actor(kind="connector", id="claude", user_id="user_t1")
IMG = "/api/media/download/x.jpg"


@pytest.fixture()
def home(robot, monkeypatch):
    """A connected robot with Elsa selected; pushes and photo requests are recorded."""
    robot.pushes, robot.photos, robot.photo = [], [], IMG
    robot.seen = {"dog_visible": True, "description": "Elsa is lying by the door"}
    robot.names = []

    async def push(**kw):
        robot.pushes.append(kw)
        return "sent"

    async def describe(url, name):
        robot.names.append(name)
        return robot.seen

    async def photo(dog_id, device_id):
        robot.photos.append((dog_id, device_id))
        return robot.photo

    robot.real_photo = ac._photo
    monkeypatch.setattr(push_service, "send_push", push)
    monkeypatch.setattr(ac, "describe", describe)
    monkeypatch.setattr(ac, "_photo", photo)
    monkeypatch.setattr(ac, "_locks", {})
    return robot


async def start(home, **cfg):
    home.connect()
    await robot_state.select_dog("robot_t", ELSA, "app")
    await settings_service.put_setting(ELSA, "auto_checks", cfg, APP)
    await settle()


async def settle():
    await asyncio.sleep(0.15)
    while ac._tasks:
        await asyncio.gather(*list(ac._tasks))


def sound(label="whine", age_s=0, **data):
    sound.n = getattr(sound, "n", 0) + 1
    return {"event_id": f"snd{sound.n}", "type": "sound_alert", "dog_id": None,
            "ts": (datetime.now(timezone.utc) - timedelta(seconds=age_s)).isoformat(), "data": {"label": label, **data}}


async def hear(*evs, source="robot"):
    res = await event_store.ingest_events(list(evs), device_id="robot_t", user_id="user_t1", source=source)
    await settle()
    return res


async def enter_sg():
    return await robot_control.dispatch(ELSA, "set_mode", {"mode": "silent_guardian"}, CONN, wait_s=2)


def outcomes(dog=ELSA):
    return [r["outcome"] for r in reversed(db.list_notify_log(dog)) if r["rule_id"].startswith("auto_")]


def test_off_by_default(home):
    async def go():
        await start(home)
        await enter_sg()
        await hear(sound())
    asyncio.run(go())
    assert home.photos == [] and home.pushes == []


def test_sg_sends_photo_once_and_mode_does_not_wait(home):
    async def go():
        await start(home, sg_photo=True)
        gate = asyncio.Event()
        real = ac._photo

        async def slow(d, r):
            await gate.wait()
            return await real(d, r)
        ac._photo = slow
        try:
            await enter_sg()
            assert robot_state.get("robot_t")["mode"] == "silent_guardian" and home.pushes == []
            gate.set()
            await settle()
        finally:
            ac._photo = real
    asyncio.run(go())
    assert len(home.pushes) == 1
    p = home.pushes[0]
    assert p["title"] == "Silent Guardian is on" and p["body"] == "Elsa is lying by the door"
    assert p["image_url"].endswith(IMG) and p["image_url"].startswith("http") and p["data"]["kind"] == "silent_guardian"


def test_sg_reported_after_reconnect_is_not_an_entry(home):
    async def go():
        await start(home, sg_photo=True)
        robot_state._first_status_pending.add("robot_t")
        robot_state.on_status("robot_t", {"mode": "silent_guardian"})
        await settle()
    asyncio.run(go())
    assert robot_state.get("robot_t")["mode"] == "silent_guardian" and home.pushes == []


def test_no_dog_and_no_photo_texts(home):
    async def go():
        await start(home, sound_alerts=True)
        home.seen = {"dog_visible": False, "description": ""}
        await hear(sound())
        db_clear()
        home.photo = None
        await hear(sound())
        db_clear()
        home.photo, home.seen = IMG, None
        await hear(sound())

    def db_clear():
        with db.db_connection() as c:
            c.execute("DELETE FROM notify_log")
            c.commit()
    asyncio.run(go())
    assert [p["body"] for p in home.pushes] == ["Dogs are not found", ac.NO_PHOTO_TEXT, "Photo attached"]
    assert home.pushes[1]["image_url"] is None


def test_dog_follows_the_app_selection(home):
    """The name is the dog selected in the app when the check runs, and the opt-in follows the switch."""
    async def go():
        await start(home, sound_alerts=True)
        await hear(sound())
        await robot_state.select_dog("robot_t", BEZIK, "app")
        await settle()
        await hear(sound())
    asyncio.run(go())
    assert home.names == ["Elsa", "Bezik"]
    assert [p["data"]["dog_id"] for p in home.pushes] == [ELSA, BEZIK]


def test_sound_filters(home):
    async def go():
        await start(home, sound_alerts=True, min_confidence=0.6)
        await hear(sound("bark"), sound(confidence=0.4), sound(age_s=600))
        await hear(sound(), source="replay")
        assert home.pushes == []
        await hear(sound("Whine", confidence=0.6))
    asyncio.run(go())
    assert [p["title"] for p in home.pushes] == ["WIM-Z heard: whine"]


def test_cooldown_burst_and_daily_limit(home):
    async def go():
        await start(home, sound_alerts=True, daily_max=2)
        await hear(sound(), sound(), sound())
        assert len(home.pushes) == 1 and outcomes() == ["sent", "suppressed_cooldown", "suppressed_cooldown"]
        for _ in range(2):
            with db.db_connection() as c:   # age the last push past the cooldown, still today
                c.execute("UPDATE notify_log SET created_at = ? WHERE outcome = 'sent'",
                          ((datetime.now(timezone.utc) - timedelta(seconds=61)).isoformat(),))
                c.commit()
            await settings_service.put_setting(ELSA, "auto_checks", {"sound_alerts": True, "daily_max": 2,
                                                                     "cooldown_s": 60}, APP)
            await hear(sound())
    # noon local, so "a minute ago" is never yesterday
    noon = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=1)
    settings_local, settings_service.local_now = settings_service.local_now, lambda d: noon
    try:
        asyncio.run(go())
    finally:
        settings_service.local_now = settings_local
    assert len(home.pushes) == 2 and outcomes()[-1] == "suppressed_daily_max"


def test_quiet_hours_hold_the_sg_photo_not_the_sound(home, monkeypatch):
    monkeypatch.setattr(settings_service, "in_quiet_hours", lambda *a: True)

    async def go():
        await start(home, sg_photo=True, sound_alerts=True)
        await enter_sg()
        await settle()
        assert home.photos == [] and outcomes() == ["suppressed_quiet"]
        await hear(sound())
    asyncio.run(go())
    assert len(home.pushes) == 1


def test_real_photo_path(home, monkeypatch):
    async def fake(dog_id, command, data, actor, **kw):
        assert (command, actor.kind, kw["device_id"]) == ("take_photo", "relay", "robot_t")
        robot_control.build_robot_message(command, data, actor, dog_id)   # allowed for the relay
        return {"result": {"success": True, "result": {"image_url": IMG}}}

    async def go():
        await start(home)
        monkeypatch.setattr(robot_control, "dispatch", fake)
        assert await home.real_photo(ELSA, "robot_t") == IMG
        robot_state.update("robot_t", source="robot", asleep=True)
        assert await home.real_photo(ELSA, "robot_t") is None   # never wakes the robot

        async def boom(*a, **k):
            raise HTTPException(status_code=409, detail={"code": "robot_offline"})
        monkeypatch.setattr(robot_control, "dispatch", boom)
        robot_state.update("robot_t", source="robot", asleep=False)
        assert await home.real_photo(ELSA, "robot_t") is None
    asyncio.run(go())


def test_only_the_owner_app_can_opt_in(home):
    async def go():
        with pytest.raises(HTTPException) as e:
            await settings_service.put_setting(ELSA, "auto_checks", {"sg_photo": True}, CONN)
        assert e.value.detail["guard"] == "auto_checks_app_only"
        await settings_service.put_setting(ELSA, "auto_checks", {"sg_photo": True}, APP)
        assert settings_service.get_value(BEZIK, "auto_checks")["sg_photo"] is True   # account-wide
        await settings_service.reset_setting(ELSA, "auto_checks", APP)
        assert settings_service.get_value(BEZIK, "auto_checks")["sg_photo"] is False
    asyncio.run(go())


def test_sound_alert_validation(temp_db):
    assert event_store.validate_event(sound(label=""))[1] == "sound_alert requires data.label"
    assert event_store.validate_event(sound(confidence="high"))[1]
    assert event_store.validate_event(sound(label="Loud noise"))[0]["data"]["label"] == "loud_noise"


def test_full_photo_address_from_the_robot(home, monkeypatch):
    """take_photo answers with the full address: Claude must get the file, the push one valid link."""
    from app.services import media_files
    base = ac.get_settings().public_base_url.rstrip("/")
    assert media_files.filename_from_url(base + IMG) == media_files.filename_from_url(IMG) == "x.jpg"
    assert media_files.filename_from_url("https://evil.example" + IMG) is None
    home.photo = base + IMG

    async def go():
        await start(home, sg_photo=True)
        await enter_sg()
        await settle()
    asyncio.run(go())
    assert home.names == ["Elsa"] and home.pushes[0]["image_url"] == base + IMG
    assert home.pushes[0]["data"]["image_url"] == IMG
