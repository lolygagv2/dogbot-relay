"""bark_episode carries the robot's bark check (2026-12-28): seven extra data fields are stored as
sent and come back from the connector's get_events. Counts keep using bark_count."""
import asyncio
import math

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import app.database as db
from app.auth import Actor
from app.mcp_server import tools as mcp_tools
from app.routers import event_store as routes
from app.services import event_store

DEV = "robot_t"
NEW = {"bark_score": 0.61, "bark_score_max": 0.93, "top_other_label": "Speech", "top_other_score": 0.12,
       "mode": "silent_guardian", "barks_confirmed": 0, "barks_own_noise": 3}
OLD = {"bark_count": 4, "severity": "med", "peak_db": -8.8}


@pytest.fixture()
def http(temp_db):
    db.create_device_pairing("user_t1", DEV)
    app = FastAPI()
    app.include_router(routes.router)
    app.dependency_overrides[routes.resolve_actor] = lambda: Actor(
        kind="robot", id=DEV, user_id="user_t1", device_id=DEV)
    return TestClient(app)


def _post(http, eid, extra):
    r = http.post("/events", json={"events": [{
        "event_id": eid, "type": "bark_episode", "dog_id": "dog_t1", "ts": "2026-12-28T05:00:00Z",
        "duration_s": 7.2, "data": {**OLD, **extra}}]})
    assert r.status_code == 200, r.text
    return r.json()


def _get_events(http, monkeypatch):
    class Client:
        async def list_events(self, dog_id, **kw):
            r = http.get(f"/api/dogs/{dog_id}/events", params={k: v for k, v in kw.items() if v and k != "types"})
            assert r.status_code == 200, r.text
            return r.json()

    found = {}

    class Mcp:
        def tool(self, name=None, **kw):
            return lambda fn: found.setdefault(name, fn)

        def __getattr__(self, _):
            return lambda *a, **k: (lambda fn: fn)

    monkeypatch.setattr(mcp_tools, "_client", lambda *_: (Client(), "user_t1"))
    monkeypatch.setattr(mcp_tools, "_check_dog", lambda *_: None)
    mcp_tools.register_tools(Mcp())
    return asyncio.run(found["get_events"](dog_id="dog_t1", type="bark_episode"))["events"]


def test_all_seven_stored_and_returned(http, monkeypatch):
    assert _post(http, "b1", NEW)["accepted"] == ["b1"]
    assert db.get_event("b1")["data"] == {**OLD, **NEW}
    data = _get_events(http, monkeypatch)[0]["data"]
    assert data == {**OLD, **NEW}
    assert type(data["barks_confirmed"]) is int and type(data["bark_score"]) is float


@pytest.mark.parametrize("extra", [
    {}, {k: None for k in NEW}, {**NEW, "mode": "something_new"}, {k: "x" for k in NEW}, {**NEW, "bark_score": 1}])
def test_never_refused_because_of_them(http, monkeypatch, extra):
    res = _post(http, "b1", extra)
    assert res["accepted"] == ["b1"] and res["rejected"] == []
    assert _get_events(http, monkeypatch)[0]["data"] == {**OLD, **extra}


def test_counts_unchanged(http):
    """The day summary is the same with and without the new fields."""
    _post(http, "b1", {})
    day = db.get_event("b1")["local_date"]
    before = event_store.compute_daily_summary("dog_t1", day)
    with db.db_connection() as conn:
        conn.execute("DELETE FROM events")
        conn.commit()
    _post(http, "b1", NEW)
    after = event_store.compute_daily_summary("dog_t1", day)
    for k in ("counts", "totals", "top_episodes"):
        assert after[k] == before[k]
    assert after["counts"]["bark_episode"] == 1 and after["top_episodes"][0]["bark_count"] == 4


def test_nan_score_does_not_break_reads(http, monkeypatch):
    import json
    body = json.dumps({"events": [{"event_id": "b1", "type": "bark_episode", "dog_id": "dog_t1",
                                   "ts": "2026-12-28T05:00:00Z", "duration_s": 1,
                                   "data": {**OLD, **NEW, "bark_score": math.nan}}]})
    r = http.post("/events", content=body, headers={"Content-Type": "application/json"})
    assert r.status_code == 200 and r.json()["accepted"] == ["b1"], r.text
    assert _get_events(http, monkeypatch)[0]["data"]["barks_own_noise"] == 3
