"""Dog Identity v1 (contract 1.0, 2026-12-01): relay acceptance A1-A3, B1-B4, C1-C4, D1-D4, E1, E3, F1-F3.

The MCP tools run against the real relay routes in-process (httpx ASGI transport); the robot is the
FakeRobot from conftest.py with replies for the five new commands. E2 needs a real camera (robot side)."""
import asyncio
import io
import json
import time
import uuid
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from fastapi import HTTPException

import app.database as db
from tests.conftest import BEZIK, ELSA

DEV = "robot_t"
CLIENT_ID = "client_claude"


def run(c):
    return asyncio.run(c)


def jpeg(w=1600, h=1200, gps=False) -> bytes:
    from PIL import Image
    img = Image.new("RGB", (w, h), (180, 120, 60))
    out = io.BytesIO()
    if gps:
        exif = Image.Exif()
        exif[0x010F] = "PhoneMaker"
        exif[0x8825] = {1: "N", 2: (40.0, 44.0, 0.0), 3: "W", 4: (73.0, 59.0, 0.0)}
        img.save(out, format="JPEG", exif=exif)
    else:
        img.save(out, format="JPEG")
    return out.getvalue()


@pytest.fixture()
def idrig(robot, monkeypatch, tmp_path):
    """Flag on, media in tmp, a registered assistant 'Claude', in-process relay for RelayClient,
    a robot that answers the identity commands, and recorded pushes."""
    from app.config import get_settings
    from app.main import app
    from app.mcp_server import oauth_db
    from app.services import push_service, relay_client
    s = get_settings()
    monkeypatch.setattr(s, "dog_identity_enabled", True)
    monkeypatch.setattr(s, "media_storage_dir", str(tmp_path / "media"))
    monkeypatch.setattr(s, "public_base_url", "https://api.test")
    oauth_db.save_client({"client_id": CLIENT_ID, "client_name": "Claude", "redirect_uris": []})

    real_async_client = httpx.AsyncClient
    monkeypatch.setattr(relay_client.httpx, "AsyncClient",
                        lambda timeout=None, **kw: real_async_client(transport=httpx.ASGITransport(app=app),
                                                                     base_url="http://relay", timeout=timeout))
    pushes = []

    async def fake_push(user_id, app_type, title, body, data=None, image_url=None):
        pushes.append({"user_id": user_id, "title": title, "body": body, "data": data})
        return "sent"
    monkeypatch.setattr(push_service, "send_push", fake_push)

    rig = {"robot": robot, "pushes": pushes, "media": tmp_path / "media", "replies": {}, "override": None}
    original = robot._answer

    async def answer(message):
        from app.routers import websocket as ws
        cmd, d = message["command"], message.get("data") or {}
        if cmd not in ("set_dog_override", "clear_dog_override", "scan_for_dogs", "look_at", "name_call", "take_photo"):
            return await original(message)
        await asyncio.sleep(0.02)
        success, result, error = True, {}, None
        if cmd == "set_dog_override":
            exp = datetime.now(timezone.utc) + timedelta(minutes=d["minutes"])
            rig["override"] = d
            result = {"override_id": d["override_id"], "override_dog_id": d["dog_id"],
                      "override_expires_at": exp.strftime("%Y-%m-%dT%H:%M:%S.000Z"),
                      "active_dog_id": d["dog_id"], "active_dog_source": "override"}
        elif cmd == "clear_dog_override":
            result = {"cleared": rig["override"] is not None}
            if rig["override"]:
                await post_events([{"event_id": f"ov-{uuid.uuid4()}", "type": "dog_override",
                                    "dog_id": rig["override"]["dog_id"], "ts": datetime.now(timezone.utc).isoformat(),
                                    "data": {"action": "cleared", "override_id": rig["override"]["override_id"],
                                             "cleared_by": d["cleared_by"], "id_method": "explicit"}}])
            rig["override"] = None
        elif cmd == "scan_for_dogs":
            scan_id = str(uuid.uuid4())
            for n in (1, 2):
                name = media_file(rig, jpeg(400, 300))
                await upload({"type": "photo_upload", "kind": "scan_crop", "scan_id": scan_id, "index": n,
                              "image_url": f"/api/media/download/{name}", "light_level": 80, "ir_mode": False,
                              "pan_deg": -45 + 45 * n, "tilt_deg": 0})
            result = {"scan_id": scan_id, "partial": False, "duration_ms": 8200, "positions": 7, "light_level": 80,
                      "ir_mode": False, "detections": [
                          {"n": 1, "frame_index": 1, "pan_deg": 0, "tilt_deg": 0, "offset_deg": 12.5, "box_h_frac": 0.4, "conf": 0.83},
                          {"n": 2, "frame_index": 2, "pan_deg": 45, "tilt_deg": 0, "offset_deg": -3.0, "box_h_frac": 0.3, "conf": 0.61}]}
        elif cmd == "look_at":
            result = {"pan": d["pan_deg"], "tilt": d["tilt_deg"], "limit_reached": False}
        elif cmd == "name_call":
            result = {"played": True, "voice": "wimz_voice"}
        elif cmd == "take_photo":
            name = media_file(rig, jpeg(1280, 720))
            result = {"image_url": f"/api/media/download/{name}"}
        rig["replies"].setdefault(cmd, []).append(d)
        await ws._handle_robot_command_result(DEV, {"type": "command_result", "command_id": message["command_id"],
                                                    "command": cmd, "success": success, "result": result,
                                                    "error": error, "duration_ms": 20})
    monkeypatch.setattr(robot, "_answer", answer)
    yield rig


def media_file(rig, raw: bytes) -> str:
    from app.services import media_files
    name = f"{DEV}_{uuid.uuid4().hex[:8]}.jpg"
    (media_files.media_dir() / name).write_bytes(raw)
    return name


class FakeWS:
    def __init__(self):
        self.sent = []

    async def send_json(self, m):
        self.sent.append(m)


async def upload(msg: dict) -> dict:
    from app.routers import websocket as ws
    sock = FakeWS()
    await ws._handle_photo_upload(DEV, msg, sock)
    return sock.sent[-1]


async def post_events(events: list[dict]) -> dict:
    from app.services import event_store
    return await event_store.ingest_events(events, device_id=DEV, user_id="user_t1", source="robot",
                                           notify=False, forward=False)


def treat(dog_id=ELSA, evidence_id=None, minutes_ago=5, event_id=None) -> dict:
    data = {"source": "auto", "reason": "silent_guardian_unprompted_quiet", "id_method": "session"}
    if evidence_id:
        data["evidence_id"] = evidence_id
    return {"event_id": event_id or str(uuid.uuid4()), "type": "treat", "dog_id": dog_id,
            "ts": (datetime.now(timezone.utc) - timedelta(minutes=minutes_ago)).isoformat(), "data": data}


async def three_stills(rig, evidence_id: str) -> list[dict]:
    acks = []
    for i, off in enumerate((12, 2010, 5003)):
        name = media_file(rig, jpeg(1024, 768))
        acks.append(await upload({"type": "photo_upload", "kind": "treat_evidence", "evidence_id": evidence_id,
                                  "index": i, "image_url": f"/api/media/download/{name}", "offset_ms": off,
                                  "light_level": 88, "ir_mode": False, "pan_deg": 0, "tilt_deg": 0,
                                  "detections": [{"x": 0.41, "y": 0.52, "w": 0.3, "h": 0.38, "conf": 0.83}]}))
    return acks


def app_actor(user="user_t1"):
    from app.auth import Actor
    return Actor(kind="app", id=user, user_id=user)


def conn_actor(user="user_t1"):
    from app.auth import Actor
    return Actor(kind="connector", id=CLIENT_ID, user_id=user)


async def events_for(dog_id, **kw) -> list[dict]:
    from app.routers import event_store as routes
    return (await routes.get_dog_events(dog_id, since=None, until=None, type=kw.get("type"), limit=100,
                                        order="desc", actor=app_actor()))["events"]


def tools(monkeypatch, scopes=("read", "settings", "physical", "photos", "camera", "identity")):
    """The MCP server's tools, with a token for user_t1 / Claude holding `scopes`."""
    from mcp.server.auth.provider import AccessToken
    from mcp.server.mcpserver import MCPServer
    from app.mcp_server import authz, tools as mt
    tok = AccessToken(token="t", client_id=CLIENT_ID, scopes=list(scopes), expires_at=None, subject="user_t1",
                      claims={"client_name": "Claude"})
    monkeypatch.setattr(authz, "get_access_token", lambda: tok)
    srv = MCPServer(name="t")
    mt.register_tools(srv)
    return lambda name: srv._tool_manager.get_tool(name).fn


def _json(blocks) -> dict:
    return json.loads(next(b for b in blocks if isinstance(b, str) and b.startswith("{")))


# ------------------------------------------------------------------------- L1: stills

def test_a1_stills_then_event_and_event_then_stills(idrig):
    async def main():
        ev1 = str(uuid.uuid4())
        acks = await three_stills(idrig, ev1)
        assert all(a["ok"] and a["evidence_id"] == ev1 and a["photo_id"] for a in acks)
        t1 = treat(evidence_id=ev1)
        await post_events([t1])
        ev2 = str(uuid.uuid4())
        t2 = treat(evidence_id=ev2, minutes_ago=3)
        await post_events([t2])
        await three_stills(idrig, ev2)
        got = {e["event_id"]: e for e in await events_for(ELSA, type="treat")}
        for t in (t1, t2):
            assert got[t["event_id"]]["photo_count"] == 3 and got[t["event_id"]]["has_photo"] is True
    run(main())


def test_a2_same_still_twice_one_row(idrig):
    async def main():
        name = media_file(idrig, jpeg())
        msg = {"type": "photo_upload", "kind": "treat_evidence", "evidence_id": "e-dup", "index": 1,
               "image_url": f"/api/media/download/{name}"}
        a, b = await upload(msg), await upload(msg)
        assert a["ok"] and not a["duplicate"] and b["ok"] and b["duplicate"] and a["photo_id"] == b["photo_id"]
        with db.db_connection() as c:
            assert c.execute("SELECT COUNT(*) FROM photo WHERE group_id = 'e-dup'").fetchone()[0] == 1
    run(main())


def test_photo_upload_rejects_another_robots_file(idrig):
    async def main():
        ack = await upload({"type": "photo_upload", "kind": "treat_evidence", "evidence_id": "x", "index": 0,
                            "image_url": "/api/media/download/other_robot_1234.jpg"})
        assert ack["ok"] is False and ack["error"] == "image_not_from_this_robot"
    run(main())


def test_a3_take_photo_photo_id_accepted_by_save_reference_photo(idrig, monkeypatch):
    tool = tools(monkeypatch)
    idrig["robot"].connect()

    async def main():
        blocks = await tool("take_photo")(dog_id=ELSA)
        res = _json(blocks)
        assert res["ok"] and res["photo_id"]
        ref = await tool("save_reference_photo")(dog_id=ELSA, photo_id=res["photo_id"])
        assert ref["ok"] and ref["camera"] == "robot" and ref["added_by"] == "assistant:Claude"
        assert ref["owner_confirmed"] is False
    run(main())


def test_unlinked_stills_expire_after_24h(idrig):
    async def main():
        await three_stills(idrig, "never-linked")
    run(main())
    from app.services import dog_identity
    with db.db_connection() as c:
        c.execute("UPDATE photo SET created_at = ? WHERE group_id = 'never-linked'",
                  ((datetime.now(timezone.utc) - timedelta(hours=25)).isoformat(),))
        c.commit()
    assert dog_identity.expire_photos()["deleted"] == 3


# ------------------------------------------------------------------------- L2: identity card

def test_b1_phone_upload_resized_and_exif_stripped(idrig):
    from PIL import Image
    from fastapi import UploadFile
    from app.routers import dog_identity as routes
    from app.services import dog_identity
    raw = jpeg(4000, 3000, gps=True)
    assert Image.open(io.BytesIO(raw)).getexif().get(0x8825) is not None
    ref = run(routes.post_reference(ELSA, UploadFile(file=io.BytesIO(raw), filename="p.jpg"), actor=app_actor()))
    assert ref["camera"] == "phone" and ref["owner_confirmed"] is True and ref["added_by"] == "owner"
    stored = dog_identity.photo_bytes(dog_identity.get_photo(ref["photo_id"]))
    img = Image.open(io.BytesIO(stored))
    assert max(img.size) <= 1024 and len(img.getexif()) == 0 and "exif" not in img.info


def test_b2_marks_500_ok_501_refused(idrig):
    from app.routers import dog_identity as routes
    with pytest.raises(HTTPException) as e:
        run(routes.put_marks(ELSA, {"marks_owner": "x" * 501}, actor=app_actor()))
    assert e.value.status_code == 422
    out = run(routes.put_marks(ELSA, {"marks_owner": "y" * 500}, actor=app_actor()))
    assert out["marks_owner"] == "y" * 500 and out["marks_assistant"] == ""


def test_b3_reference_limit_for_app_and_tool(idrig, monkeypatch):
    from fastapi import UploadFile
    from app.routers import dog_identity as routes
    for _ in range(6):
        run(routes.post_reference(BEZIK, UploadFile(file=io.BytesIO(jpeg(300, 200)), filename="p.jpg"),
                                  actor=app_actor()))
    with pytest.raises(HTTPException) as e:
        run(routes.post_reference(BEZIK, UploadFile(file=io.BytesIO(jpeg(300, 200)), filename="p.jpg"),
                                  actor=app_actor()))
    assert e.value.detail["reason"] == "reference_limit"
    from app.services import dog_identity
    pid = dog_identity.register_snapshot(media_file(idrig, jpeg()), "user_t1", DEV)
    res = run(tools(monkeypatch)("save_reference_photo")(dog_id=BEZIK, photo_id=pid))
    assert res["refused"] and res["reason"] == "reference_limit"


def test_b4_other_accounts_dog_is_not_found_everywhere(idrig, monkeypatch):
    from mcp.server.mcpserver.exceptions import ToolError
    from fastapi import UploadFile
    from app.routers import dog_identity as routes
    db.create_user("user_x", "x@example.com", "x")
    db.create_dog(dog_id="dog_x", name="Other", user_id="user_x")
    db.add_user_dog("user_x", "dog_x", "owner")
    calls = [lambda: routes.get_identity("dog_x", actor=app_actor()),
             lambda: routes.put_marks("dog_x", {"marks_owner": "a"}, actor=app_actor()),
             lambda: routes.post_reference("dog_x", UploadFile(file=io.BytesIO(jpeg()), filename="p.jpg"), actor=app_actor()),
             lambda: routes.confirm_reference("dog_x", "r", actor=app_actor()),
             lambda: routes.delete_reference("dog_x", "r", actor=app_actor())]
    for c in calls:
        with pytest.raises(HTTPException) as e:
            run(c())
        assert e.value.detail["code"] == "dog_access_denied"   # the existing dog endpoints' answer
    tool = tools(monkeypatch)
    for name, kw in (("get_dog_identity", {"dog_ids": ["dog_x"]}), ("set_dog_marks", {"dog_id": "dog_x", "text": "a"}),
                     ("save_reference_photo", {"dog_id": "dog_x", "photo_id": "p"})):
        with pytest.raises(ToolError, match="not linked to your WIM-Z account"):
            run(tool(name)(**kw))


def test_get_dog_identity_labels_images(idrig, monkeypatch):
    from fastapi import UploadFile
    from app.routers import dog_identity as routes
    run(routes.post_reference(ELSA, UploadFile(file=io.BytesIO(jpeg(2000, 1000)), filename="p.jpg"), actor=app_actor()))
    blocks = run(tools(monkeypatch)("get_dog_identity")(dog_ids=[ELSA]))
    res = _json(blocks)
    assert res["image_count"] == 1 and res["dogs"][0]["references"][0]["image_number"] == 1
    assert blocks[1] == "Image 1: Elsa, reference 1 of 1, phone camera, light unknown, owner confirmed"


# ------------------------------------------------------------------------- L3: attribution

def _summary(dog):
    from app.services import event_store
    return event_store.get_summary(dog, event_store.resolve_date(dog, "today"))["totals"]


def _attr(event_id, outcome, by=None, conf=0.9, actor=None):
    from app.routers import dog_identity as routes
    return run(routes.post_attribution(event_id, {"outcome": outcome, "eaten_by_dog_id": by, "confidence": conf,
                                                  "photo_index": 1}, actor=actor or conn_actor()))


def test_c1_c2_c3_attribution_moves_credit(idrig):
    eid = str(uuid.uuid4())

    async def setup():
        await three_stills(idrig, "ev-c")
        await post_events([treat(ELSA, evidence_id="ev-c", minutes_ago=1, event_id=eid)])
    run(setup())
    elsa0, bezik0 = _summary(ELSA), _summary(BEZIK)

    # C2 first: a low-confidence row changes nothing
    out = _attr(eid, "eaten", BEZIK, conf=0.60)
    assert out["effective_dog_id"] == ELSA and out["eaten_outcome"] is None and out["eaten_source"] is None

    # C1
    out = _attr(eid, "eaten", BEZIK, conf=0.90)
    assert out["intended_for_dog_id"] == ELSA and out["effective_dog_id"] == BEZIK and out["eaten_source"] == "assistant"
    bz = {e["event_id"]: e for e in run(events_for(BEZIK, type="treat"))}
    assert bz[eid]["intended_for_dog_id"] == ELSA and bz[eid]["effective_dog_id"] == BEZIK
    assert eid in {e["event_id"] for e in run(events_for(ELSA, type="treat"))}
    elsa1, bezik1 = _summary(ELSA), _summary(BEZIK)
    assert elsa1["treats"] == elsa0["treats"] - 1 and bezik1["treats"] == bezik0["treats"] + 1
    assert elsa1["treats_intended"] == elsa0["treats_intended"] and elsa1["treats_reviewed"] == 1
    assert db.get_event(eid)["dog_id"] == ELSA and db.get_event(eid)["data"]["id_method"] == "session"

    # C3: owner not_eaten wins, a later confident assistant row does not change it
    from app.routers import dog_identity as routes
    out = run(routes.post_attribution(eid, {"outcome": "not_eaten", "eaten_by_dog_id": None}, actor=app_actor()))
    assert out["effective_dog_id"] is None and out["eaten_source"] == "owner" and out["eaten_confidence"] == 1.0
    out = _attr(eid, "eaten", BEZIK, conf=0.99)
    assert out["effective_dog_id"] is None and out["eaten_source"] == "owner"
    assert _summary(BEZIK)["treats"] == bezik0["treats"] and _summary(ELSA)["treats"] == elsa0["treats"] - 1


def test_c4_no_evidence_for_assistant_but_owner_may(idrig):
    eid = str(uuid.uuid4())
    run(post_events([treat(ELSA, event_id=eid)]))
    with pytest.raises(HTTPException) as e:
        _attr(eid, "eaten", BEZIK, conf=0.9)
    assert e.value.detail["reason"] == "no_evidence"
    from app.routers import dog_identity as routes
    out = run(routes.post_attribution(eid, {"outcome": "eaten", "eaten_by_dog_id": BEZIK}, actor=app_actor()))
    assert out["effective_dog_id"] == BEZIK and out["photo_count"] == 0


def test_attribution_validation(idrig):
    eid = str(uuid.uuid4())

    async def setup():
        await three_stills(idrig, "ev-v")
        await post_events([treat(ELSA, evidence_id="ev-v", event_id=eid)])
        await post_events([{"event_id": "bark-1", "type": "bark_episode", "dog_id": ELSA,
                            "ts": datetime.now(timezone.utc).isoformat(), "duration_s": 5,
                            "data": {"bark_count": 3, "severity": "low"}}])
    run(setup())
    for body, reason in (({"outcome": "eaten", "eaten_by_dog_id": None}, None),
                         ({"outcome": "not_eaten", "eaten_by_dog_id": BEZIK}, "eaten_by_dog_id_must_be_null"),
                         ({"outcome": "maybe"}, "invalid_outcome")):
        with pytest.raises(HTTPException) as e:
            from app.routers import dog_identity as routes
            run(routes.post_attribution(eid, {**body, "confidence": 0.9}, actor=conn_actor()))
        if reason:
            assert e.value.detail["reason"] == reason
    with pytest.raises(HTTPException) as e:
        _attr("bark-1", "eaten", BEZIK)
    assert e.value.detail["reason"] == "not_a_treat_event"


def test_unreviewed_and_evidence_tools(idrig, monkeypatch):
    eid = str(uuid.uuid4())

    async def setup():
        await three_stills(idrig, "ev-u")
        await post_events([treat(ELSA, evidence_id="ev-u", event_id=eid)])
    run(setup())
    tool = tools(monkeypatch)
    res = run(tool("get_unreviewed_treats")())
    assert [t["event_id"] for t in res["treats"]] == [eid] and res["treats"][0]["intended_for_name"] == "Elsa"
    blocks = run(tool("get_treat_evidence")(event_id=eid))
    ev = _json(blocks)
    assert [s["photo_index"] for s in ev["stills"]] == [0, 1, 2] and ev["stills"][0]["detections"][0]["conf"] == 0.83
    assert blocks[1] == "Still 0: +0.0 s" and blocks[3] == "Still 1: +2.0 s" and blocks[5] == "Still 2: +5.0 s"
    out = run(tool("set_treat_attribution")(event_id=eid, outcome="cant_tell", confidence=0.5))
    assert out["ok"] and out["effective_dog_id"] == ELSA
    assert run(tool("get_unreviewed_treats")())["treats"] == []


# ------------------------------------------------------------------------- L4: override

def test_d1_offline_refused_and_nothing_appears_later(idrig, monkeypatch):
    tool = tools(monkeypatch)
    res = run(tool("set_dog_override")(dog_id=ELSA, reason="Bezik ate the last 3 treats", minutes=5))
    assert res["refused"] and res["reason"] == "robot_offline"
    idrig["robot"].connect()
    assert "set_dog_override" not in idrig["robot"].commands()
    st = run(tool("get_robot_status")(dog_id=ELSA))
    assert st["override_id"] is None


def test_d2_d3_override_set_status_alert_event_then_owner_clear(idrig, monkeypatch):
    tool = tools(monkeypatch)
    idrig["robot"].connect()
    res = run(tool("set_dog_override")(dog_id=ELSA, reason="Bezik ate the last 3 treats", minutes=5))
    assert res["ok"] and res["override_dog_id"] == ELSA and res["active_dog_source"] == "override"
    sent = idrig["replies"]["set_dog_override"][0]
    assert sent["minutes"] == 5 and sent["set_by"] == "assistant:Claude" and uuid.UUID(sent["override_id"]).version == 7
    st = run(tool("get_robot_status")(dog_id=ELSA))
    assert all(st[k] for k in ("override_id", "override_dog_id", "override_expires_at", "override_set_by",
                               "override_reason", "active_dog_id", "active_dog_source"))
    body = idrig["pushes"][-1]["body"]
    assert body.startswith("Claude switched the active dog to Elsa until ") and \
        body.endswith(". Reason: Bezik ate the last 3 treats")
    # the robot's own set event lands in get_events
    run(post_events([{"event_id": "ov-set", "type": "dog_override", "dog_id": ELSA,
                      "ts": datetime.now(timezone.utc).isoformat(),
                      "data": {"action": "set", "override_id": sent["override_id"], "minutes": 5,
                               "set_by": "assistant:Claude", "reason": sent["reason"], "cleared_by": None,
                               "id_method": "explicit"}}]))
    evs = run(tool("get_events")(dog_id=ELSA, type="dog_override"))["events"]
    assert evs[0]["data"]["action"] == "set"
    # D3
    from app.routers import dog_identity as routes
    assert run(routes.clear_override_app(actor=app_actor())) == {"cleared": True}
    assert idrig["replies"]["clear_dog_override"][-1]["cleared_by"] == "owner_app"
    ev = run(tool("get_events")(dog_id=ELSA, type="dog_override"))["events"][0]
    assert ev["data"]["action"] == "cleared" and ev["data"]["cleared_by"] == "owner_app"
    assert run(tool("get_robot_status")(dog_id=ELSA))["override_id"] is None


@pytest.mark.parametrize("minutes", [4, 721])
def test_d4_minutes_out_of_range(idrig, monkeypatch, minutes):
    idrig["robot"].connect()
    res = run(tools(monkeypatch)("set_dog_override")(dog_id=ELSA, reason="r", minutes=minutes))
    assert res["refused"] and res["reason"] == "invalid_minutes"


# ------------------------------------------------------------------------- L5: scan, look_at, call_dog

def test_e1_scan_returns_crops_with_photo_ids_save_reference_accepts(idrig, monkeypatch):
    tool = tools(monkeypatch)
    idrig["robot"].connect()
    blocks = run(tool("scan_for_dogs")(dog_id=ELSA))
    res = _json(blocks)
    dets = res["detections"]
    assert [d["n"] for d in dets] == [1, 2] and all(d["photo_id"] for d in dets)
    assert blocks[1] == "Dog 1: pan 0, offset 12.5, conf 0.83" and blocks[3] == "Dog 2: pan 45, offset -3.0, conf 0.61"
    ref = run(tool("save_reference_photo")(dog_id=BEZIK, photo_id=dets[0]["photo_id"]))
    assert ref["ok"]
    again = run(tool("scan_for_dogs")(dog_id=ELSA))
    assert _json(again)["reason"] == "rate_limited"


def test_look_at_passes_through(idrig, monkeypatch):
    idrig["robot"].connect()
    res = run(tools(monkeypatch)("look_at")(dog_id=ELSA, pan_deg=12.5, tilt_deg=0))
    assert res["ok"] and res["pan"] == 12.5 and res["limit_reached"] is False, res


def test_e3_call_dog_quiet_hours_same_reason_as_speak(idrig, monkeypatch):
    from app.services import settings_service
    monkeypatch.setattr(settings_service, "in_quiet_hours", lambda dog_id, local_dt=None: True)
    idrig["robot"].connect()
    tool = tools(monkeypatch)
    a = run(tool("call_dog")(dog_id=ELSA))
    b = run(tool("speak")(dog_id=ELSA, text="hello"))
    assert a["refused"] and a["reason"] == b["reason"] and a.get("guard") == b.get("guard") == "speak_quiet_hours"


def test_call_dog_sends_name_call_with_fallback_and_limits_3_per_minute(idrig, monkeypatch):
    from app.voice_agent import tts
    from app.services import settings_service
    monkeypatch.setattr(settings_service, "in_quiet_hours", lambda dog_id, local_dt=None: False)

    async def synth(text, cache_key=None):
        return "c1", f"https://api.test/clip/{text}.mp3"
    monkeypatch.setattr(tts, "synthesize", synth)
    idrig["robot"].connect()
    tool = tools(monkeypatch)
    for _ in range(3):
        assert run(tool("call_dog")(dog_id=BEZIK)) == {"ok": True, "played": True, "voice": "wimz_voice"}
    assert run(tool("call_dog")(dog_id=BEZIK))["reason"] == "rate_limited"
    sent = idrig["replies"]["name_call"][0]
    assert sent["dog_id"] == BEZIK and sent["dog_name"] == "Bezik" and sent["fallback_url"].endswith("Bezik.mp3")
    assert "call_dog" not in idrig["robot"].commands()


# ------------------------------------------------------------------------- L6: flag, scopes, audit

def test_f1_flag_off_changes_nothing(robot, monkeypatch):
    from app.config import get_settings
    from app.routers import event_store as routes
    monkeypatch.setattr(get_settings(), "dog_identity_enabled", False)
    run(post_events([treat(ELSA, evidence_id="ev-off")]))
    ev = run(events_for(ELSA, type="treat"))[0]
    assert not set(ev) & {"photo_count", "effective_dog_id", "has_photo", "intended_for_dog_id"}
    assert "treats_intended" not in _summary(ELSA)
    st = run(routes.get_dog_status(ELSA, actor=app_actor()))
    assert "override_id" not in st and "dog_identity_enabled" not in st
    from app.routers import dog_identity as identity_routes
    with pytest.raises(HTTPException) as e:
        run(identity_routes.get_identity(ELSA, actor=app_actor()))
    assert e.value.detail["reason"] == "feature_disabled"
    names = set()
    from mcp.server.mcpserver import MCPServer
    from app.mcp_server import tools as mt
    srv = MCPServer(name="t")
    mt.register_tools(srv)
    names = {t.name for t in srv._tool_manager.list_tools()}
    assert not names & {"get_dog_identity", "call_dog", "scan_for_dogs", "set_dog_override"}
    from app.services import event_store
    _, reason = event_store.validate_event({"event_id": "x", "type": "dog_scan", "ts": datetime.now(timezone.utc).isoformat()})
    assert reason == "unknown type 'dog_scan'"


def test_f2_without_identity_scope_writes_refused_reads_work(idrig, monkeypatch):
    from mcp.server.mcpserver.exceptions import ToolError
    tool = tools(monkeypatch, scopes=("read", "settings", "physical", "photos", "camera"))
    for name, kw in (("set_dog_marks", {"dog_id": ELSA, "text": "a"}),
                     ("save_reference_photo", {"dog_id": ELSA, "photo_id": "p"}),
                     ("set_treat_attribution", {"event_id": "e", "outcome": "cant_tell", "confidence": 0.5})):
        with pytest.raises(ToolError, match="'identity' permission"):
            run(tool(name)(**kw))
    assert _json(run(tool("get_dog_identity")(dog_ids=[ELSA])))["dogs"][0]["dog_id"] == ELSA
    assert run(tool("get_unreviewed_treats")())["treats"] == []


def test_f3_every_new_tool_call_is_audited_with_client_name(idrig, monkeypatch):
    from mcp.server.mcpserver.exceptions import ToolError
    from app.mcp_server import oauth_db
    tool = tools(monkeypatch)
    run(tool("get_dog_identity")(dog_ids=[ELSA]))
    run(tool("set_dog_marks")(dog_id=ELSA, text="gold ears"))
    run(tool("get_unreviewed_treats")())
    run(tool("clear_dog_override")(dog_id=ELSA))   # offline: refused, still audited
    rows = oauth_db.list_audit(limit=20, client_id=CLIENT_ID)
    by_tool = {r["tool"]: r for r in rows}
    for name in ("get_dog_identity", "set_dog_marks", "get_unreviewed_treats", "clear_dog_override"):
        assert by_tool[name]["client_name"] == "Claude"
    assert by_tool["clear_dog_override"]["outcome"] == "refused"


def test_scope_endpoint_turns_identity_on(idrig, monkeypatch):
    from app.mcp_server import oauth_db
    from app.routers import ai
    now = time.time()
    oauth_db.save_token("acc", "access", CLIENT_ID, "user_t1", ["read", "photos"], None, "fam", now + 3600)
    oauth_db.save_token("ref", "refresh", CLIENT_ID, "user_t1", ["read", "photos"], None, "fam", now + 86400)
    out = run(ai.set_connector_scopes(ELSA, CLIENT_ID, {"scopes": ["read", "photos", "identity"]}, actor=app_actor()))
    assert out["scopes"] == ["read", "photos", "identity"]
    assert oauth_db.load_token("acc")["scopes"] == ["read", "photos", "identity"]
    from app.mcp_server.authz import normalize_scopes
    assert normalize_scopes(["read", "identity"]) == ["read"]                         # never from a consent request
    assert normalize_scopes(["read", "identity"], allow_identity=True) == ["read", "identity"]   # kept on refresh
    with pytest.raises(HTTPException):
        run(ai.set_connector_scopes(ELSA, CLIENT_ID, {"scopes": ["root"]}, actor=app_actor()))
